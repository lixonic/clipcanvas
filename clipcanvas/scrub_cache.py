"""Background mmap-backed scrub frame cache and playback priority gate.

Indexes imported videos sequentially once in the background at a modest frame
rate (10 fps, capped at 1600 px on the longest side) into one compact,
memory-mapped JPEG pack per source file. Dragging the playhead pulls the
nearest frame in ~1-3 ms and composites grades, crops, overlays and captions
live on the GPU, avoiding multi-gigabyte MP4 proxy files while keeping 4K
long-GOP scrubbing responsive.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import io
import json
import mmap
import os
from pathlib import Path
import struct
import threading
import time

import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gst
from PIL import Image

from . import platform_compat

platform_compat.configure_gstreamer()

MAGIC = b'CCSC0001'
HEADER_FMT = '<8sdIII'
HEADER_SIZE = struct.calcsize(HEADER_FMT)
DEFAULT_FPS = 10.0
MAX_SIDE = 1600
JPEG_QUALITY = 80
MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB LRU cap
MAX_FILES = 256
RECIPE_TAG = 'jpeg80-1600-10fps-v1'


class _PlaybackGate:
    """Pauses background scrub indexing immediately whenever live playback runs."""

    def __init__(self):
        self._cond = threading.Condition()
        self._active = 0

    @property
    def is_playing(self) -> bool:
        with self._cond:
            return self._active > 0

    def acquire(self) -> None:
        with self._cond:
            self._active += 1

    def release(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            if self._active == 0:
                self._cond.notify_all()

    def wait_until_idle(self, stop_event: threading.Event | None = None, poll: float = 0.1) -> bool:
        """Block until no playback is active. Returns False if stopped."""
        with self._cond:
            while self._active > 0:
                if stop_event is not None and stop_event.is_set():
                    return False
                self._cond.wait(timeout=poll)
            return not (stop_event is not None and stop_event.is_set())


PLAYBACK_GATE = _PlaybackGate()


def cache_directory() -> Path:
    folder = platform_compat.cache_dir() / 'scrub-v1'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _fingerprint(path: str | Path, stat=None) -> tuple[Path, os.stat_result, str]:
    source = Path(path).expanduser().resolve()
    info = stat if stat is not None else source.stat()
    payload = [str(source), info.st_size, info.st_mtime_ns, RECIPE_TAG]
    key = hashlib.sha256(json.dumps(payload).encode('utf-8')).hexdigest()
    return source, info, key


def _cache_path(path: str | Path, stat=None) -> Path:
    _, _, key = _fingerprint(path, stat=stat)
    return cache_directory() / (key + '.scrub')


def _trim_cache(max_bytes: int = MAX_BYTES, max_files: int = MAX_FILES) -> None:
    try:
        folder = cache_directory()
        entries = []
        total = 0
        for item in folder.iterdir():
            if item.suffix != '.scrub':
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            entries.append((st.st_atime, st.st_size, item))
            total += st.st_size
        entries.sort(key=lambda row: row[0])
        while entries and (total > max_bytes or len(entries) > max_files):
            _, size, item = entries.pop(0)
            try:
                item.unlink(missing_ok=True)
                total -= size
            except OSError:
                pass
    except OSError:
        pass


class _MappedPack:
    """Memory-mapped indexed JPEG frame pack for O(1) slice lookups."""

    def __init__(self, file_path: Path):
        self.file_path = file_path
        self._fd = os.open(str(file_path), os.O_RDONLY)
        try:
            size = os.fstat(self._fd).st_size
            if size < HEADER_SIZE + 8:
                raise ValueError('Truncated scrub pack header')
            self._mm = mmap.mmap(self._fd, 0, access=mmap.ACCESS_READ)
            magic, fps, count, src_w, src_h = struct.unpack_from(HEADER_FMT, self._mm, 0)
            if magic != MAGIC or count == 0 or fps <= 0:
                raise ValueError('Invalid scrub pack metadata')
            table_end = HEADER_SIZE + (count + 1) * 8
            if size < table_end:
                raise ValueError('Truncated scrub offset table')
            offsets = struct.unpack_from(f'<{count + 1}Q', self._mm, HEADER_SIZE)
            if offsets[-1] > size:
                raise ValueError('Scrub pack offset out of bounds')
            self.fps = float(fps)
            self.count = int(count)
            self.src_width = int(src_w)
            self.src_height = int(src_h)
            self.offsets = offsets
        except Exception:
            if hasattr(self, '_mm'):
                self._mm.close()
            os.close(self._fd)
            raise

    def frame_index(self, seconds: float) -> int:
        idx = int(round(max(0.0, float(seconds)) * self.fps))
        return max(0, min(self.count - 1, idx))

    def jpeg_bytes(self, index: int) -> bytes:
        start = self.offsets[index]
        end = self.offsets[index + 1]
        return bytes(self._mm[start:end])

    def close(self) -> None:
        try:
            self._mm.close()
        except Exception:
            pass
        try:
            os.close(self._fd)
        except Exception:
            pass


def _target_size(width: int, height: int, max_side: int = MAX_SIDE) -> tuple[int, int]:
    if width <= 0 or height <= 0:
        return 2, 2
    longest = max(width, height)
    if longest <= max_side:
        return max(2, width & ~1), max(2, height & ~1)
    scale = max_side / float(longest)
    tw = max(2, int(round(width * scale / 2.0)) * 2)
    th = max(2, int(round(height * scale / 2.0)) * 2)
    return tw, th


def build_pack(path: str | Path, *, fps: float = DEFAULT_FPS, max_side: int = MAX_SIDE,
               stop_event: threading.Event | None = None,
               gate: _PlaybackGate | None = PLAYBACK_GATE) -> Path | None:
    """Decode ``path`` sequentially once and write an indexed JPEG scrub pack."""
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        return None
    target = _cache_path(source)
    if target.is_file():
        return target

    uri = source.as_uri()
    # Decode natively and convert only kept frames (videorate drops excess
    # frames *before* scaling and RGB conversion so 4K indexing runs fast).
    pipeline = Gst.ElementFactory.make('playbin', None)
    if pipeline is None:
        return None
    bin_el = Gst.parse_bin_from_description(
        f'videorate drop-only=true max-rate={max(1, int(round(fps)))} '
        '! videoscale method=bilinear ! videoconvert '
        '! video/x-raw,format=RGB ! appsink name=sink sync=false max-buffers=2 drop=false',
        True,
    )
    if bin_el is None:
        return None
    sink = bin_el.get_by_name('sink')
    if sink is None:
        return None
    pipeline.set_property('video-sink', bin_el)
    pipeline.set_property('audio-sink', Gst.ElementFactory.make('fakesink', None))
    pipeline.set_property('flags', 1)  # Video only.
    pipeline.set_property('uri', uri)

    frames_jpeg: list[bytes] = []
    src_w = src_h = 0
    partial = target.with_suffix(f'.part.{os.getpid()}.{threading.get_ident()}')
    bus = pipeline.get_bus()
    try:
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            return None
        interval = 1.0 / float(fps)
        next_slot = 0
        last_jpeg: bytes | None = None
        while True:
            if stop_event is not None and stop_event.is_set():
                return None
            if gate is not None and gate.is_playing:
                pipeline.set_state(Gst.State.PAUSED)
                if not gate.wait_until_idle(stop_event):
                    return None
                pipeline.set_state(Gst.State.PLAYING)
            sample = sink.emit('try-pull-sample', 50 * Gst.MSECOND)
            if sample is None:
                msg = bus.pop_filtered(Gst.MessageType.EOS | Gst.MessageType.ERROR)
                if msg is not None:
                    if msg.type == Gst.MessageType.ERROR:
                        return None
                    break
                continue
            buf = sample.get_buffer()
            caps = sample.get_caps().get_structure(0)
            w = caps.get_value('width')
            h = caps.get_value('height')
            if w <= 0 or h <= 0:
                continue
            pts_ns = buf.pts
            if pts_ns == Gst.CLOCK_TIME_NONE:
                pts = next_slot * interval
            else:
                seg = sample.get_segment()
                if seg is not None:
                    pts_ns = seg.to_stream_time(Gst.Format.TIME, pts_ns)
                pts = max(0.0, pts_ns / float(Gst.SECOND))

            # Skip frames ahead of schedule; encode at most once per slot.
            if pts + 0.5 * interval < next_slot * interval:
                continue

            src_w, src_h = w, h
            stride = (w * 3 + 3) & ~3
            raw = buf.extract_dup(0, buf.get_size())
            if len(raw) < stride * h:
                stride = w * 3
            img = Image.frombytes('RGB', (w, h), raw, 'raw', 'RGB', stride, 1)
            tw, th = _target_size(w, h, max_side=max_side)
            if (tw, th) != (w, h):
                img = img.resize((tw, th), Image.Resampling.BILINEAR)
            out = io.BytesIO()
            img.save(out, format='JPEG', quality=JPEG_QUALITY, optimize=False)
            jpeg = out.getvalue()
            last_jpeg = jpeg

            # Fill any skipped slots (e.g. VFR or low-fps recordings) by reusing the frame bytes.
            while next_slot * interval <= pts + 0.5 * interval:
                frames_jpeg.append(jpeg)
                next_slot += 1
                # Guard against corrupted multi-hour PTS jumps.
                if next_slot > 360000:
                    break
            if next_slot > 360000:
                break

        if not frames_jpeg and last_jpeg is not None:
            frames_jpeg.append(last_jpeg)
        if not frames_jpeg:
            return None

        count = len(frames_jpeg)
        data_offset = HEADER_SIZE + (count + 1) * 8
        offsets = [data_offset]
        cursor = data_offset
        for blob in frames_jpeg:
            cursor += len(blob)
            offsets.append(cursor)

        with open(partial, 'wb') as handle:
            handle.write(struct.pack(HEADER_FMT, MAGIC, float(fps), count, src_w, src_h))
            handle.write(struct.pack(f'<{count + 1}Q', *offsets))
            for blob in frames_jpeg:
                handle.write(blob)
        os.replace(partial, target)
        _trim_cache()
        return target
    except Exception:
        return None
    finally:
        pipeline.set_state(Gst.State.NULL)
        pipeline.get_state(Gst.SECOND)
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass


class ScrubCache:
    """Thread-safe background builder and O(1) mmap reader for scrub frames."""

    def __init__(self, *, fps: float = DEFAULT_FPS, max_side: int = MAX_SIDE,
                 gate: _PlaybackGate = PLAYBACK_GATE):
        self.fps = float(fps)
        self.max_side = int(max_side)
        self.gate = gate
        self._lock = threading.Lock()
        self._packs: dict[str, _MappedPack] = {}
        self._decoded: OrderedDict[tuple[str, int], tuple[bytes, int, int]] = OrderedDict()
        self._queue: list[str] = []
        self._queued_set: set[str] = set()
        self._working: str | None = None
        self._failed: set[str] = set()
        self._stop = threading.Event()
        self._worker_cond = threading.Condition(self._lock)
        self._worker: threading.Thread | None = None

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, name='clipcanvas-scrub-cache', daemon=True)
            self._worker.start()

    def schedule(self, path: str | Path) -> None:
        """Queue ``path`` for background scrub indexing (no-op if already ready)."""
        if not path:
            return
        try:
            key = str(Path(path).expanduser().resolve())
        except OSError:
            return
        with self._lock:
            if key in self._packs or key in self._queued_set or key == self._working or key in self._failed:
                return
            # Load immediately if a pack is already cached on disk from a previous session.
            try:
                disk = _cache_path(key)
            except OSError:
                return
            if disk.is_file():
                try:
                    self._packs[key] = _MappedPack(disk)
                    return
                except Exception:
                    try:
                        disk.unlink(missing_ok=True)
                    except OSError:
                        pass
            self._queue.append(key)
            self._queued_set.add(key)
            self._ensure_worker()
            self._worker_cond.notify()

    def has(self, path: str | Path) -> bool:
        try:
            key = str(Path(path).expanduser().resolve())
        except OSError:
            return False
        with self._lock:
            if key in self._packs:
                return True
            try:
                disk = _cache_path(key)
            except OSError:
                return False
            if disk.is_file():
                try:
                    self._packs[key] = _MappedPack(disk)
                    return True
                except Exception:
                    return False
        return False

    def frame_index(self, path: str | Path, seconds: float) -> int | None:
        try:
            key = str(Path(path).expanduser().resolve())
        except OSError:
            return None
        with self._lock:
            pack = self._packs.get(key)
            if pack is None:
                return None
            return pack.frame_index(seconds)

    def get_frame(self, path: str | Path, seconds: float) -> tuple[bytes, int, int] | None:
        """Return ``(rgb_bytes, width, height)`` for the nearest cached frame, or None."""
        try:
            key = str(Path(path).expanduser().resolve())
        except OSError:
            return None
        with self._lock:
            pack = self._packs.get(key)
            if pack is None:
                try:
                    disk = _cache_path(key)
                except OSError:
                    return None
                if not disk.is_file():
                    return None
                try:
                    pack = _MappedPack(disk)
                    self._packs[key] = pack
                except Exception:
                    return None
            idx = pack.frame_index(seconds)
            cache_key = (key, idx)
            hit = self._decoded.get(cache_key)
            if hit is not None:
                self._decoded.move_to_end(cache_key)
                return hit
            jpeg = pack.jpeg_bytes(idx)

        try:
            with Image.open(io.BytesIO(jpeg)) as im:
                rgb_im = im.convert('RGB')
                w, h = rgb_im.size
                raw = rgb_im.tobytes()
        except Exception:
            return None

        result = (raw, w, h)
        with self._lock:
            self._decoded[(key, idx)] = result
            self._decoded.move_to_end((key, idx))
            while len(self._decoded) > 8:
                self._decoded.popitem(last=False)
        return result

    def forget(self, path: str | Path) -> None:
        try:
            key = str(Path(path).expanduser().resolve())
        except OSError:
            return
        with self._lock:
            pack = self._packs.pop(key, None)
            if pack is not None:
                pack.close()
            self._queued_set.discard(key)
            self._failed.discard(key)
            self._queue = [item for item in self._queue if item != key]
            for ck in [k for k in self._decoded if k[0] == key]:
                self._decoded.pop(ck, None)

    def close(self) -> None:
        with self._lock:
            self._stop.set()
            self._queue.clear()
            self._queued_set.clear()
            self._worker_cond.notify_all()
            packs = list(self._packs.values())
            self._packs.clear()
            self._decoded.clear()
        for pack in packs:
            pack.close()

    def _run(self) -> None:
        while True:
            with self._lock:
                while not self._queue and not self._stop.is_set():
                    self._worker_cond.wait(timeout=0.5)
                if self._stop.is_set():
                    return
                key = self._queue.pop(0)
                self._queued_set.discard(key)
                self._working = key
            if not self.gate.wait_until_idle(self._stop):
                return
            built = build_pack(key, fps=self.fps, max_side=self.max_side,
                               stop_event=self._stop, gate=self.gate)
            with self._lock:
                self._working = None
                if self._stop.is_set():
                    return
                if built is not None and built.is_file():
                    try:
                        self._packs[key] = _MappedPack(built)
                    except Exception:
                        self._failed.add(key)
                else:
                    self._failed.add(key)


_GLOBAL_CACHE: ScrubCache | None = None
_GLOBAL_LOCK = threading.Lock()


def shared() -> ScrubCache:
    global _GLOBAL_CACHE
    with _GLOBAL_LOCK:
        if _GLOBAL_CACHE is None:
            _GLOBAL_CACHE = ScrubCache()
        return _GLOBAL_CACHE
