"""Zero-proxy, zero-buffering GPU realtime playback and scrubbing engine.

Decodes source media in-process via hardware-capable GStreamer decodebin pools
(NV12/I420 direct to OpenGL — no FFmpeg video subprocesses, no raw pipes, no
MP4 proxies, no multiqueue buffering stalls), renders grades, crops, transitions,
and video overlays on the GPU via ``gl_renderer``, and synchronizes video to a
decoupled low-latency audio master clock.
"""
from __future__ import annotations

from collections import deque
from functools import lru_cache
import copy
import logging
import math
import os
from pathlib import Path
import threading
import time

import cairo
import gi
gi.require_version('Gst', '1.0')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import GdkPixbuf, GLib, Gst
from PIL import Image

from . import (
    animations,
    color_grading,
    engine,
    gl_renderer,
    lazy_preview,
    live_player,
    model,
    platform_compat,
    scrub_cache,
    transitions,
    visuals,
    watermark,
)

platform_compat.configure_gstreamer()
_LOG = logging.getLogger(__name__)

# Decoder queue & lookahead tuning
DECODER_QUEUE_FRAMES = 6
LOOKAHEAD_SECONDS = 0.85
SEEK_FORWARD_WINDOW = 1.5
OVERLAY_MAX_EDGE = 1920


@lru_cache(maxsize=1)
def _av1_decoder_available():
    decoders = Gst.ElementFactory.list_get_elements(
        Gst.ELEMENT_FACTORY_TYPE_DECODER, Gst.Rank.MARGINAL)
    return bool(Gst.ElementFactory.list_filter(
        decoders, Gst.Caps.from_string('video/x-av1'), Gst.PadDirection.SINK, False))


def supports(project: dict) -> bool:
    """Return True when ``project`` can play natively on the GPU realtime engine."""
    if os.environ.get('CLIPCANVAS_REALTIME', '1') in ('0', 'false', 'False'):
        return False
    clips = project.get('clips') or []
    if not clips:
        return False
    for clip in clips:
        if watermark.active(clip):
            return False
        if color_grading.crayon_active(clip):
            return False
        if clip.get('transition') == 'match_move':
            return False
        if not model.is_still(clip):
            path = clip.get('path')
            if path:
                try:
                    meta = engine.probe(path)
                    if meta.get('video_codec') == 'av1' and not _av1_decoder_available():
                        return False
                    if abs(float(meta.get('sample_aspect_ratio', 1) or 1) - 1.0) > 1e-3:
                        return False
                except Exception:
                    return False
    for layer in project.get('layers', ()):
        if layer.get('kind') == 'video':
            if color_grading.crayon_active(layer):
                return False
            path = layer.get('path')
            if path:
                try:
                    meta = engine.probe(path)
                    if meta.get('video_codec') == 'av1' and not _av1_decoder_available():
                        return False
                    if abs(float(meta.get('sample_aspect_ratio', 1) or 1) - 1.0) > 1e-3:
                        return False
                except Exception:
                    return False
    return True


def _hex_rgb(value: str) -> tuple[float, float, float]:
    text = str(value or '#000000').lstrip('#')
    if len(text) >= 6:
        try:
            return (int(text[0:2], 16) / 255.0, int(text[2:4], 16) / 255.0, int(text[4:6], 16) / 255.0)
        except ValueError:
            pass
    return (0.0, 0.0, 0.0)


def _orientation_to_deg(tag_value: str | None) -> int:
    mapping = {
        'rotate-90': 90,
        'rotate-180': 180,
        'rotate-270': 270,
        'flip-rotate-90': 90,
        'flip-rotate-180': 180,
        'flip-rotate-270': 270,
    }
    return mapping.get(str(tag_value or '').strip().lower(), 0)


def _extract_yuv_frame(sample, full_range_hint: bool, matrix_hint: str, src_rotation: int) -> gl_renderer.FrameData | None:
    caps = sample.get_caps()
    if caps is None:
        return None
    st = caps.get_structure(0)
    fmt = st.get_value('format')
    w = int(st.get_value('width') or 0)
    h = int(st.get_value('height') or 0)
    if w <= 0 or h <= 0 or fmt not in ('I420', 'NV12'):
        return None
    buf = sample.get_buffer()
    size = buf.get_size()
    raw = buf.extract_dup(0, size)

    ru4 = lambda n: (n + 3) & ~3
    ru2 = lambda n: (n + 1) & ~1
    y_stride = ru4(w)
    y_h = ru2(h)
    y_size = y_stride * y_h

    if fmt == 'I420':
        cw = ru2(w) // 2
        ch = y_h // 2
        uv_stride = ru4(cw)
        uv_size = uv_stride * ch
        if size < y_size + 2 * uv_size:
            return None
        planes = (
            (raw, 0, y_stride),
            (raw, y_size, uv_stride),
            (raw, y_size + uv_size, uv_stride),
        )
    else:  # NV12
        ch = y_h // 2
        uv_stride = ru4(w)
        uv_size = uv_stride * ch
        if size < y_size + uv_size:
            return None
        planes = (
            (raw, 0, y_stride),
            (raw, y_size, uv_stride),
        )

    col = str(st.get_string('colorimetry') or '').lower()
    full_range = full_range_hint
    matrix = matrix_hint
    if col:
        if col.startswith('1:') or col in ('jpeg', 'srgb'):
            full_range = True
        elif col.startswith('2:'):
            full_range = False
        if 'bt601' in col or ':4:' in col or ':5:' in col:
            matrix = 'bt601'
        elif 'bt709' in col or ':3:' in col:
            matrix = 'bt709'

    return gl_renderer.FrameData(
        fmt=fmt,
        width=w,
        height=h,
        planes=planes,
        full_range=full_range,
        matrix=matrix,
        src_rotation=src_rotation,
    )


