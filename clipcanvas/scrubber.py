"""Reusable, full-resolution native decoding for interactive picture seeks.

Ordinary scenes use one paused GStreamer decoder and the shared Cairo layer
renderer. Scene overlaps and video overlays keep the export composition graph.
No proxy file, reduced resolution or background movie render is required.
"""
import math
from pathlib import Path
import shutil
import tempfile
import threading
import time

import cairo
import gi
gi.require_version('Gst', '1.0')
gi.require_version('Gdk', '3.0')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gst, Gdk, GdkPixbuf, GLib

from . import watermark
from . import color_grading, engine, model, platform_compat, visuals

platform_compat.configure_gstreamer()


class _FullRangeFilter:
    """Reconcile decoded YUV caps with the source's explicit full-range flag.

    Some MP4 demux/decoder combinations negotiate limited-range raw caps
    even when the source says full range. Correct the interpretation
    before videoconvert, without touching pixels, matrix, transfer or primaries.
    """
    # GStreamer's standard colorimetry aliases: range:matrix:transfer:primaries.
    _ALIASES = {'bt601': '2:4:16:4', 'bt709': '2:3:5:1',
                'smpte240m': '2:5:6:5', 'sRGB': '1:1:7:1',
                'bt2020': '2:6:11:7', 'bt2020-10': '2:6:13:7',
                'bt2100-pq': '2:6:14:7', 'bt2100-hlg': '2:6:15:7'}

    def __init__(self):
        self.element = Gst.ElementFactory.make('capssetter', None)
        if self.element is None:
            raise engine.RenderError('Full-range native preview is unavailable.')
        self.error = None
        self.pad = self.element.get_static_pad('sink')
        self.probe_id = self.pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._caps)

    def _caps(self, pad, info):
        event = info.get_event()
        if event.type == Gst.EventType.CAPS:
            caps = event.parse_caps()
            value = caps.get_structure(0).get_string('colorimetry')
            parts = self._ALIASES.get(value, value or '').split(':')
            if len(parts) == 4 and all(part.isdigit() for part in parts):
                # RGB output has already been converted. Do not reinterpret it.
                if parts[1] == '1' and parts[0] != '1':
                    self.error = 'Native decoder converted color before range correction.'
                else:
                    parts[0] = '1'
                    self.element.set_property('caps', Gst.Caps.from_string(
                        'video/x-raw,colorimetry='+':'.join(parts)))
                    self.error = None
            else:
                self.error = 'Native decoder did not supply usable color information.'
        return Gst.PadProbeReturn.OK

    def close(self):
        self.pad.remove_probe(self.probe_id)


