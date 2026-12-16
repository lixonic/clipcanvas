"""Tests for Track A: zero-proxy, zero-buffering 4K GPU realtime playback & scrubbing."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import cairo
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gtk

from clipcanvas import (
    color_grading,
    engine,
    gl_renderer,
    model,
    realtime_player,
    scrub_cache,
    visuals,
)
from clipcanvas.player import VideoCanvas


def _make_4k_video(path: Path, *, duration: float = 2.5, color: str = 'red',
                   with_audio: bool = True, width: int = 3840, height: int = 2160) -> Path:
    cmd = [
        'ffmpeg', '-nostdin', '-y', '-loglevel', 'error',
        '-f', 'lavfi', '-i', f'color=c={color}:s={width}x{height}:r=30:d={duration}',
    ]
    if with_audio:
        cmd += ['-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={duration}']
    cmd += [
        '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '24', '-pix_fmt', 'yuv420p',
    ]
    if with_audio:
        cmd += ['-c:a', 'aac', '-b:a', '128k']
    cmd.append(str(path))
    subprocess.run(cmd, check=True)
    return path


def _pump(condition, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        if condition():
            return True
        time.sleep(0.01)
    return bool(condition())


class ScrubCacheTests(unittest.TestCase):
    def test_playback_gate_blocks_until_released(self):
        gate = scrub_cache._PlaybackGate()
        gate.acquire()
        self.assertTrue(gate.is_playing)
        released = []
        import threading
        def waiter():
            ok = gate.wait_until_idle(poll=0.01)
            released.append(ok)
        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.04)
        self.assertEqual(released, [])
        gate.release()
        t.join(timeout=2.0)
        self.assertEqual(released, [True])

    def test_build_and_fast_mmap_lookup_on_4k_clip(self):
        with tempfile.TemporaryDirectory(prefix='cc-scrub-test-') as tmp:
            vid = _make_4k_video(Path(tmp) / 'clip4k.mp4', duration=1.5, color='#2080d0', with_audio=False)
            pack_path = scrub_cache.build_pack(vid, fps=10.0, max_side=640, gate=None)
            self.assertIsNotNone(pack_path)
            self.assertTrue(pack_path.is_file())
            cache = scrub_cache.ScrubCache(fps=10.0, max_side=640)
            try:
                self.assertTrue(cache.has(vid))
                t0 = time.monotonic()
                got = cache.get_frame(vid, 0.7)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                self.assertIsNotNone(got)
                raw, w, h = got
                self.assertEqual((w, h), (640, 360))
                self.assertEqual(len(raw), w * h * 3)
                # Blue channel should clearly dominate (#2080d0).
                mid = (h // 2 * w + w // 2) * 3
                r, g, b = raw[mid], raw[mid + 1], raw[mid + 2]
                self.assertGreater(b, 170)
                self.assertGreater(b, r + 100)
                # Cached lookup should be near-instant.
                t1 = time.monotonic()
                got2 = cache.get_frame(vid, 0.7)
                self.assertIs(got2, got)
                self.assertLess((time.monotonic() - t1) * 1000.0, 2.0)
                self.assertLess(elapsed_ms, 100.0)
            finally:
                cache.close()
                pack_path.unlink(missing_ok=True)


@unittest.skipUnless(Gtk.init_check()[0], 'A desktop display is required')
class GLRendererAndRealtime4KTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='cc-rt4k-test-')
        cls.root = Path(cls._tmp.name)
        cls.vid_a = _make_4k_video(cls.root / 'a4k.mp4', duration=2.2, color='#dc2828', with_audio=True)
        cls.vid_b = _make_4k_video(cls.root / 'b4k.mp4', duration=2.2, color='#28b43c', with_audio=True)
        cls.ov_vid = _make_4k_video(cls.root / 'ov.mp4', duration=2.0, color='#2850e6',
                                    with_audio=True, width=1280, height=720)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_gl_shader_yuv_grading_transitions_and_cairo_overlay(self):
        win = Gtk.Window()
        area = Gtk.GLArea()
        area.set_size_request(320, 180)
        win.add(area)
        renderer = gl_renderer.GLRenderer()
        realized = {'ok': False}

        def on_realize(w):
            w.make_current()
            if w.get_error() is None and renderer.initialize():
                realized['ok'] = True

        area.connect('realize', on_realize)
        win.show_all()
        try:
            _pump(lambda: realized['ok'], timeout=3.0)
            if not realized['ok']:
                self.skipTest('OpenGL context unavailable in this environment')
            area.make_current()

            # 1. Test I420 BT.709 limited-range green frame + color grading parity.
            w, h = 64, 36
            # Pure mid-gray in limited BT.709: Y=126 (~0.5), U=128, V=128
            y_plane = bytes([126] * (w * h))
            u_plane = bytes([128] * ((w // 2) * (h // 2)))
            v_plane = bytes([128] * ((w // 2) * (h // 2)))
            fd = gl_renderer.FrameData('I420', w, h, ((y_plane, w), (u_plane, w // 2), (v_plane, w // 2)))
            grade = {**color_grading.defaults(), 'exposure': 0.5, 'temperature': 0.4}
            layer = gl_renderer.LayerSpec(slot='t_base', frame=fd, grade=grade, saturation=1.0, opaque_bg=True)
            rgb = renderer.render_to_rgb(gl_renderer.SceneSpec(base_a=layer), 64, 36)
            self.assertIsNotNone(rgb)
            mid = (18 * 64 + 32) * 3
            r, g, b = rgb[mid], rgb[mid + 1], rgb[mid + 2]
            # Warm positive exposure should push R > G > B and brighten mid-gray.
            self.assertGreater(r, 170)
            self.assertGreater(r, g)
            self.assertGreater(g, b)

            # 2. Test all GPU transition kinds (slide, stack, circle_wipe, colour_wipe, line_wipe, flow, fade).
            red = gl_renderer.LayerSpec(slot='ta', frame=gl_renderer.FrameData('SOLID', 2, 2, color=(0.9, 0.1, 0.1, 1.0)))
            blue = gl_renderer.LayerSpec(slot='tb', frame=gl_renderer.FrameData('SOLID', 2, 2, color=(0.1, 0.1, 0.9, 1.0)))
            for kind in ('fade', 'slide', 'stack', 'circle_wipe', 'colour_wipe', 'line_wipe', 'flow', 'wipeleft'):
                trans = gl_renderer.TransitionSpec(kind=kind, progress=0.5, direction='left', colour=(0.0, 1.0, 0.0))
                out = renderer.render_to_rgb(gl_renderer.SceneSpec(base_a=red, base_b=blue, transition=trans), 64, 36)
                self.assertEqual(len(out), 64 * 36 * 3, f'Transition {kind} failed')
                if kind == 'fade':
                    self.assertAlmostEqual(out[mid], out[mid + 2], delta=10)
                elif kind in ('slide', 'stack', 'wipeleft'):
                    # Left side (x=8) still shows red A, right side (x=56) shows blue B.
                    left = (18 * 64 + 8) * 3
                    right = (18 * 64 + 56) * 3
                    self.assertGreater(out[left], 180, f'{kind} left pixel should be red')
                    self.assertGreater(out[right + 2], 180, f'{kind} right pixel should be blue')

            # 3. Test Cairo BGRA premultiplied overlay compositing.
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 64, 36)
            cr = cairo.Context(surf)
            cr.set_source_rgba(0.0, 1.0, 0.0, 1.0)
            cr.rectangle(24, 10, 16, 16)
            cr.fill()
            surf.flush()
            ov_fd = gl_renderer.FrameData('BGRA', 64, 36, ((bytes(surf.get_data()), surf.get_stride()),))
            ov_layer = gl_renderer.LayerSpec(slot='t_cairo', frame=ov_fd, premultiplied=True, fit='fill')
            out = renderer.render_to_rgb(gl_renderer.SceneSpec(base_a=red, cairo_overlay=ov_layer), 64, 36)
            # Center should be green overlay; corner should remain red base.
            self.assertGreater(out[mid + 1], 220)
            self.assertLess(out[mid], 30)
            self.assertGreater(out[0], 200)
        finally:
            if realized['ok']:
                area.make_current()
                renderer.destroy()
            win.destroy()

    def test_video_canvas_plays_and_scrubs_4k_realtime_without_proxies_or_buffering(self):
        old_sink = os.environ.get('CLIPCANVAS_AUDIO_SINK')
        os.environ['CLIPCANVAS_AUDIO_SINK'] = 'fakesink'
        win = Gtk.Window()
        canvas = VideoCanvas()
        canvas.set_size_request(640, 360)
        win.add(canvas)
        positions = []
        canvas.on_position = lambda at, total: positions.append(at)
        win.show_all()
        try:
            _pump(lambda: canvas.gl_ready, timeout=3.0)
            if not canvas.gl_ready:
                self.skipTest('OpenGL GLArea unavailable in this environment')

            meta_a = engine.probe(str(self.vid_a))
            meta_b = engine.probe(str(self.vid_b))
            meta_ov = engine.probe(str(self.ov_vid))

            proj = model.new_project(3840, 2160)
            c1 = model.new_clip(str(self.vid_a), meta_a)
            c1['transition'] = 'fade'
            c1['transition_duration'] = 0.5
            c2 = model.new_clip(str(self.vid_b), meta_b)
            proj['clips'] = [c1, c2]
            ov = model.new_visual(str(self.ov_vid), kind='video', start=0.3, end=1.3, metadata=meta_ov)
            ov.update(x=0.5, y=0.5, width=0.4, height=0.4)
            proj['layers'] = [ov]
            proj['captions'] = [model.new_caption('4K Realtime GPU', 0.0, 2.0)]

            self.assertTrue(realtime_player.supports(proj))

            # Start playback directly from 4K originals — zero proxies, zero buffering!
            t0 = time.monotonic()
            canvas.load_project(proj, 0.0, autoplay=True)
            self.assertTrue(canvas.realtime)
            self.assertFalse(canvas.loading)
            self.assertFalse(canvas._realtime.used_proxy)
            self.assertFalse(canvas._realtime.buffering)

            ok = _pump(lambda: canvas._gl_scene is not None and canvas._gl_scene.base_a is not None and canvas.position() > 0.25, timeout=6.0)
            self.assertTrue(ok, '4K realtime playback did not advance smoothly')
            self.assertEqual(canvas._realtime.metrics.route, 'realtime-gpu')
            self.assertLess((time.monotonic() - t0), 4.0)

            # Pause -> verify clock stays stable -> resume -> verify no double-count jump!
            canvas.pause()
            paused_at = canvas.position()
            time.sleep(0.15)
            _pump(lambda: False, timeout=0.05)
            self.assertAlmostEqual(canvas.position(), paused_at, delta=0.05)

            canvas.play()
            _pump(lambda: canvas.position() > paused_at + 0.15, timeout=3.0)
            resumed_at = canvas.position()
            self.assertGreater(resumed_at, paused_at + 0.1)
            self.assertLess(resumed_at, paused_at + 1.2, 'Pause/resume double-counted audio clock')

            # Instant live grade edit while paused (zero teardown).
            canvas.pause()
            rt_obj = canvas._realtime
            proj['clips'][0]['saturation'] = 0.0
            self.assertTrue(canvas.update_live_project(proj))
            self.assertIs(canvas._realtime, rt_obj)

            # GPU scrub into clip B (green) and verify snapshot pixels actually switch to green!
            self.assertTrue(canvas.scrub_project(proj, 3.0, fast=False))
            _pump(lambda: (
                canvas._gl_scene is not None
                and canvas._gl_scene.base_a is not None
                and canvas._gl_scene.base_a.frame is not None
                and canvas.frame is not None
            ), timeout=3.0)
            pb = canvas.frame
            self.assertIsNotNone(pb)
            pix = bytes(pb.get_pixels())
            mid = (pb.get_height() // 2 * pb.get_rowstride()) + (pb.get_width() // 2) * 3
            r, g, b = pix[mid], pix[mid + 1], pix[mid + 2]
            self.assertGreater(g, r + 40, f'Expected green 4K clip B at t=3.0s, got RGB={(r, g, b)}')

            # Verify unsupported specialty filter (crayon) cleanly reports supports() == False.
            proj['clips'][0]['color_grade'] = {**color_grading.defaults(), 'crayon': 1.0}
            self.assertFalse(realtime_player.supports(proj))
        finally:
            canvas.stop()
            win.destroy()
            if old_sink is None:
                os.environ.pop('CLIPCANVAS_AUDIO_SINK', None)
            else:
                os.environ['CLIPCANVAS_AUDIO_SINK'] = old_sink


if __name__ == '__main__':
    unittest.main()