class _ClipDecoder:
    """In-process persistent GStreamer video decoder for one source media file.

    Runs its own lightweight worker thread that pre-decodes up to
    ``DECODER_QUEUE_FRAMES`` frames ahead so the GTK VSync loop never blocks.
    """

    def __init__(self, path: str, on_ready=None):
        self.path = str(Path(path).expanduser().resolve())
        self._on_ready = on_ready
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._closed = False
        self._playing = False
        self._target: float = 0.0
        self._seek_needed = True
        self._seek_in_flight = False
        self._seek_fast = False
        self._seek_target: float = 0.0
        self._seek_gen = 0
        self._eos = False
        self._queue: deque[tuple[float, gl_renderer.FrameData]] = deque()
        self.latest_pts: float | None = None
        self.latest_frame: gl_renderer.FrameData | None = None
        self._last_decoded_pts: float | None = None
        self._src_rotation = 0
        self._error: str | None = None
        self._pipeline = None
        self._sink = None

        # Probe colorimetry & duration hints once (cached by engine.probe).
        self._full_range = False
        self._matrix = 'bt709'
        self._duration = 0.0
        self._fps = 30.0
        try:
            meta = engine.probe(self.path)
            self._full_range = meta.get('color_range') == 'pc'
            cs = str(meta.get('color_space') or '').lower()
            if cs in ('bt470bg', 'smpte170m', 'fcc'):
                self._matrix = 'bt601'
            elif int(meta.get('height') or 0) < 720 and not cs:
                self._matrix = 'bt601'
            self._duration = float(meta.get('duration') or 0.0)
            self._fps = max(1.0, float(meta.get('fps') or 30.0))
        except Exception:
            pass

        self._worker = threading.Thread(
            target=self._run, name=f'clipcanvas-dec-{Path(self.path).name[:18]}', daemon=True,
        )
        self._worker.start()

    def _open_pipeline(self) -> bool:
        uri = Path(self.path).as_uri()
        pipe = Gst.ElementFactory.make('uridecodebin', None)
        sink = Gst.ElementFactory.make('appsink', None)
        if pipe is None or sink is None:
            self._error = 'GStreamer uridecodebin/appsink unavailable.'
            return False
        sink.set_property('caps', Gst.Caps.from_string('video/x-raw,format={NV12,I420}'))
        sink.set_property('max-buffers', 3)
        sink.set_property('drop', False)
        sink.set_property('sync', False)

        # Capture MP4/MOV display-matrix orientation tag without CPU videoflip.
        pad = sink.get_static_pad('sink')
        if pad is not None:
            def on_event(_pad, info):
                ev = info.get_event()
                if ev is not None and ev.type == Gst.EventType.TAG:
                    tags = ev.parse_tag()
                    ok, val = tags.get_string('image-orientation')
                    if ok and val:
                        self._src_rotation = _orientation_to_deg(val)
                return Gst.PadProbeReturn.OK
            pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)

        pipeline = Gst.Pipeline.new(None)
        pipeline.add(pipe)
        pipeline.add(sink)
        pipe.set_property('uri', uri)

        def on_pad_added(_src, new_pad):
            caps = new_pad.get_current_caps() or new_pad.query_caps(None)
            if caps is None or caps.is_empty():
                return
            name = caps.get_structure(0).get_name()
            if not name.startswith('video/'):
                return
            sink_pad = sink.get_static_pad('sink')
            if sink_pad is not None and not sink_pad.is_linked():
                new_pad.link(sink_pad)

        pipe.connect('pad-added', on_pad_added)
        self._pipeline = pipeline
        self._sink = sink
        if pipeline.set_state(Gst.State.PAUSED) == Gst.StateChangeReturn.FAILURE:
            self._error = f'Could not open {Path(self.path).name} for hardware decoding.'
            return False
        # Wait briefly for preroll/pads to link.
        bus = pipeline.get_bus()
        deadline = time.monotonic() + 5.0
        while not self._closed and time.monotonic() < deadline:
            res, state, _pending = pipeline.get_state(20 * Gst.MSECOND)
            if res == Gst.StateChangeReturn.FAILURE:
                self._error = f'Decoder failed to open {Path(self.path).name}.'
                return False
            if state == Gst.State.PAUSED:
                return True
            msg = bus.pop_filtered(Gst.MessageType.ERROR)
            if msg is not None:
                self._error = msg.parse_error()[0].message
                return False
        return self._pipeline is not None and not self._closed

    def request(self, source_time: float, *, playing: bool, fast: bool = False) -> gl_renderer.FrameData | None:
        """Non-blocking frame fetch for ``source_time``; triggers seek/decode on worker."""
        target = max(0.0, float(source_time))
        if self._duration > 0:
            target = min(target, max(0.0, self._duration - 0.5 / self._fps))
        frame_tol = 0.6 / self._fps
        with self._lock:
            if self._closed:
                return self.latest_frame
            self._playing = bool(playing)
            self._target = target

            # Advance queued frames up to target so we display the freshest frame <= target.
            while self._queue and self._queue[0][0] <= target + frame_tol:
                pts, frame = self._queue.popleft()
                self.latest_pts = pts
                self.latest_frame = frame

            # Decide if a flushing seek is required.
            cur = self._last_decoded_pts
            seek_active = self._seek_needed or self._seek_in_flight
            need_seek = False
            if cur is None:
                # Initial decode already queued/in-flight; only re-seek on a real jump.
                if not seek_active:
                    need_seek = True
                elif (not playing and abs(self._seek_target - target) > (0.04 if fast else 0.005)) or (
                        playing and (target < self._seek_target - 0.1 or target > self._seek_target + SEEK_FORWARD_WINDOW)):
                    need_seek = True
            elif seek_active:
                if (not playing and (abs(self._seek_target - target) > (0.04 if fast else 0.005)
                                     or (self._seek_fast and not fast))) or (
                        playing and (target < self._seek_target - 0.1 or target > self._seek_target + SEEK_FORWARD_WINDOW)):
                    need_seek = True
            elif target < (self.latest_pts if self.latest_pts is not None else cur) - 0.08:
                need_seek = True
            elif target > cur + SEEK_FORWARD_WINDOW:
                need_seek = True
            elif not playing and self.latest_pts is not None and abs(target - self.latest_pts) > (0.12 if fast else frame_tol * 1.5):
                if target < self.latest_pts or target > cur + 0.6:
                    need_seek = True

            if need_seek:
                self._seek_needed = True
                self._seek_fast = fast
                self._seek_target = target
                self._seek_gen += 1
                self._eos = False
                self._queue.clear()
                self._cond.notify_all()
            elif playing and len(self._queue) < DECODER_QUEUE_FRAMES:
                self._cond.notify_all()
            elif not playing and cur is not None and cur + frame_tol < target:
                self._cond.notify_all()

            return self.latest_frame

    def preroll(self, source_time: float) -> None:
        """Seek this decoder in background ahead of an upcoming cut/overlay."""
        self.request(source_time, playing=False, fast=False)

    def wait_first_frame(self, timeout: float = 0.5) -> gl_renderer.FrameData | None:
        deadline = time.monotonic() + timeout
        with self._lock:
            while not self._closed and self.latest_frame is None and self._error is None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            return self.latest_frame

    def _sample_pts(self, sample, fallback: float) -> float:
        buf = sample.get_buffer()
        ts = buf.pts
        if ts == Gst.CLOCK_TIME_NONE:
            return fallback
        seg = sample.get_segment()
        if seg is not None:
            ts = seg.to_stream_time(Gst.Format.TIME, ts)
        return max(0.0, ts / float(Gst.SECOND))

    def _run(self) -> None:
        if not self._open_pipeline():
            with self._lock:
                self._cond.notify_all()
            return
        pipeline = self._pipeline
        sink = self._sink
        bus = pipeline.get_bus()
        assert pipeline is not None and sink is not None

        try:
            while True:
                with self._lock:
                    while (not self._closed
                           and not self._seek_needed
                           and (self._eos or (
                               (not self._playing and (self._last_decoded_pts is not None and self._last_decoded_pts >= self._target - 0.5 / self._fps))
                               or (self._playing and len(self._queue) >= DECODER_QUEUE_FRAMES)
                           ))):
                        self._cond.wait(timeout=0.05)
                    if self._closed:
                        break
                    do_seek = self._seek_needed
                    seek_target = self._seek_target
                    seek_fast = self._seek_fast
                    seek_gen = self._seek_gen
                    if do_seek:
                        self._seek_needed = False
                        self._seek_in_flight = True

                if do_seek:
                    try:
                        flags = Gst.SeekFlags.FLUSH | (Gst.SeekFlags.KEY_UNIT if seek_fast else Gst.SeekFlags.ACCURATE)
                        pipeline.set_state(Gst.State.PAUSED)
                        ok = pipeline.seek_simple(Gst.Format.TIME, flags, round(max(0.0, seek_target) * Gst.SECOND))
                        if not ok:
                            # Fallback to keyframe seek if accurate seek isn't supported on container.
                            pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                                 round(max(0.0, seek_target) * Gst.SECOND))
                        sample = sink.emit('try-pull-preroll', 1500 * Gst.MSECOND)
                        if sample is None:
                            continue
                        pts = self._sample_pts(sample, seek_target)
                        frame = _extract_yuv_frame(sample, self._full_range, self._matrix, self._src_rotation)
                        # Switch to PLAYING so subsequent samples stream smoothly on demand.
                        pipeline.set_state(Gst.State.PLAYING)
                        if frame is not None:
                            with self._lock:
                                if self._seek_gen != seek_gen:
                                    continue
                                self._last_decoded_pts = pts
                                self.latest_pts = pts
                                self.latest_frame = frame
                                self._eos = False
                                self._cond.notify_all()
                            if self._on_ready is not None:
                                self._on_ready()
                    finally:
                        with self._lock:
                            self._seek_in_flight = False
                    continue

                # Sequential streaming pull
                sample = sink.emit('try-pull-sample', 30 * Gst.MSECOND)
                if sample is None:
                    msg = bus.pop_filtered(Gst.MessageType.EOS | Gst.MessageType.ERROR)
                    if msg is not None:
                        with self._lock:
                            if msg.type == Gst.MessageType.EOS:
                                self._eos = True
                            else:
                                self._error = msg.parse_error()[0].message
                            self._cond.notify_all()
                    continue

                pts = self._sample_pts(sample, (self._last_decoded_pts or 0.0) + 1.0 / self._fps)
                frame = _extract_yuv_frame(sample, self._full_range, self._matrix, self._src_rotation)
                if frame is None:
                    continue
                notify = False
                with self._lock:
                    if self._seek_needed:
                        continue
                    self._last_decoded_pts = pts
                    if self.latest_frame is None or (not self._playing and pts <= self._target + 0.6 / self._fps):
                        self.latest_pts = pts
                        self.latest_frame = frame
                        notify = True
                    else:
                        self._queue.append((pts, frame))
                        if not self._playing:
                            notify = True
                    self._cond.notify_all()
                if notify and self._on_ready is not None:
                    self._on_ready()
        finally:
            if pipeline is not None:
                pipeline.set_state(Gst.State.NULL)
                pipeline.get_state(Gst.SECOND)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cond.notify_all()
        if self._worker.is_alive() and self._worker is not threading.current_thread():
            self._worker.join(timeout=2.0)