class ScrubSession:
    """Worker-owned seeking with one decoder and two buffered source frames."""
    def __init__(self):
        self.pipeline = self.sink = self.path = None
        self._lock = threading.Lock()
        self.last_backend = None
        self.last_used_proxy = False
        self.auto_proxy = True
        self.open_count = 0
        self._source_pts = self._source_picture = None
        self._range_filter = None
        self._lease_dir = None
        self._clip_path = None
        self._clip_edge = None
        self._leased_proxy = False

    def close(self):
        with self._lock:
            pipeline, self.pipeline = self.pipeline, None
            range_filter, self._range_filter = self._range_filter, None
            lease_dir, self._lease_dir = self._lease_dir, None
            self.sink = self.path = None
            self._clip_path = self._clip_edge = None
            self._leased_proxy = False
            self._source_pts = self._source_picture = None
        if pipeline is not None:
            pipeline.set_state(Gst.State.NULL)
            pipeline.get_state(Gst.SECOND)
            pipeline = None
        if range_filter is not None:
            range_filter.close()
        if lease_dir is not None:
            shutil.rmtree(lease_dir, ignore_errors=True)

    @staticmethod
    def _check(cancel):
        if cancel is not None and cancel.is_set():
            raise engine.RenderCancelled('Preview seek cancelled.')

    def _resolve_input(self, clip_path, clip_edge):
        from . import preview_cache
        if self.pipeline is not None and self._clip_path == clip_path and self._clip_edge == clip_edge:
            if self._leased_proxy:
                # Retain the open lease across concurrent cache eviction or Clear.
                return self.path, True
            if not (clip_edge and preview_cache.available(clip_path, clip_edge)):
                return self.path, False
        self.close()
        if clip_edge:
            lease_dir = tempfile.mkdtemp(prefix='clipcanvas-scrub-lease-')
            leased = preview_cache.lease_available(clip_path, clip_edge, lease_dir)
            if leased is not None:
                with self._lock:
                    self._lease_dir = lease_dir
                    self._clip_path = clip_path
                    self._clip_edge = clip_edge
                    self._leased_proxy = True
                return leased, True
            shutil.rmtree(lease_dir, ignore_errors=True)
        with self._lock:
            self._clip_path = clip_path
            self._clip_edge = clip_edge
            self._leased_proxy = False
        return clip_path, False

    def _decoder(self, path):
        if self.pipeline is not None and self.path == path:
            return self.pipeline, self.sink
        if self.pipeline is not None:
            self.close()
        pipeline = Gst.ElementFactory.make('playbin', None)
        sink = Gst.ElementFactory.make('appsink', None)
        if pipeline is None or sink is None:
            raise engine.RenderError('Native preview decoding is unavailable.')
        sink.set_property('caps', Gst.Caps.from_string('video/x-raw,format=RGB'))
        sink.set_property('max-buffers', 2)
        sink.set_property('drop', False)
        sink.set_property('sync', False)
        pipeline.set_property('video-sink', sink)
        pipeline.set_property('audio-sink', Gst.ElementFactory.make('fakesink', None))
        pipeline.set_property('flags', 1)  # Decode the picture only.
        # Probe the actual decoder input, including a proxy when one is used.
        # Unknown/limited-range sources retain GStreamer's normal negotiation.
        range_filter = None
        if engine.probe(path).get('color_range') == 'pc':
            range_filter = _FullRangeFilter()
            pipeline.set_property('video-filter', range_filter.element)
        pipeline.set_property('uri', Path(path).resolve().as_uri())
        with self._lock:
            self.pipeline, self.sink, self.path = pipeline, sink, path
            self._range_filter = range_filter
            self.open_count += 1
        pipeline.set_state(Gst.State.PAUSED)
        return pipeline, sink

    def _picture(self, path, at, cancel):
        pipeline, sink = self._decoder(path)
        range_filter = self._range_filter
        bus = pipeline.get_bus()
        deadline = time.monotonic() + 8
        # Wait for the initial preroll so seek_simple can operate immediately.
        while self._source_pts is None and pipeline.get_state(0)[1] != Gst.State.PAUSED:
            self._check(cancel)
            message = bus.timed_pop_filtered(20*Gst.MSECOND, Gst.MessageType.ERROR)
            if message is not None:
                raise engine.RenderError(message.parse_error()[0].message)
            if time.monotonic() >= deadline:
                raise engine.RenderError('This clip took too long to open for scrubbing.')
        self._check(cancel)
        if self._source_pts is not None and abs(self._source_pts-at)<.001:
            return self._source_picture
        # Continue the warm decoder for short forward jumps. Proxies have short
        # half-second GOPs with zero B-frames, so flushing seeks beat long
        # sequential decodes beyond ~0.35 s; originals keep a 2 s window to
        # avoid re-decoding long camera GOPs.
        nearby_limit = 0.35 if self._leased_proxy else 2.0
        nearby = self._source_pts is not None and 0 <= at - self._source_pts <= nearby_limit
        if not nearby:
            pipeline.set_state(Gst.State.PAUSED)
            if not pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                        round(max(0, at)*Gst.SECOND)):
                raise engine.RenderError('Native seeking is unavailable for this clip.')
        while time.monotonic() < deadline:
            self._check(cancel)
            sample = sink.emit('try-pull-sample' if nearby else 'try-pull-preroll', 20*Gst.MSECOND)
            if sample is not None:
                if range_filter is not None and range_filter.error:
                    raise engine.RenderError(range_filter.error)
                buffer = sample.get_buffer()
                timestamp=buffer.pts
                segment=sample.get_segment()
                if segment is not None and timestamp!=Gst.CLOCK_TIME_NONE:
                    timestamp=segment.to_stream_time(Gst.Format.TIME,timestamp)
                pts = timestamp/Gst.SECOND if timestamp != Gst.CLOCK_TIME_NONE else at
                # Ignore a preroll from the preceding seek if a flush raced it.
                if pts + .002 < at:
                    continue
                info = sample.get_caps().get_structure(0)
                width, height = info.get_value('width'), info.get_value('height')
                stride = (width*3+3) & ~3
                data = buffer.extract_dup(0, buffer.get_size())
                if len(data) < stride*height:
                    stride = width*3
                picture=GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(data),
                    GdkPixbuf.Colorspace.RGB, False, 8, width, height, stride)
                self._source_pts,self._source_picture=pts,picture
                if not nearby:pipeline.set_state(Gst.State.PLAYING)
                return picture
            message = bus.pop_filtered(Gst.MessageType.ERROR)
            if message is not None:
                raise engine.RenderError(message.parse_error()[0].message)
        raise engine.RenderError('This clip took too long to seek.')

    def frame(self, project, seconds, cancel=None, preview_edge=0, *, auto_proxy=None):
        use_auto = self.auto_proxy if auto_proxy is None else bool(auto_proxy)
        try:
            return self._frame(project, seconds, cancel, preview_edge, auto_proxy=use_auto)
        except engine.RenderCancelled:
            self.close()
            raise

    def _frame(self, project, seconds, cancel=None, preview_edge=0, *, auto_proxy=True):
        from . import preview_cache
        self._check(cancel)
        fps = project['fps']
        seconds = max(0, min(float(seconds), model.project_duration(project)-1/fps))
        seconds = math.ceil(seconds*fps-1e-7)/fps
        rows = model.timeline(project)
        output_edge, proxy_policy = preview_cache.resolve_playback_profile(
            project, seconds, preview_edge, rows=rows, auto_enabled=auto_proxy,
        )
        active = [(clip, row) for clip, row in zip(project['clips'], rows)
                  if row['start'] <= seconds < row['start']+row['duration']]
        video_overlay = any(item.get('kind') == 'video' and item['start'] <= seconds < item['end']
                            for item in project.get('layers', []))
        if (len(active) != 1 or video_overlay or model.is_image(active[0][0])
                or watermark.active(active[0][0]) or color_grading.crayon_active(active[0][0])):
            self.last_backend = 'composition'
            result = engine.preview_frame(project, seconds, cancel, preview_edge, auto_proxy=auto_proxy)
            self.last_used_proxy = bool(result.get('used_proxy', False))
            return result
        clip, row = active[0]
        width, height = engine.preview_dimensions(project, output_edge)
        surface = cairo.ImageSurface(cairo.FORMAT_RGB24, width, height)
        cr = cairo.Context(surface)
        used_proxy = False
        if model.is_card(clip):
            cr.set_source_rgb(*visuals.graded_rgb(clip)); cr.paint()
        else:
            metadata = engine.probe(clip['path'])
            # Preserve unusual aspect/rotation metadata through the established
            # composition renderer rather than guessing at display geometry.
            if metadata['sample_aspect_ratio'] != 1:
                self.last_backend = 'composition'
                result = engine.preview_frame(project, seconds, cancel, preview_edge, auto_proxy=auto_proxy)
                self.last_used_proxy = bool(result.get('used_proxy', False))
                return result
            source_at = clip.get('in', 0)+(seconds-row['start'])*clip.get('speed', 1)
            source_at = min(source_at, clip['out']-1/max(1, metadata['fps']))
            try:
                clip_edge = proxy_policy.edge_for_clip(clip, metadata=metadata)
                path, used_proxy = self._resolve_input(clip['path'], clip_edge)
                pixbuf = self._picture(path, source_at, cancel)
            except engine.RenderCancelled:
                raise
            except Exception:
                self.close(); self.last_backend = 'composition'
                result = engine.preview_frame(project, seconds, cancel, preview_edge, auto_proxy=auto_proxy)
                self.last_used_proxy = bool(result.get('used_proxy', False))
                return result
            pixbuf = visuals.graded_picture(pixbuf, clip)
            rotation = {90: GdkPixbuf.PixbufRotation.CLOCKWISE,
                        180: GdkPixbuf.PixbufRotation.UPSIDEDOWN,
                        270: GdkPixbuf.PixbufRotation.COUNTERCLOCKWISE}.get(clip.get('rotation', 0))
            if rotation is not None: pixbuf = pixbuf.rotate_simple(rotation)
            if clip.get('flip_x'): pixbuf = pixbuf.flip(True)
            if clip.get('flip_y'): pixbuf = pixbuf.flip(False)
            factor = (min if clip.get('fit') == 'fit' else max)(width/pixbuf.get_width(), height/pixbuf.get_height())
            factor *= clip.get('zoom', 1)
            scaled_w, scaled_h = pixbuf.get_width()*factor, pixbuf.get_height()*factor
            x = (width-scaled_w)*(clip.get('position_x', .5) if scaled_w > width else .5)
            y = (height-scaled_h)*(clip.get('position_y', .5) if scaled_h > height else .5)
            x += clip.get('offset_x', 0)*width
            y += clip.get('offset_y', 0)*height
            cr.save(); cr.translate(x, y); cr.scale(factor, factor)
            Gdk.cairo_set_source_pixbuf(cr, pixbuf, 0, 0); cr.get_source().set_filter(cairo.FILTER_BILINEAR); cr.paint(); cr.restore()
        age, length = seconds-row['start'], row['duration']
        opacity = 1
        if clip.get('video_fade_in', 0): opacity = min(opacity, age/clip['video_fade_in'])
        if clip.get('video_fade_out', 0): opacity = min(opacity, (length-age)/clip['video_fade_out'])
        if opacity < 1:
            cr.set_source_rgba(0, 0, 0, max(0, 1-opacity)); cr.paint()
        self._check(cancel)
        visuals.draw(cr, project, seconds, (0, 0, width, height))
        self._check(cancel)
        picture = Gdk.pixbuf_get_from_surface(surface, 0, 0, width, height)
        self.last_backend = 'native'
        self.last_used_proxy = bool(used_proxy)
        return {'pixels': bytes(picture.get_pixels()), 'width': width, 'height': height,
                'stride': picture.get_rowstride(), 'position': seconds, 'used_proxy': bool(used_proxy)}
