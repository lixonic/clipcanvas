"""Local video preview, rendered via OpenGL (Gtk.GLArea) with Cairo fallback.

When OpenGL is available (standard Ubuntu desktop Wayland/X11), ``VideoCanvas``
runs the zero-proxy, zero-buffering ``RealtimePlayer`` GPU compositor directly
inside a ``Gtk.GLArea`` with a transparent vector Cairo overlay for crop and
layer handles. On headless or software-only environments (such as OffscreenWindow
unit tests or ``CLIPCANVAS_NO_GL=1``), it falls back seamlessly to Cairo.
"""

import logging
import math
import os
from pathlib import Path
import threading

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Gst", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gst, Gtk, Pango, PangoCairo
from . import gl_renderer, platform_compat, realtime_player, ui_theme
from .live_player import StreamPlayer


platform_compat.configure_gstreamer()
_LOG = logging.getLogger(__name__)


class VideoCanvas(Gtk.EventBox):
    """A lightweight GPU-accelerated preview player with callbacks in seconds.

    ``set_still`` supports a crop position from 0 to 1 on each axis and saved
    clip zoom. Composed previews already contain their crop and use ``fit``.
    """

    def __init__(self):
        super().__init__()
        self.set_visible_window(True)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_size_request(240, 180)

        self._gl_enabled = os.environ.get("CLIPCANVAS_NO_GL", "0") not in ("1", "true", "True")
        self._gl_active = False
        self._gl_renderer = gl_renderer.GLRenderer()
        self._gl_scene = None
        self._gl_pixbuf_cache = (None, None)  # (GdkPixbuf, FrameData)
        self._painted_rt_token = None

        self._overlay = Gtk.Overlay()
        self._gl_area = Gtk.GLArea()
        self._gl_area.set_hexpand(True)
        self._gl_area.set_vexpand(True)
        self._gl_area.set_auto_render(True)
        self._gl_area.set_has_alpha(False)
        self._gl_area.connect("realize", self._on_gl_realize)
        self._gl_area.connect("render", self._on_gl_render)
        self._gl_area.connect("unrealize", self._on_gl_unrealize)

        self._overlay_area = Gtk.DrawingArea()
        self._overlay_area.set_hexpand(True)
        self._overlay_area.set_vexpand(True)
        self._overlay_area.set_app_paintable(True)
        self._overlay_area.connect("draw", self._draw)

        if self._gl_enabled:
            self._overlay.add(self._gl_area)
            self._overlay.add_overlay(self._overlay_area)
        else:
            self._overlay.add(self._overlay_area)
        self.add(self._overlay)
        self._overlay.show_all()

        self.aspect_width = 16
        self.aspect_height = 9
        self._frame = None
        self._frame_token = None
        self._frame_surface = None
        self._frame_surface_source = None
        self._painted_live_frame = None
        self.fit = "fit"
        self.position_x = 0.5
        self.position_y = 0.5
        self.clip_zoom = 1.0
        self.offset_x = self.offset_y = 0.0
        self.playing = False
        self.loading = False
        self.on_position = None
        self.on_error = None
        self.on_end = None
        self.on_loading = None
        self.on_overlay_draw = None
        self.canvas_rect = None
        self.viewport_rect = None
        self.preview_zoom = 1.0
        self.preview_edge = 0
        self.manage_proxies = False
        self.auto_proxy = True
        self.pan_x = self.pan_y = 0.0
        self.on_view_changed = None
        self._pan_drag = None
        self.composited = False
        self.hide_placeholder = False
        self._loaded = False
        self._destroyed = False
        self._generation = 0
        self._latest_frame = None
        self._frame_lock = threading.Lock()
        self._frame_tick_id = 0
        self._last_position = 0.0
        self._last_duration = 0.0
        self._pending_seek = None
        self._freeze_frame = False
        self._stream_live = None
        self._realtime = None
        self._realtime_live = False
        self._live_frame_ready = False
        self._pipeline = Gst.ElementFactory.make("playbin", None)
        self._sink = Gst.ElementFactory.make("appsink", None)
        if self._pipeline is None or self._sink is None:
            raise RuntimeError("GStreamer playback components are missing.")
        self._sink.set_property("caps", Gst.Caps.from_string("video/x-raw,format=RGB,pixel-aspect-ratio=1/1"))
        self._sink.set_property("emit-signals", True)
        self._sink.set_property("max-buffers", 1)
        self._sink.set_property("drop", True)
        self._sink.set_property("sync", True)
        self._sample_handler = self._sink.connect("new-sample", self._new_sample)
        self._preroll_handler = self._sink.connect("new-preroll", self._new_preroll)
        self._pipeline.set_property("video-sink", self._sink)
        if os.environ.get("CLIPCANVAS_AUDIO_SINK") == "fakesink" or not platform_compat.windows_has_audio_output():
            audio = Gst.ElementFactory.make("fakesink", None)
            if audio is not None:
                audio.set_property("sync", True)
        else:
            audio = Gst.ElementFactory.make("autoaudiosink", None)
        if audio is not None:
            self._pipeline.set_property("audio-sink", audio)
        self._bus = self._pipeline.get_bus()
        self._bus.add_signal_watch()
        self._bus_handler = self._bus.connect("message", self._message)
        self.connect("size-allocate", lambda *_: self._view_rect())
        self.connect("style-updated", lambda _: self.queue_draw())
        self.connect("destroy", self._cleanup)
        self.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK |
                        Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK |
                        Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_MOTION_MASK)
        self.connect('scroll-event', self._scroll_view)
        self.connect('button-press-event', self._pan_press)
        self.connect('motion-notify-event', self._pan_motion)
        self.connect('button-release-event', self._pan_release)
        self.set_can_focus(True)
        self._timer_id = GLib.timeout_add(100, self._tick)

    def add_events(self, events):
        super().add_events(events)
        if hasattr(self, '_overlay_area') and self._overlay_area is not None:
            self._overlay_area.add_events(events)

    @property
    def gl_ready(self):
        return bool(self._gl_active and self._gl_renderer.ready)

    @property
    def realtime(self):
        return self._realtime is not None

    @property
    def _live(self):
        return self._realtime if (self._realtime is not None and self._realtime_live) else self._stream_live

    @_live.setter
    def _live(self, value):
        self._stream_live = value

    def _snapshot_realtime_frame(self):
        """Lazily read back the current GPU scene into a GdkPixbuf when requested."""
        if (self._realtime is None or self._gl_scene is None
                or not self._gl_active or not self._gl_renderer.ready):
            return self._frame
        scene = self._gl_scene
        has_visual = (scene.base_a is not None or scene.base_b is not None
                      or bool(scene.overlays) or scene.cairo_overlay is not None)
        if not has_visual:
            return self._frame
        from . import engine, preview_cache
        project = self._realtime.project
        edge = self.preview_edge
        if edge == 'auto':
            edge = preview_cache.resolve_playback_profile(
                project, self._last_position, edge, auto_enabled=self.auto_proxy,
            )[0]
        w, h = engine.preview_dimensions(project, edge)
        token = (scene.frame_token, w, h)
        if self._frame is not None and self._frame_token == token:
            return self._frame
        try:
            self._gl_area.make_current()
            raw = self._gl_renderer.render_to_rgb(scene, w, h)
            if raw is not None:
                self._frame = GdkPixbuf.Pixbuf.new_from_bytes(
                    GLib.Bytes.new(raw), GdkPixbuf.Colorspace.RGB, False, 8, w, h, w * 3,
                )
                self._frame_token = token
        except Exception:
            _LOG.exception('Could not snapshot GPU preview frame')
        return self._frame

    @property
    def frame(self):
        if self._realtime is not None and self._gl_scene is not None:
            return self._snapshot_realtime_frame()
        return self._frame

    @frame.setter
    def frame(self, value):
        self._frame = value
        self._frame_token = None

    def queue_draw(self):
        super().queue_draw()
        if hasattr(self, '_overlay_area') and self._overlay_area is not None:
            self._overlay_area.queue_draw()
        if self._gl_active and hasattr(self, '_gl_area') and self._gl_area is not None:
            self._gl_area.queue_render()

    def _on_gl_realize(self, area):
        if not self._gl_enabled:
            return
        area.make_current()
        if area.get_error() is not None:
            self._gl_active = False
            area.hide()
            return
        if self._gl_renderer.initialize():
            self._gl_active = True
        else:
            self._gl_active = False
            area.hide()

    def _on_gl_unrealize(self, area):
        if self._gl_active:
            area.make_current()
            self._gl_renderer.destroy()
            self._gl_active = False

    def _bg_rgb(self):
        color = Gdk.RGBA()
        color.parse(ui_theme.palette(self)['background'])
        return (color.red, color.green, color.blue)

    def _pixbuf_frame_data(self, pixbuf):
        cached_pb, cached_fd = self._gl_pixbuf_cache
        if cached_pb is pixbuf and cached_fd is not None:
            return cached_fd
        has_alpha = pixbuf.get_has_alpha()
        fmt = 'RGBA' if has_alpha else 'RGB'
        w, h = pixbuf.get_width(), pixbuf.get_height()
        stride = pixbuf.get_rowstride()
        raw = bytes(pixbuf.get_pixels())
        fd = gl_renderer.FrameData(fmt=fmt, width=w, height=h, planes=((raw, stride),))
        self._gl_pixbuf_cache = (pixbuf, fd)
        return fd

    def _on_gl_render(self, area, _context):
        if not self._gl_active or not self._gl_renderer.ready:
            return False
        width = max(1, self.get_allocated_width())
        height = max(1, self.get_allocated_height())
        scale = max(1, area.get_scale_factor())
        cx, cy, cw, ch = self._view_rect()
        bg = self._bg_rgb()

        if self._realtime is not None and self._gl_scene is not None:
            scene = self._gl_scene
            scene.clear_color = bg
            self._gl_renderer.render(scene, width, height, scale, self.canvas_rect, self.viewport_rect)
            if scene.frame_token is not None and scene.frame_token != self._painted_rt_token:
                self._painted_rt_token = scene.frame_token
                self._realtime.metrics.mark_gtk_paint()
            return True

        if self._frame is not None:
            fd = self._pixbuf_frame_data(self._frame)
            layer = gl_renderer.LayerSpec(
                slot='pixbuf_frame',
                frame=fd,
                fit=self.fit,
                zoom=self.clip_zoom,
                position_x=self.position_x,
                position_y=self.position_y,
                offset_x=self.offset_x,
                offset_y=self.offset_y,
                opaque_bg=True,
            )
            scene = gl_renderer.SceneSpec(base_a=layer, clear_color=bg)
            self._gl_renderer.render(scene, width, height, scale, self.canvas_rect, self.viewport_rect)
            if (self._stream_live is not None and self._live_frame_ready
                    and self._painted_live_frame is not self._frame
                    and hasattr(self._stream_live, 'metrics')):
                self._painted_live_frame = self._frame
                self._stream_live.metrics.mark_gtk_paint()
            return True

        empty = gl_renderer.SceneSpec(clear_color=bg)
        self._gl_renderer.render(empty, width, height, scale, self.canvas_rect, self.viewport_rect)
        return True

    def set_preview_zoom(self, factor, reset_pan=False):
        self.preview_zoom = max(.25, min(4, float(factor)))
        if reset_pan or self.preview_zoom <= 1:
            self.pan_x = self.pan_y = 0
        self._view_rect()
        self.queue_draw()
        self._notify(self.on_view_changed, self.preview_zoom)

    def reset_view(self):
        self.set_preview_zoom(1, reset_pan=True)

    def zoom_step(self, direction):
        steps = (.25, .5, .75, 1, 1.25, 1.5, 2, 3, 4)
        choices = [step for step in steps if (step-self.preview_zoom)*direction > .001]
        if choices:
            self.set_preview_zoom(min(choices) if direction > 0 else max(choices))

    def _scroll_view(self, widget, event):
        dx, dy = 0., 0.
        if event.direction == Gdk.ScrollDirection.UP:
            dy = -1
        elif event.direction == Gdk.ScrollDirection.DOWN:
            dy = 1
        elif event.direction == Gdk.ScrollDirection.LEFT:
            dx = -1
        elif event.direction == Gdk.ScrollDirection.RIGHT:
            dx = 1
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, dx, dy = event.get_scroll_deltas()
            if not ok:
                return False
        if event.state & Gdk.ModifierType.CONTROL_MASK:
            if abs(dy) > .01:
                self.zoom_step(-1 if dy > 0 else 1)
            return True
        if self.preview_zoom <= 1:
            return False
        if event.state & Gdk.ModifierType.SHIFT_MASK and abs(dx) < .001:
            dx, dy = dy, 0.
        self._view_rect()
        before = self.pan_x, self.pan_y
        self.pan_x -= dx*48
        self.pan_y -= dy*48
        self._view_rect()
        if before == (self.pan_x, self.pan_y):
            return False
        self.queue_draw()
        return True

    def _pan_press(self, widget, event):
        if self.preview_zoom <= 1 or not (event.button == 2 or
                (event.button == 1 and event.state & Gdk.ModifierType.SHIFT_MASK)):
            return False
        self._pan_drag = (event.x, event.y, self.pan_x, self.pan_y)
        if self.get_window():
            self.get_window().set_cursor(Gdk.Cursor.new_from_name(self.get_display(), 'grabbing'))
        return True

    def _pan_motion(self, widget, event):
        if self._pan_drag is None:
            return False
        x, y, px, py = self._pan_drag
        self.pan_x, self.pan_y = px+event.x-x, py+event.y-y
        self._view_rect()
        self.queue_draw()
        return True

    def _pan_release(self, widget, event):
        if self._pan_drag is None:
            return False
        self._pan_drag = None
        if self.get_window():
            self.get_window().set_cursor(None)
        return True

    def _view_rect(self):
        width, height = self.get_allocated_width(), self.get_allocated_height()
        padding = min(28, width/12, height/12)
        available_w, available_h = max(1, width-2*padding), max(1, height-2*padding)
        scale = min(available_w/self.aspect_width, available_h/self.aspect_height)
        cw = self.aspect_width*scale*self.preview_zoom
        ch = self.aspect_height*scale*self.preview_zoom
        vw, vh = min(cw, available_w), min(ch, available_h)
        self.viewport_rect = ((width-vw)/2, (height-vh)/2, vw, vh)
        mx, my = max(0, (cw-vw)/2), max(0, (ch-vh)/2)
        self.pan_x, self.pan_y = max(-mx, min(mx, self.pan_x)), max(-my, min(my, self.pan_y))
        self.canvas_rect = ((width-cw)/2+self.pan_x, (height-ch)/2+self.pan_y, cw, ch)
        return self.canvas_rect

    def set_composed_frame(self, picture, duration):
        self.stop()
        self.fit = 'fit'
        self.clip_zoom = 1.0
        self.offset_x = self.offset_y = 0.0
        self.composited = True
        self._last_position, self._last_duration = picture['position'], duration
        self.frame = GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(picture['pixels']),
            GdkPixbuf.Colorspace.RGB, False, 8, picture['width'], picture['height'], picture.get('stride', picture['width']*3))
        self.queue_draw()

    def set_aspect(self, width, height):
        if width <= 0 or height <= 0:
            raise ValueError("The canvas dimensions must be positive.")
        self.aspect_width, self.aspect_height = width, height
        self._view_rect()
        self.queue_draw()

    def set_still(self, pixbuf, fit="fill", position_x=0.5, position_y=0.5, zoom=1.0, offset_x=0.0, offset_y=0.0):
        self.stop()
        self.composited = False
        self._loaded = False
        self.frame = pixbuf
        self.fit = "fit" if fit == "fit" else "fill"
        self.position_x = max(0.0, min(1.0, float(position_x)))
        self.position_y = max(0.0, min(1.0, float(position_y)))
        self.clip_zoom = max(1.0, min(4.0, float(zoom)))
        self.offset_x, self.offset_y = max(-1., min(1., float(offset_x))), max(-1., min(1., float(offset_y)))
        self.queue_draw()

    def load(self, path, autoplay=True):
        self.stop()
        media = Path(path).expanduser().resolve()
        if not media.is_file():
            self._notify(self.on_error, "The preview video could not be found.")
            return
        self._pipeline.set_property("uri", media.as_uri())
        self.fit = "fit"
        self.clip_zoom = 1.0
        self.offset_x = self.offset_y = 0.0
        self.position_x = self.position_y = 0.5
        self._loaded = True
        self._last_position = self._last_duration = 0.0
        self._pending_seek = None
        self.playing = bool(autoplay)
        self._start_frame_updates()
        result = self._pipeline.set_state(Gst.State.PLAYING if autoplay else Gst.State.PAUSED)
        if result == Gst.StateChangeReturn.FAILURE:
            self.playing = False
            self._notify(self.on_error, "This video could not be played. Try exporting the preview again.")

    @property
    def live(self):
        return self._stream_live is not None or (self._realtime is not None and self._realtime_live)

    def _realtime_wakeup(self):
        if self._destroyed or self._realtime is None:
            return False
        scene, pos, ended = self._realtime.step()
        if scene is not None:
            self._gl_scene = scene
            self._live_frame_ready = True
            self._realtime.metrics.mark_gtk_handoff()
        self._last_position = pos
        if self._gl_active:
            self._gl_area.queue_render()
        if ended:
            self.playing = False
            self._notify(self.on_position, self.duration(), self.duration())
            self._notify(self.on_end)
        return False

    def scrub_project(self, project, seconds, *, fast=True):
        """Show an instant GPU-composited frame at ``seconds`` with zero proxy transcoding.

        Returns True when handled natively by the GPU realtime engine.
        """
        if self._destroyed or not self.gl_ready or not realtime_player.supports(project):
            return False
        self.fit = 'fit'
        self.clip_zoom = 1.0
        self.offset_x = self.offset_y = 0.0
        self.composited = True
        self._loaded = True
        self._freeze_frame = False
        if self._stream_live is not None:
            self._stream_live.stop()
            self._stream_live = None
        self._pipeline.set_state(Gst.State.NULL)
        if self._realtime is None or self._realtime._closed:
            self._generation += 1
            self._realtime = realtime_player.RealtimePlayer(
                project, seconds, autoplay=False,
                on_render=self._realtime_wakeup,
                volume=self._pipeline.get_property('volume'),
                preview_edge=self.preview_edge,
            )
            self._start_frame_updates()
        else:
            if self._realtime.playing:
                self._realtime.pause()
            self._realtime.preview_edge = 0 if self.preview_edge in (None, 'auto') else int(self.preview_edge)
            self._realtime.update_project(project)
            self._realtime.seek(seconds, fast=fast)
        self.playing = False
        self._realtime_live = False
        self._set_loading(False)
        scene, pos, _ = self._realtime.step()
        if not fast and (scene is None or (scene.base_a is None and not scene.overlays and scene.cairo_overlay is None)):
            scene = self._realtime.wait_ready(timeout=0.5)
        self._last_position = pos
        self._last_duration = self._realtime.total
        if scene is not None:
            self._gl_scene = scene
            self._live_frame_ready = True
        self.queue_draw()
        return True

    def update_live_project(self, project):
        """Apply live edits in place on the active GPU realtime engine (zero flash)."""
        if self._destroyed or self._realtime is None:
            return False
        if not realtime_player.supports(project):
            self.stop()
            return False
        self._realtime.update_project(project)
        scene, pos, _ = self._realtime.step()
        self._last_position = pos
        self._last_duration = self._realtime.total
        if scene is not None:
            self._gl_scene = scene
        self.queue_draw()
        return True

    def load_project(self, project, start=0, autoplay=True):
        # Fast zero-proxy, zero-buffering GPU realtime engine when OpenGL is active.
        if self.gl_ready and realtime_player.supports(project):
            if self._stream_live is not None:
                self._stream_live.stop()
                self._stream_live = None
            self._pipeline.set_state(Gst.State.NULL)
            self.fit = 'fit'
            self.clip_zoom = 1.0
            self.offset_x = self.offset_y = 0.0
            self.composited = True
            self._loaded = True
            self._freeze_frame = False
            self.playing = bool(autoplay)
            self._realtime_live = True
            self._set_loading(False)
            if self._realtime is not None and not self._realtime._closed:
                self._realtime.preview_edge = 0 if self.preview_edge in (None, 'auto') else int(self.preview_edge)
                self._realtime.update_project(project)
                self._realtime.seek(start, fast=False)
                if autoplay:
                    self._realtime.play()
                else:
                    self._realtime.pause()
            else:
                self._generation += 1
                self._realtime = realtime_player.RealtimePlayer(
                    project, start, autoplay,
                    on_render=self._realtime_wakeup,
                    volume=self._pipeline.get_property('volume'),
                    preview_edge=self.preview_edge,
                )
            self._last_position = self._realtime.last_position
            self._last_duration = self._realtime.total
            self._start_frame_updates()
            scene, pos, _ = self._realtime.step()
            if scene is not None:
                self._gl_scene = scene
                self._live_frame_ready = True
            self.queue_draw()
            return

        self.stop()
        generation = self._generation
        self.fit = 'fit'
        self.clip_zoom = 1.0
        self.offset_x = self.offset_y = 0.0
        self.composited = True
        self._loaded = True
        self._last_position = start
        self._last_duration = 0
        self.playing = autoplay
        self.loading_message = 'Loading preview…'
        self._live_frame_ready = False
        self._set_loading(True)
        self._start_frame_updates()
        def error(message):
            if generation == self._generation:
                self.stop()
                self._notify(self.on_error, message)
        def end():
            if generation == self._generation:
                self._finish_frames()
                self.playing = False
                self._set_loading(False)
                self._last_position = self.duration()
                self._notify(self.on_position, self.duration(), self.duration())
                self._notify(self.on_end)
        def buffering(active, message):
            if generation != self._generation:
                return
            self.loading_message = message
            if active:
                self._set_loading(True)
            elif self._live_frame_ready:
                self._set_loading(False)
            if self.loading:
                self._notify(self.on_loading, True)
        try:
            self._live = StreamPlayer(project, start, autoplay,
                lambda sample: self._receive_sample(sample, generation), error, end,
                volume=self._pipeline.get_property('volume'), preview_edge=self.preview_edge,
                buffering=buffering, warmup=not self.manage_proxies, auto_proxy=self.auto_proxy)
        except Exception as problem:
            self.stop()
            self.composited = False
            self._notify(self.on_error, 'Live preview is unavailable: ' + str(problem))

    def play(self):
        self._freeze_frame = False
        if self._destroyed or not self._loaded:
            return
        self._start_frame_updates()
        if self.duration() > 0 and self.position() >= self.duration() - 0.05:
            self.seek(0)
        if self._realtime is not None:
            self._realtime.play()
            self.playing = True
            return
        if self._live is not None:
            self._live.play()
            self.playing = True
            return
        if self._pipeline.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE:
            self.playing = True

    def pause(self):
        if self.playing:
            self._freeze_frame = True
            with self._frame_lock:
                self._latest_frame = None
        if self._realtime is not None:
            self._realtime.pause()
            self._last_position = self._realtime.last_position
            self.playing = False
            return
        if self._live is not None:
            self._live.pause()
            self.playing = False
            return
        if not self._destroyed:
            self._pipeline.set_state(Gst.State.PAUSED if self._loaded else Gst.State.NULL)
        self.playing = False

    def stop(self):
        if self._destroyed:
            return
        self.playing = False
        self._freeze_frame = False
        self._generation += 1
        if self._frame_tick_id:
            self.remove_tick_callback(self._frame_tick_id)
            self._frame_tick_id = 0
        if self._realtime is not None:
            if self._gl_scene is not None and self._gl_active and self._gl_renderer.ready:
                self._snapshot_realtime_frame()
            self._realtime.stop()
            self._realtime = None
            self._realtime_live = False
            self._gl_scene = None
            self._painted_rt_token = None
        if self._stream_live is not None:
            self._stream_live.stop()
            self._stream_live = None
        self._pipeline.set_state(Gst.State.NULL)
        self._loaded = False
        with self._frame_lock:
            self._latest_frame = None
        self._frame_surface = self._frame_surface_source = None
        self._painted_live_frame = None
        self._last_position = 0.0
        self._last_duration = 0.0
        self._pending_seek = None
        self._set_loading(False)

    def seek(self, seconds):
        if self._destroyed or not self._loaded:
            return
        seconds = max(0.0, float(seconds))
        duration = self.duration()
        if duration > 0:
            seconds = min(seconds, max(0.0, duration - 0.001))
        if self._realtime is not None:
            self._freeze_frame = False
            self._realtime.seek(seconds, fast=False)
            self._last_position = self._realtime.last_position
            scene, _, _ = self._realtime.step()
            if scene is not None:
                self._gl_scene = scene
            self.queue_draw()
            return
        if self._live is not None:
            self.load_project(self._live.project, seconds, self.playing)
            return
        self._freeze_frame = False
        result = self._pipeline.seek_simple(
            Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
            int(seconds * Gst.SECOND),
        )
        if result:
            self._pending_seek = None
            self._last_position = seconds
        else:
            self._pending_seek = seconds

    def position(self):
        return self._last_position

    def duration(self):
        if self._realtime is not None:
            return self._realtime.total
        if self._live is not None:
            return self._live.total
        if not self._destroyed and self._loaded:
            ok, value = self._pipeline.query_duration(Gst.Format.TIME)
            if ok and value > 0:
                self._last_duration = value / Gst.SECOND
        return self._last_duration

    def _new_sample(self, sink):
        return self._receive_sample(sink.emit("pull-sample"))

    def _new_preroll(self, sink):
        return self._receive_sample(sink.emit("pull-preroll"))

    def _receive_sample(self, sample, generation=None):
        generation = self._generation if generation is None else generation
        if sample is None or self._destroyed or self._freeze_frame or generation != self._generation:
            return Gst.FlowReturn.OK
        try:
            structure = sample.get_caps().get_structure(0)
            width, height = structure.get_value("width"), structure.get_value("height")
            buffer = sample.get_buffer()
            size = buffer.get_size()
            stride = (width * 3 + 3) & ~3
            if size < stride * height:
                stride = width * 3
            if width <= 0 or height <= 0 or size < stride * (height - 1) + width * 3:
                return Gst.FlowReturn.OK
            timestamp = buffer.pts
            segment = sample.get_segment()
            if segment is not None and timestamp != Gst.CLOCK_TIME_NONE:
                timestamp = segment.to_stream_time(Gst.Format.TIME, timestamp)
            pts = timestamp / Gst.SECOND if timestamp != Gst.CLOCK_TIME_NONE else None
            payload = (generation, buffer.extract_dup(0, size), width, height, stride, pts)
            with self._frame_lock:
                self._latest_frame = payload
        except Exception:
            _LOG.exception("Could not decode a preview frame")
        return Gst.FlowReturn.OK

    def _start_frame_updates(self):
        if not self._frame_tick_id and not self._destroyed:
            self._frame_tick_id = self.add_tick_callback(self._frame_tick)

    def _frame_tick(self, widget, clock):
        if self._destroyed:
            self._frame_tick_id = 0
            return GLib.SOURCE_REMOVE
        if self._realtime is not None:
            if self._realtime.playing:
                scene, pos, ended = self._realtime.step()
                if scene is not None:
                    self._gl_scene = scene
                    self._live_frame_ready = True
                    self._realtime.metrics.mark_gtk_handoff()
                self._last_position = pos
                self._notify(self.on_position, pos, self._realtime.total)
                if self._gl_active:
                    self._gl_area.queue_render()
                if ended:
                    self.playing = False
                    self._notify(self.on_position, self._realtime.total, self._realtime.total)
                    self._notify(self.on_end)
            return GLib.SOURCE_CONTINUE
        self._deliver_frame()
        return GLib.SOURCE_CONTINUE

    def _deliver_frame(self):
        with self._frame_lock:
            payload, self._latest_frame = self._latest_frame, None
        if self._destroyed or self._freeze_frame or payload is None or payload[0] != self._generation:
            return GLib.SOURCE_REMOVE
        _, pixels, width, height, stride, pts = payload
        self.frame = GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(pixels), GdkPixbuf.Colorspace.RGB, False, 8,
            width, height, stride,
        )
        if pts is not None:
            duration = self.duration()
            self._last_position = min(duration, (self._live.start if self._live else 0) + pts)
            if self._live:
                self._live.last_position = self._last_position
            self._notify(self.on_position, self._last_position, duration)
        self._live_frame_ready = True
        if self._live is not None and hasattr(self._live, 'metrics'):
            self._live.metrics.mark_gtk_handoff()
        self._set_loading(bool(self._live and getattr(self._live, 'buffering', False)))
        self.queue_draw()
        return GLib.SOURCE_REMOVE

    def _message(self, bus, message):
        if self._destroyed:
            return
        if message.type == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            _LOG.warning("Preview playback failed: %s (%s)", error.message, debug)
            self.pause()
            self._set_loading(False)
            self._notify(self.on_error, "Preview playback failed: " + error.message)
        elif message.type == Gst.MessageType.EOS:
            self._finish_frames()
            self.playing = False
            self._set_loading(False)
            self._last_position = self.duration()
            self._notify(self.on_position, self._last_position, self._last_duration)
            self._notify(self.on_end)
        elif message.type == Gst.MessageType.ASYNC_DONE and self._pending_seek is not None:
            requested, self._pending_seek = self._pending_seek, None
            self.seek(requested)

    def _finish_frames(self):
        self._deliver_frame()
        self._freeze_frame = True
        with self._frame_lock:
            self._latest_frame = None
        if self._frame_tick_id:
            self.remove_tick_callback(self._frame_tick_id)
            self._frame_tick_id = 0

    def _tick(self):
        if self._destroyed:
            return GLib.SOURCE_REMOVE
        if self._loaded and not self._live and not self._realtime:
            self.duration()
        return GLib.SOURCE_CONTINUE

    @staticmethod
    def _notify(callback, *args):
        if callback is not None:
            try:
                callback(*args)
            except Exception:
                _LOG.exception("Preview callback failed")

    def _set_loading(self, loading):
        if self.loading != bool(loading):
            self.loading = bool(loading)
            self._notify(self.on_loading, self.loading)

    @staticmethod
    def _text(cr, text, x, y, width, size, color, bold=False):
        layout = PangoCairo.create_layout(cr)
        description = Pango.FontDescription(Gtk.Settings.get_default().get_property('gtk-font-name'))
        description.set_absolute_size(size * Pango.SCALE)
        if bold:
            description.set_weight(Pango.Weight.SEMIBOLD)
        layout.set_font_description(description)
        layout.set_text(text, -1)
        layout.set_alignment(Pango.Alignment.CENTER)
        layout.set_width(max(1, int(width * Pango.SCALE)))
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        cr.set_source_rgb(*color)
        cr.move_to(x, y)
        PangoCairo.show_layout(cr, layout)

    def _draw(self, widget, cr):
        width, height = self.get_allocated_width(), self.get_allocated_height()
        cx, cy, cw, ch = self._view_rect()
        vx, vy, vw, vh = self.viewport_rect
        direct_cairo = (widget is self) or (not self._gl_active)
        has_picture = (self._realtime is not None and self._gl_scene is not None) or (self._frame is not None)

        if direct_cairo:
            color = Gdk.RGBA()
            color.parse(ui_theme.palette(self)['background'])
            cr.set_source_rgb(color.red, color.green, color.blue)
            cr.paint()
            for spread in range(9, 0, -1):
                cr.set_source_rgba(0.12, 0.10, 0.23, 0.008)
                cr.rectangle(vx - spread, vy - spread / 2 + 3, vw + spread * 2, vh + spread)
                cr.fill()

        cr.save()
        cr.rectangle(vx, vy, vw, vh)
        cr.clip()

        if direct_cairo:
            frame = self._frame
            cr.set_source_rgb(0.015, 0.015, 0.02) if frame else cr.set_source_rgb(1, 1, 1)
            cr.paint()
            if frame is not None:
                cr.save()
                if self._frame_surface_source is not frame:
                    self._frame_surface = Gdk.cairo_surface_create_from_pixbuf(frame, 1, None)
                    self._frame_surface_source = frame
                fw, fh = frame.get_width(), frame.get_height()
                factor = (min if self.fit == "fit" else max)(cw / fw, ch / fh) * self.clip_zoom
                align_x = self.position_x if fw * factor > cw else 0.5
                align_y = self.position_y if fh * factor > ch else 0.5
                dx = cx + (cw - fw * factor) * align_x + self.offset_x * cw
                dy = cy + (ch - fh * factor) * align_y + self.offset_y * ch
                cr.translate(dx, dy)
                cr.scale(factor, factor)
                cr.set_source_surface(self._frame_surface, 0, 0)
                cr.get_source().set_filter(cairo.FILTER_BILINEAR)
                cr.paint()
                if (self._stream_live is not None and self._live_frame_ready
                        and self._painted_live_frame is not frame
                        and hasattr(self._stream_live, 'metrics')):
                    self._painted_live_frame = frame
                    self._stream_live.metrics.mark_gtk_paint()
                cr.restore()
            elif not self.hide_placeholder:
                self._frame_surface = self._frame_surface_source = None
                self._draw_placeholder(cr, cx, cy, cw, ch)
        elif not has_picture and not self.hide_placeholder:
            cr.set_source_rgb(1, 1, 1)
            cr.paint()
            self._draw_placeholder(cr, cx, cy, cw, ch)

        if self.on_overlay_draw:
            self.on_overlay_draw(cr, self.canvas_rect)
        cr.restore()

        if has_picture:
            border = Gdk.RGBA()
            border.parse(ui_theme.palette(self)['text'])
            cr.set_source_rgba(border.red, border.green, border.blue, 0.16)
            cr.set_line_width(1.0)
            cr.rectangle(vx - 0.5, vy - 0.5, vw + 1.0, vh + 1.0)
            cr.stroke()
        return False

    def _draw_placeholder(self, cr, cx, cy, cw, ch):
        icon_size = min(54, cw * 0.18, ch * 0.25)
        center_x, center_y = cx + cw / 2, cy + ch / 2 - 35
        cr.set_source_rgb(0.943, 0.914, 1.0)
        cr.arc(center_x, center_y, icon_size / 1.5, 0, math.tau)
        cr.fill()
        cr.set_source_rgb(0.49, 0.27, 0.85)
        cr.move_to(center_x - icon_size * 0.15, center_y - icon_size * 0.22)
        cr.line_to(center_x + icon_size * 0.23, center_y)
        cr.line_to(center_x - icon_size * 0.15, center_y + icon_size * 0.22)
        cr.close_path()
        cr.fill()
        text_size = min(20, max(12, cw / 19))
        self._text(cr, "Your story starts here", cx + 16, center_y + icon_size * 0.9,
                   cw - 32, text_size, (0.21, 0.18, 0.30), True)
        self._text(cr, "Import clips to bring your canvas to life", cx + 20,
                   center_y + icon_size * 0.9 + text_size + 13,
                   cw - 40, min(13, max(10, cw / 29)), (0.49, 0.46, 0.56))

    def _cleanup(self, *args):
        if self._destroyed:
            return
        self.stop()
        self._destroyed = True
        self.playing = False
        self._pipeline.set_state(Gst.State.NULL)
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        with self._frame_lock:
            self._latest_frame = None
        self._frame_surface = self._frame_surface_source = None
        self._painted_live_frame = None
        self._gl_pixbuf_cache = (None, None)
        self._sink.disconnect(self._sample_handler)
        self._sink.disconnect(self._preroll_handler)
        self._bus.disconnect(self._bus_handler)
        self._bus.remove_signal_watch()