class _DecoderPool:
    """Bounded LRU pool of persistent ``_ClipDecoder`` instances keyed by slot."""

    def __init__(self, max_slots: int = 6, on_ready=None):
        self._max_slots = max_slots
        self._on_ready = on_ready
        self._decoders: dict[tuple[str, str], _ClipDecoder] = {}
        self._last_used: dict[tuple[str, str], float] = {}

    def get(self, slot_key: str, path: str) -> _ClipDecoder:
        norm = str(Path(path).expanduser().resolve())
        key = (slot_key, norm)
        dec = self._decoders.get(key)
        if dec is not None:
            self._last_used[key] = time.monotonic()
            return dec
        # Close any stale decoder previously assigned to the same logical slot.
        for existing_key in [k for k in self._decoders if k[0] == slot_key]:
            old = self._decoders.pop(existing_key)
            self._last_used.pop(existing_key, None)
            old.close()
        while len(self._decoders) >= self._max_slots:
            victim = min(self._last_used, key=self._last_used.get)
            old = self._decoders.pop(victim)
            self._last_used.pop(victim, None)
            old.close()
        dec = _ClipDecoder(norm, on_ready=self._on_ready)
        self._decoders[key] = dec
        self._last_used[key] = time.monotonic()
        return dec

    def close_all(self) -> None:
        for dec in list(self._decoders.values()):
            dec.close()
        self._decoders.clear()
        self._last_used.clear()


class _AudioClockEngine:
    """Decoupled, zero-buffering audio playback driving the realtime master clock."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pipeline = None
        self._volume_el = None
        self._cancel: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._stream_origin: float = 0.0
        self._paused_at: float = 0.0
        self._volume: float = 1.0
        self._playing = False
        self._has_audio = False
        self._mono_origin: float = 0.0
        self._audio_started_pts: bool = False
        self._eos: bool = False
        self._eos_time: float = 0.0
        self._eos_pos: float = 0.0
        self._primed_key: tuple | None = None
        self.first_audio_sink_ms: float | None = None
        self._begun: float = time.monotonic()

    @staticmethod
    def project_has_audio(project: dict) -> bool:
        for clip in project.get('clips', ()):
            if not model.is_still(clip) and clip.get('has_audio', True) and float(clip.get('volume', 1)) > 0:
                return True
        for track in project.get('audio', ()):
            if float(track.get('volume', 1)) > 0:
                return True
        for layer in project.get('layers', ()):
            if layer.get('kind') == 'video' and layer.get('has_audio', True) and float(layer.get('volume', 1)) > 0:
                return True
            se = layer.get('sound_effect') or {}
            if (se.get('preset', 'none') != 'none' or se.get('path')) and float(se.get('volume', 1)) > 0:
                return True
        return False

    @staticmethod
    def _audio_sink_name() -> str:
        if os.environ.get('CLIPCANVAS_AUDIO_SINK') == 'fakesink':
            return 'fakesink sync=true'
        return 'autoaudiosink'

    def _teardown(self) -> None:
        cancel = self._cancel
        thread = self._thread
        pipeline = self._pipeline
        self._cancel = None
        self._thread = None
        self._pipeline = None
        self._volume_el = None
        self._primed_key = None
        self._audio_started_pts = False
        self._eos = False
        self._eos_time = 0.0
        self._eos_pos = 0.0
        if cancel is not None:
            cancel.set()
        if pipeline is not None:
            try:
                src = pipeline.get_by_name('audio_source')
                if src is not None:
                    src.emit('end-of-stream')
            except Exception:
                pass
            pipeline.set_state(Gst.State.NULL)
            pipeline.get_state(Gst.SECOND)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _build(self, project: dict, start: float, volume: float, autoplay: bool) -> None:
        self._teardown()
        self._stream_origin = max(0.0, float(start))
        self._paused_at = self._stream_origin
        self._volume = float(volume)
        self._begun = time.monotonic()
        self.first_audio_sink_ms = None
        self._has_audio = self.project_has_audio(project)
        self._playing = bool(autoplay)
        self._mono_origin = time.monotonic()
        if not self._has_audio:
            return

        desc = (
            'appsrc name=audio_source block=true max-bytes=96000 format=time '
            'caps="audio/x-raw,format=S16LE,rate=48000,channels=2,layout=interleaved" '
            '! audioconvert ! audioresample ! volume name=volume ! ' + self._audio_sink_name()
        )
        pipeline = Gst.parse_launch(desc)
        vol = pipeline.get_by_name('volume')
        vol.set_property('volume', self._volume)
        src = pipeline.get_by_name('audio_source')

        # Track first buffer reaching the audio sink for latency telemetry.
        pad = vol.get_static_pad('src')
        if pad is not None:
            def on_buf(_pad, _info):
                self.first_audio_sink_ms = round((time.monotonic() - self._begun) * 1000.0, 2)
                return Gst.PadProbeReturn.REMOVE
            pad.add_probe(Gst.PadProbeType.BUFFER, on_buf)

        cancel = threading.Event()
        snapshot = copy.deepcopy(project)
        origin = self._stream_origin
        self._pipeline = pipeline
        self._volume_el = vol
        self._cancel = cancel

        pipeline.set_state(Gst.State.PLAYING if autoplay else Gst.State.PAUSED)

        def feed():
            try:
                pts_ns = 0
                for chunk in lazy_preview.audio(snapshot, origin, cancel):
                    if cancel.is_set():
                        break
                    if not chunk:
                        continue
                    frames = len(chunk) // lazy_preview.BYTES_PER_SAMPLE_FRAME
                    dur_ns = (frames * Gst.SECOND) // lazy_preview.RATE
                    buf = Gst.Buffer.new_wrapped(chunk)
                    buf.pts = pts_ns
                    buf.duration = dur_ns
                    pts_ns += dur_ns
                    if src.emit('push-buffer', buf) != Gst.FlowReturn.OK:
                        break
                if not cancel.is_set():
                    src.emit('end-of-stream')
            except engine.RenderCancelled:
                pass
            except Exception as problem:
                _LOG.warning('Realtime audio worker stopped: %s', problem)

        thread = threading.Thread(target=feed, name='clipcanvas-rt-audio', daemon=True)
        self._thread = thread
        thread.start()

    def start(self, project: dict, at: float, volume: float, autoplay: bool) -> None:
        with self._lock:
            self._build(project, at, volume, autoplay)

    def play(self) -> None:
        with self._lock:
            self._playing = True
            elapsed = max(0.0, self._paused_at - self._stream_origin)
            self._mono_origin = time.monotonic() - elapsed
            if self._pipeline is not None:
                self._pipeline.set_state(Gst.State.PLAYING)

    def pause(self) -> float:
        with self._lock:
            pos = self._position_locked()
            self._playing = False
            self._paused_at = pos
            if self._pipeline is not None:
                self._pipeline.set_state(Gst.State.PAUSED)
            return pos

    def set_volume(self, volume: float) -> None:
        with self._lock:
            self._volume = float(volume)
            if self._volume_el is not None:
                self._volume_el.set_property('volume', self._volume)

    def _position_locked(self) -> float:
        if not self._playing:
            return self._paused_at
        if self._pipeline is not None and self._has_audio:
            bus = self._pipeline.get_bus()
            if bus is not None and not self._eos:
                msg = bus.pop_filtered(Gst.MessageType.EOS | Gst.MessageType.ERROR)
                if msg is not None:
                    ok_e, pos_e = self._pipeline.query_position(Gst.Format.TIME)
                    self._eos_pos = (
                        self._stream_origin + pos_e / float(Gst.SECOND)
                        if (ok_e and pos_e >= 0) else self._paused_at
                    )
                    self._eos_time = time.monotonic()
                    self._eos = True
            if self._eos:
                return self._eos_pos + max(0.0, time.monotonic() - self._eos_time)
            ok, pos_ns = self._pipeline.query_position(Gst.Format.TIME)
            if ok and pos_ns >= 0:
                if pos_ns > 0:
                    self._audio_started_pts = True
                if self._audio_started_pts:
                    return self._stream_origin + pos_ns / float(Gst.SECOND)
            # Hold playhead at start until opening audio hits the sink so picture
            # and sound launch locked together without a backward jump (0.45s fallback).
            wait_elapsed = time.monotonic() - self._mono_origin
            if wait_elapsed < 0.45:
                return self._paused_at
            # Safety fallback if audio device stalls: begin smooth monotonic clock now.
            self._mono_origin = time.monotonic() - max(0.0, self._paused_at - self._stream_origin)
            self._has_audio = False
        return self._stream_origin + max(0.0, time.monotonic() - self._mono_origin)

    def position(self) -> float:
        with self._lock:
            return self._position_locked()

    def stop(self) -> None:
        with self._lock:
            self._playing = False
            self._teardown()


class _ImageCache:
    """LRU GPU FrameData cache for still image clips."""

    def __init__(self, max_items: int = 16):
        self._items: dict[str, gl_renderer.FrameData] = {}
        self._order: list[str] = []
        self._max = max_items

    def get(self, path: str) -> gl_renderer.FrameData | None:
        key = str(Path(path).expanduser().resolve())
        hit = self._items.get(key)
        if hit is not None:
            return hit
        try:
            with Image.open(key) as im:
                rgba = im.convert('RGBA')
                w, h = rgba.size
                if max(w, h) > OVERLAY_MAX_EDGE:
                    s = OVERLAY_MAX_EDGE / float(max(w, h))
                    w, h = max(2, int(round(w * s))), max(2, int(round(h * s)))
                    rgba = rgba.resize((w, h), Image.Resampling.LANCZOS)
                raw = rgba.tobytes()
            frame = gl_renderer.FrameData(fmt='RGBA', width=w, height=h, planes=((raw, w * 4),))
            self._items[key] = frame
            self._order.append(key)
            while len(self._order) > self._max:
                old = self._order.pop(0)
                self._items.pop(old, None)
            return frame
        except Exception:
            return None


class _OverlayCache:
    """Dirty-keyed Cairo RGBA overlay renderer for captions, text, shapes & image layers."""

    def __init__(self):
        self._key = None
        self._frame: gl_renderer.FrameData | None = None

    def invalidate(self) -> None:
        self._key = None

    @staticmethod
    def _non_video_project(project: dict) -> dict:
        layers = [item for item in project.get('layers', ()) if item.get('kind') != 'video']
        return {
            'width': project['width'],
            'height': project['height'],
            'layers': layers,
            'captions': project.get('captions', ()) if project.get('show_captions', True) else (),
            'caption_style': project.get('caption_style', {}),
        }

    def frame_at(self, project: dict, seconds: float) -> gl_renderer.LayerSpec | None:
        layers = [
            item for item in project.get('layers', ())
            if item.get('kind') != 'video' and item['start'] <= seconds < item['end']
        ]
        captions = [
            cue for cue in project.get('captions', ())
            if project.get('show_captions', True) and cue['start'] <= seconds < cue['end']
        ]
        if not layers and not captions:
            return None

        # Compute a lightweight dirty key capturing active items & animated state.
        pw, ph = int(project['width']), int(project['height'])
        scale = min(1.0, OVERLAY_MAX_EDGE / float(max(1, pw, ph)))
        rw = max(2, int(round(pw * scale / 2.0)) * 2)
        rh = max(2, int(round(ph * scale / 2.0)) * 2)

        sig_items = []
        for item in layers:
            st = animations.state(item, seconds)
            sig_items.append((
                item.get('id'), item.get('kind'), item.get('text'), item.get('path'),
                item.get('x'), item.get('y'), item.get('width'), item.get('height'),
                item.get('opacity'), item.get('rotation'), item.get('colour'), item.get('color'),
                item.get('font'), item.get('size'), item.get('bold'), item.get('italic'),
                round(st['dx'], 4), round(st['dy'], 4), round(st['opacity'], 3),
                round(st['scale'], 4), round(st['wipe'], 3), round(st['blur'], 3), st['text_step'],
            ))
        for cue in captions:
            st = animations.state(cue, seconds)
            sig_items.append((
                cue.get('id'), cue.get('text'),
                round(st['dx'], 4), round(st['dy'], 4), round(st['opacity'], 3),
                round(st['scale'], 4), round(st['wipe'], 3), st['text_step'],
            ))
        key = (rw, rh, tuple(sig_items), repr(sorted((project.get('caption_style') or {}).items())))

        if key != self._key or self._frame is None:
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, rw, rh)
            cr = cairo.Context(surface)
            visuals.draw(cr, self._non_video_project(project), seconds, (0, 0, rw, rh))
            surface.flush()
            stride = surface.get_stride()
            raw = bytes(surface.get_data())
            self._frame = gl_renderer.FrameData(fmt='BGRA', width=rw, height=rh, planes=((raw, stride),))
            self._key = key

        return gl_renderer.LayerSpec(
            slot='cairo_overlay',
            frame=self._frame,
            fit='fill',
            premultiplied=True,
            opaque_bg=False,
        )


class RealtimePlayer:
    """Zero-proxy, zero-buffering 4K realtime playback and GPU scrub controller."""

    def __init__(self, project: dict, start: float, autoplay: bool, *,
                 on_render=None, on_position=None, on_end=None, on_error=None,
                 volume: float = 1.0, preview_edge=0):
        self.project = copy.deepcopy(project)
        model.adapt_frame_rate(self.project)
        self.rows = model.timeline(self.project)
        self.total = model.project_duration(self.project)
        self.start = max(0.0, min(float(start), max(0.0, self.total - 1.0 / max(1.0, self.project['fps']))))
        self.last_position = self.start
        self.playing = bool(autoplay)
        self.buffering = False
        self.ended = False
        self.preview_edge = 0 if preview_edge in (None, 'auto') else int(preview_edge)
        self._closed = False
        self._volume = float(volume)
        self._on_render = on_render
        self._on_position = on_position
        self._on_end = on_end
        self._on_error = on_error
        self._scrub_fast = False

        self.metrics = live_player.PlaybackMetrics(
            self.project, self.start, 0, False, 'realtime-gpu', preview_mode='realtime-gpu',
        )
        self.metrics.route = 'realtime-gpu'
        self.metrics.used_proxy = False

        self._decoders = _DecoderPool(max_slots=6, on_ready=self._notify_render)
        self._audio = _AudioClockEngine()
        self._images = _ImageCache()
        self._overlays = _OverlayCache()
        self._solid_cache: dict[str, gl_renderer.FrameData] = {}
        self._scrub_frames: dict[str, gl_renderer.FrameData] = {}
        self._last_scene: gl_renderer.SceneSpec | None = None
        self._prime_timer: int = 0
        self._audio_dirty: bool = False
        self._project_rev: int = 0

        if self.playing:
            scrub_cache.PLAYBACK_GATE.acquire()
            self._audio.start(self.project, self.start, self._volume, autoplay=True)
        else:
            self._schedule_audio_prime(self.start)
        # Kick off initial frame decode immediately (non-blocking, ~35-80ms for 4K).
        self._build_scene_at(self.start, playing=self.playing, fast=False)

    def wait_ready(self, timeout: float = 0.5) -> gl_renderer.SceneSpec | None:
        """Briefly wait for active video decoders' first frame on a settled pause/scrub."""
        deadline = time.monotonic() + timeout
        for dec in list(self._decoders._decoders.values()):
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if dec.latest_frame is None and dec._error is None:
                dec.wait_first_frame(timeout=rem)
        return self._build_scene_at(self.last_position, playing=self.playing, fast=self._scrub_fast)

    def _cancel_audio_prime(self) -> None:
        if self._prime_timer:
            GLib.source_remove(self._prime_timer)
            self._prime_timer = 0

    def _schedule_audio_prime(self, at: float, delay_ms: int = 45) -> None:
        self._cancel_audio_prime()
        self._audio_dirty = True
        if self._closed or self.playing or not self._audio.project_has_audio(self.project):
            return
        target = float(at)

        def fire():
            self._prime_timer = 0
            if not self._closed and not self.playing and self._audio_dirty:
                self._audio_dirty = False
                self._audio.start(self.project, target, self._volume, autoplay=False)
            return GLib.SOURCE_REMOVE

        self._prime_timer = GLib.timeout_add(delay_ms, fire)

    @property
    def used_proxy(self) -> bool:
        return False

    @property
    def thread(self):
        """Compatibility handle reporting whether background workers are alive."""
        player = self
        class _Handle:
            def is_alive(self) -> bool:
                return not player._closed
            def join(self, timeout=None) -> None:
                if player._closed:
                    return
                player.stop()
        return _Handle()

    def _notify_render(self) -> None:
        if self._closed or self._on_render is None:
            return
        GLib.idle_add(self._on_render)

    def _audio_fingerprint(self, project: dict) -> tuple:
        clips = tuple(
            (c.get('id'), c.get('path'), c.get('in'), c.get('out'), c.get('speed', 1),
             c.get('volume', 1), c.get('fade_in', 0), c.get('fade_out', 0),
             repr(c.get('audio_effects')), c.get('transition'), c.get('transition_duration'))
            for c in project.get('clips', ())
        )
        audio = tuple(
            (a.get('id'), a.get('path'), a.get('start'), a.get('in'), a.get('out'),
             a.get('speed', 1), a.get('volume', 1), a.get('fade_in', 0), a.get('fade_out', 0),
             repr(a.get('audio_effects')))
            for a in project.get('audio', ())
        )
        layers = tuple(
            (l.get('id'), l.get('kind'), l.get('path'), l.get('start'), l.get('end'),
             l.get('in', 0), l.get('speed', 1), l.get('volume', 1), l.get('fade_in', 0),
             l.get('fade_out', 0), repr(l.get('audio_effects')), repr(l.get('sound_effect')))
            for l in project.get('layers', ())
        )
        return (clips, audio, layers)

    def update_project(self, project: dict) -> None:
        """Apply live edits (grades, crops, captions, overlays, audio) without restarting video."""
        if self._closed:
            return
        old_audio = self._audio_fingerprint(self.project)
        self.project = copy.deepcopy(project)
        model.adapt_frame_rate(self.project)
        self.rows = model.timeline(self.project)
        self.total = model.project_duration(self.project)
        self.last_position = max(0.0, min(self.last_position, max(0.0, self.total - 1.0 / max(1.0, self.project['fps']))))
        self._project_rev += 1
        self._overlays.invalidate()
        if self._audio_fingerprint(self.project) != old_audio:
            if self.playing:
                self._audio_dirty = False
                self._audio.start(self.project, self.last_position, self._volume, autoplay=True)
            else:
                self._schedule_audio_prime(self.last_position)
        self._notify_render()

    def play(self) -> None:
        if self._closed:
            return
        if not self.playing:
            self._cancel_audio_prime()
            self.playing = True
            self.ended = False
            self._scrub_fast = False
            scrub_cache.PLAYBACK_GATE.acquire()
            if self._audio_dirty:
                self._audio_dirty = False
                self._audio.start(self.project, self.last_position, self._volume, autoplay=True)
            else:
                self._audio.play()
            self._notify_render()

    def pause(self) -> None:
        if self._closed:
            return
        if self.playing:
            self.last_position = min(self.total, self._audio.pause())
            self.playing = False
            scrub_cache.PLAYBACK_GATE.release()

    def seek(self, seconds: float, *, fast: bool = False) -> None:
        if self._closed:
            return
        fps = max(1.0, float(self.project.get('fps', 30)))
        target = max(0.0, min(float(seconds), max(0.0, self.total - 0.5 / fps)))
        self.last_position = target
        self.start = target
        self.ended = False
        self._scrub_fast = bool(fast)
        if self.playing:
            self._cancel_audio_prime()
            self._audio_dirty = False
            self._audio.start(self.project, target, self._volume, autoplay=True)
        elif fast:
            self._cancel_audio_prime()
            self._audio_dirty = True
        else:
            self._schedule_audio_prime(target)
        self._build_scene_at(target, playing=self.playing, fast=fast)
        self._notify_render()

    def set_volume(self, value: float) -> None:
        self._volume = float(value)
        self._audio.set_volume(self._volume)

    def position(self) -> float:
        if self.playing and not self._closed:
            pos = self._audio.position()
            if self.total > 0 and pos >= self.total:
                self.last_position = self.total
                return self.total
            self.last_position = max(0.0, pos)
        return self.last_position

    def stop(self) -> None:
        if self._closed:
            return
        self._cancel_audio_prime()
        was_playing = self.playing
        self._closed = True
        self.playing = False
        if was_playing:
            scrub_cache.PLAYBACK_GATE.release()
        self._audio.stop()
        self._decoders.close_all()

    # -- Scene construction -------------------------------------------------

    def _solid_frame(self, hex_color: str) -> gl_renderer.FrameData:
        frame = self._solid_cache.get(hex_color)
        if frame is None:
            r, g, b = _hex_rgb(hex_color)
            frame = gl_renderer.FrameData(fmt='SOLID', width=2, height=2, color=(r, g, b, 1.0))
            self._solid_cache[hex_color] = frame
        return frame

    def _clip_source_time(self, clip: dict, row: dict, seconds: float) -> float:
        at = float(clip.get('in', 0.0)) + max(0.0, seconds - row['start']) * float(clip.get('speed', 1.0))
        out = float(clip.get('out', clip.get('duration', at + 1.0)))
        return max(0.0, min(at, max(0.0, out - 0.002)))

    def _clip_fade_black(self, clip: dict, row: dict, seconds: float) -> float:
        age = max(0.0, seconds - row['start'])
        length = max(1e-6, row['duration'])
        fade = 1.0
        fi = float(clip.get('video_fade_in', 0.0) or 0.0)
        fo = float(clip.get('video_fade_out', 0.0) or 0.0)
        if fi > 0:
            fade = min(fade, age / fi)
        if fo > 0:
            fade = min(fade, max(0.0, length - age) / fo)
        return max(0.0, min(1.0, fade))

    def _clip_zoom(self, clip: dict, row: dict, seconds: float) -> float:
        base_zoom = float(clip.get('zoom', 1.0) or 1.0)
        if model.is_image(clip):
            motion = clip.get('motion', 'none')
            amount = float(clip.get('zoom_amount', 0.15) or 0.0)
            if motion in ('zoom_in', 'zoom_out') and amount > 0:
                progress = max(0.0, min(1.0, (seconds - row['start']) / max(1e-6, row['duration'])))
                if motion == 'zoom_in':
                    return base_zoom * (1.0 + amount * progress)
                return base_zoom * (1.0 + amount * (1.0 - progress))
        return base_zoom

    def _video_frame_for(self, slot: str, path: str, source_time: float, *, playing: bool, fast: bool) -> gl_renderer.FrameData | None:
        if fast and not playing:
            cached = scrub_cache.shared().get_frame(path, source_time)
            if cached is not None:
                raw, w, h = cached
                key = (slot, path, id(raw))
                existing = self._scrub_frames.get(slot)
                if existing is not None and existing.planes and existing.planes[0][0] is raw:
                    return existing
                frame = gl_renderer.FrameData(fmt='RGB', width=w, height=h, planes=((raw, w * 3),))
                self._scrub_frames[slot] = frame
                return frame
        dec = self._decoders.get(slot, path)
        return dec.request(source_time, playing=playing, fast=fast)

    def _layer_for_clip(self, clip: dict, row: dict, slot: str, seconds: float, *,
                        playing: bool, fast: bool) -> gl_renderer.LayerSpec | None:
        if model.is_card(clip):
            frame = self._solid_frame(clip.get('color', '#000000'))
        elif model.is_image(clip):
            frame = self._images.get(clip['path'])
        else:
            source_time = self._clip_source_time(clip, row, seconds)
            frame = self._video_frame_for(slot, clip['path'], source_time, playing=playing, fast=fast)
        if frame is None:
            return None
        return gl_renderer.LayerSpec(
            slot=slot,
            frame=frame,
            fit=clip.get('fit', 'fill'),
            zoom=self._clip_zoom(clip, row, seconds),
            position_x=float(clip.get('position_x', 0.5)),
            position_y=float(clip.get('position_y', 0.5)),
            offset_x=float(clip.get('offset_x', 0.0)),
            offset_y=float(clip.get('offset_y', 0.0)),
            rotation=int(clip.get('rotation', 0) or 0),
            flip_x=bool(clip.get('flip_x', False)),
            flip_y=bool(clip.get('flip_y', False)),
            opacity=1.0,
            fade_black=self._clip_fade_black(clip, row, seconds),
            grade=color_grading.settings(clip) if color_grading.rgb_active(clip) else None,
            saturation=color_grading.saturation(clip),
            opaque_bg=True,
        )

    def _video_overlay_specs(self, seconds: float, *, playing: bool, fast: bool) -> tuple[list[gl_renderer.LayerSpec], bool]:
        """Build GPU specs for active video overlays and return ``(specs, occludes_base)``."""
        specs: list[gl_renderer.LayerSpec] = []
        occludes_base = False
        pw = max(1.0, float(self.project['width']))
        ph = max(1.0, float(self.project['height']))
        for idx, layer in enumerate(self.project.get('layers', ())):
            if layer.get('kind') != 'video':
                continue
            start = float(layer['start'])
            end = float(layer['end'])
            # Pre-roll upcoming video overlays 0.85s ahead during playback.
            if playing and 0.0 < start - seconds <= LOOKAHEAD_SECONDS:
                slot = f'ov_{layer["id"]}'
                dec = self._decoders.get(slot, layer['path'])
                dec.preroll(float(layer.get('in', 0.0)))
                continue
            if not (start <= seconds < end):
                continue
            st = animations.state(layer, seconds)
            opacity = max(0.0, min(1.0, float(layer.get('opacity', 1.0)) * float(st['opacity'])))
            if opacity <= 1e-3:
                continue
            dur = max(0.04, float(layer.get('duration', end - start)))
            source_time = float(layer.get('in', 0.0)) + (seconds - start) * float(layer.get('speed', 1.0))
            source_time = max(0.0, min(source_time, max(0.0, dur - 0.02)))
            slot = f'ov_{layer["id"]}'
            frame = self._video_frame_for(slot, layer['path'], source_time, playing=playing, fast=fast)
            if frame is None:
                continue
            scale = max(0.05, float(st['scale']))
            w = float(layer.get('width', 0.45)) * scale
            h = float(layer.get('height', 0.45)) * scale
            cx = float(layer.get('x', 0.5)) + float(st['dx'])
            cy = float(layer.get('y', 0.5)) + float(st['dy'])
            rx = cx - w / 2.0
            ry = cy - h / 2.0
            fit_mode = layer.get('fit', 'fit')
            specs.append(gl_renderer.LayerSpec(
                slot=slot,
                frame=frame,
                rect=(rx, ry, w, h),
                fit=fit_mode,
                rotation=int(layer.get('rotation', 0) or 0),
                opacity=opacity,
                fade_black=1.0,
                wipe=float(st['wipe']),
                grade=color_grading.settings(layer) if color_grading.rgb_active(layer) else None,
                saturation=color_grading.saturation(layer),
                opaque_bg=False,
            ))
            # Opaque occlusion culling when overlay covers the whole canvas with no transparency.
            if (opacity >= 0.999 and float(st['wipe']) >= 0.999 and fit_mode == 'fill'
                    and rx <= 1e-4 and ry <= 1e-4 and rx + w >= 1.0 - 1e-4 and ry + h >= 1.0 - 1e-4
                    and int(layer.get('rotation', 0) or 0) % 90 == 0):
                occludes_base = True
        return specs, occludes_base

    def _build_scene_at(self, seconds: float, *, playing: bool, fast: bool) -> gl_renderer.SceneSpec:
        clips = self.project.get('clips') or []
        rows = self.rows
        overlays, occludes_base = self._video_overlay_specs(seconds, playing=playing, fast=fast)

        base_a = None
        base_b = None
        trans_spec = None

        active = [
            (i, clips[i], rows[i])
            for i in range(len(clips))
            if rows[i]['start'] <= seconds < rows[i]['start'] + rows[i]['duration']
        ]
        if not active and clips:
            idx = len(clips) - 1 if seconds >= self.total else 0
            active = [(idx, clips[idx], rows[idx])]

        # Lookahead pre-roll of the next base clip 0.85s before cut/transition.
        if playing and active:
            last_idx = active[-1][0]
            if last_idx + 1 < len(clips):
                next_clip = clips[last_idx + 1]
                next_row = rows[last_idx + 1]
                until_next = next_row['start'] - seconds
                if 0.0 < until_next <= LOOKAHEAD_SECONDS and not model.is_still(next_clip):
                    slot = f'base_{(last_idx + 1) % 2}'
                    dec = self._decoders.get(slot, next_clip['path'])
                    dec.preroll(float(next_clip.get('in', 0.0)))

        if not occludes_base and active:
            if len(active) >= 2:
                i0, c0, r0 = active[0]
                i1, c1, r1 = active[1]
                base_a = self._layer_for_clip(c0, r0, f'base_{i0 % 2}', seconds, playing=playing, fast=fast)
                base_b = self._layer_for_clip(c1, r1, f'base_{i1 % 2}', seconds, playing=playing, fast=fast)
                overlap = max(1e-6, float(r0.get('overlap', 0.0) or (r0['start'] + r0['duration'] - r1['start'])))
                progress = max(0.0, min(1.0, (seconds - r1['start']) / overlap))
                t_key = c0.get('transition', 'fade')
                t_dir = c0.get('transition_direction', 'left')
                if t_key == 'slideright':
                    t_dir = 'right'
                elif t_key == 'wipeleft':
                    t_dir = 'left'
                trans_spec = gl_renderer.TransitionSpec(
                    kind=t_key,
                    progress=progress,
                    direction=t_dir,
                    colour=_hex_rgb(c0.get('transition_colour', transitions.DEFAULT_COLOUR)),
                )
            else:
                i0, c0, r0 = active[0]
                base_a = self._layer_for_clip(c0, r0, f'base_{i0 % 2}', seconds, playing=playing, fast=fast)

        cairo_ov = self._overlays.frame_at(self.project, seconds)

        scene = gl_renderer.SceneSpec(
            base_a=base_a,
            base_b=base_b,
            transition=trans_spec,
            overlays=overlays,
            cairo_overlay=cairo_ov,
            canvas_size=(int(self.project['width']), int(self.project['height'])),
            frame_token=(
                base_a.frame.frame_id if base_a else 0,
                base_b.frame.frame_id if base_b else 0,
                tuple(ov.frame.frame_id for ov in overlays),
                cairo_ov.frame.frame_id if cairo_ov else 0,
                round(seconds, 4),
                self._project_rev,
            ),
        )
        if base_a is not None or overlays or cairo_ov is not None:
            self.metrics.mark_picture_produced()
            self._last_scene = scene
        elif self._last_scene is not None:
            # Retain last good picture while a seek is in flight (zero black flash).
            return self._last_scene
        return scene

    def step(self) -> tuple[gl_renderer.SceneSpec | None, float, bool]:
        """Advance one VSync tick. Returns ``(scene, position_seconds, reached_end)``."""
        if self._closed:
            return self._last_scene, self.last_position, False
        pos = self.position()
        reached_end = False
        if self.playing and self.total > 0 and pos >= self.total:
            pos = self.total
            self.pause()
            self.ended = True
            reached_end = True
        scene = self._build_scene_at(pos, playing=self.playing, fast=self._scrub_fast)
        return scene, pos, reached_end
