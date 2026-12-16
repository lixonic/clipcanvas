"""Tests for the Pro-NLE Auto-Proxy Workflow (classification, ProxyManager, leases, fidelity, export safety)."""
import copy
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from clipcanvas import engine, lazy_preview, live_player, model, preview_cache
from clipcanvas.scrubber import ScrubSession


def _mean_diff(left, right):
    return sum(abs(a - b) for a, b in zip(left, right)) / len(left)


def _proc_state(pid):
    try:
        text = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
        return text.rsplit(')', 1)[1].strip().split()[0]
    except OSError:
        return None


class AutoProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(prefix='clipcanvas-auto-proxy-tests-')
        cls.root = Path(cls.folder.name)
        cls.ffmpeg, cls.env = engine._tool('ffmpeg')
        cls.light = cls.root / 'light-960x540-24.mp4'
        subprocess.run([
            cls.ffmpeg, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=s=960x540:r=24:d=2',
            '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=2',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-threads', '2', str(cls.light),
        ], env=cls.env, check=True)
        cls.heavy_4k60 = cls.root / 'heavy-4k60.mp4'
        subprocess.run([
            cls.ffmpeg, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=s=2560x1440:r=60:d=1.5',
            '-f', 'lavfi', '-i', 'sine=f=520:r=48000:d=1.5',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-threads', '2', str(cls.heavy_4k60),
        ], env=cls.env, check=True)
        cls.heavy_4k25 = cls.root / 'heavy-4k25.mp4'
        subprocess.run([
            cls.ffmpeg, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=s=2560x1440:r=25:d=1.5',
            '-f', 'lavfi', '-i', 'sine=f=660:r=48000:d=1.5',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-threads', '2', str(cls.heavy_4k25),
        ], env=cls.env, check=True)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def _meta(self, **overrides):
        base = {
            'has_video': True, 'width': 1920, 'height': 1080, 'sample_aspect_ratio': 1.0,
            'fps': 24.0, 'r_frame_rate': 24.0, 'duration': 10.0, 'video_codec': 'h264',
            'bit_rate': 8_000_000, 'pix_fmt': 'yuv420p', 'color_range': 'tv',
            'color_space': 'bt709', 'color_transfer': 'bt709', 'color_primaries': 'bt709',
            'video_start_time': 0.0,
        }
        base.update(overrides)
        return base

    def test_classification_eligibility_and_target_edge_rules(self):
        # Light standard sources skip automatic proxy generation.
        for case in (
            self._meta(width=1280, height=720, fps=24.0, r_frame_rate=24.0),
            self._meta(width=1920, height=1080, fps=24.0, r_frame_rate=24.0),
            self._meta(width=1920, height=1080, fps=30.0, r_frame_rate=30.0, bit_rate=0),
        ):
            self.assertEqual(preview_cache.needs_proxy(case), (False, 'light-media'))
            self.assertEqual(preview_cache.target_edge(case, cpu_count=4), 0)

        # 4K25 -> high-resolution, 1280p proxy.
        m_4k25 = self._meta(width=3840, height=2160, fps=25.0, r_frame_rate=25.0, bit_rate=0)
        self.assertEqual(preview_cache.needs_proxy(m_4k25), (True, 'high-resolution'))
        self.assertEqual(preview_cache.target_edge(m_4k25, cpu_count=4), 1280)
        self.assertEqual(preview_cache.target_edge(m_4k25, cpu_count=8), 1280)

        # 4K60 and vertical 4K60 -> 640p on <=4 threads, 1280p on >4 threads.
        for dims in ((3840, 2160), (2160, 3840)):
            m_4k60 = self._meta(width=dims[0], height=dims[1], fps=59.94, r_frame_rate=59.94, bit_rate=95_000_000)
            self.assertEqual(preview_cache.needs_proxy(m_4k60), (True, 'high-resolution'))
            self.assertEqual(preview_cache.target_edge(m_4k60, cpu_count=4), 640)
            self.assertEqual(preview_cache.target_edge(m_4k60, cpu_count=8), 1280)

        # 1080p60 -> high-frame-rate.
        m_1080p60 = self._meta(width=1920, height=1080, fps=60.0, r_frame_rate=60.0)
        self.assertEqual(preview_cache.needs_proxy(m_1080p60), (True, 'high-frame-rate'))
        self.assertEqual(preview_cache.target_edge(m_1080p60, cpu_count=4), 640)
        self.assertEqual(preview_cache.target_edge(m_1080p60, cpu_count=8), 1280)

        # High bitrate 1080p24 -> high-bitrate.
        m_bitrate = self._meta(bit_rate=50_000_000)
        self.assertEqual(preview_cache.needs_proxy(m_bitrate), (True, 'high-bitrate'))
        self.assertEqual(preview_cache.target_edge(m_bitrate, cpu_count=4), 1280)

        # High-cost codecs at >=1080p -> high-cost-codec.
        for codec in ('hevc', 'h265', 'av1', 'vp9'):
            m_codec = self._meta(video_codec=codec)
            self.assertEqual(preview_cache.needs_proxy(m_codec), (True, 'high-cost-codec'))

        # 8-bit nv12 4K25 IS eligible (must not be confused with 12-bit!).
        self.assertEqual(preview_cache.is_proxy_eligible(self._meta(width=3840, height=2160, pix_fmt='nv12')), (True, 'eligible'))

        # Ineligible HDR / 10-bit / VFR / nonzero start_time fall back to original.
        self.assertEqual(preview_cache.needs_proxy(self._meta(width=3840, height=2160, pix_fmt='yuv420p10le')), (False, 'high-bit-depth'))
        self.assertEqual(preview_cache.needs_proxy(self._meta(width=3840, height=2160, color_transfer='smpte2084')), (False, 'hdr-transfer'))
        self.assertEqual(preview_cache.needs_proxy(self._meta(width=3840, height=2160, color_primaries='bt2020')), (False, 'wide-gamut'))
        self.assertEqual(preview_cache.needs_proxy(self._meta(width=3840, height=2160, fps=29.5, r_frame_rate=90000.0)), (False, 'variable-frame-rate'))
        self.assertEqual(preview_cache.needs_proxy(self._meta(width=3840, height=2160, video_start_time=0.5)), (False, 'nonzero-start-time'))

    def test_resolve_playback_profile_decouples_light_opening_and_watermarked_clips(self):
        project = model.new_project(1920, 1080)
        project['fps'] = 60
        c_light = model.new_clip(self.light)
        c_light['transition'] = 'fade'
        c_light['transition_duration'] = 0.5
        c_heavy = model.new_clip(self.heavy_4k60)
        c_patched = model.new_clip(self.heavy_4k60)
        c_patched['watermark_region'] = {'x': 0.1, 'y': 0.1, 'width': 0.2, 'height': 0.2, 'mode': 'blur'}
        project['clips'] = [c_light, c_heavy, c_patched]

        # Starting on light clip 0 keeps output at full canvas (0) even with distant heavy clips.
        out_edge, policy = preview_cache.resolve_playback_profile(project, 0.2, 'auto', cpu_count=4)
        self.assertEqual(out_edge, 0)
        self.assertEqual(policy.edge_for_clip(c_light), 0)
        self.assertEqual(policy.edge_for_clip(c_heavy), 640)
        self.assertEqual(policy.edge_for_clip(c_patched), 0)

        # Seeking into the transition overlap between light and heavy selects stable 640 output
        # while still choosing original for light clip and proxy for heavy clip independently.
        rows = model.timeline(project)
        overlap_mid = rows[1]['start'] + 0.2
        out_ov, policy_ov = preview_cache.resolve_playback_profile(project, overlap_mid, 'auto', cpu_count=4)
        self.assertEqual(out_ov, 640)
        self.assertEqual(policy_ov.edge_for_clip(c_light), 0)
        self.assertEqual(policy_ov.edge_for_clip(c_heavy), 640)

        # Seeking directly onto watermark-patched heavy clip stays on original (0).
        patched_mid = rows[2]['start'] + 0.3
        out_pat, policy_pat = preview_cache.resolve_playback_profile(project, patched_mid, 'auto', cpu_count=4)
        self.assertEqual(out_pat, 0)
        self.assertEqual(policy_pat.edge_for_clip(c_patched), 0)

    def test_ineligible_hdr_and_offset_fixtures_fallback_cleanly_while_fractional_and_sar_match(self):
        root = self.root / 'eligibility-fixtures'
        root.mkdir(exist_ok=True)
        # 1. Nonzero start_time source must be rejected as ineligible.
        offset_src = root / 'offset.mp4'
        subprocess.run([
            self.ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=2560x1440:r=24:d=1',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-output_ts_offset', '0.5', str(offset_src),
        ], env=self.env, check=True)
        meta_off = engine.probe(offset_src)
        self.assertEqual(preview_cache.is_proxy_eligible(meta_off), (False, 'nonzero-start-time'))
        with mock.patch.object(preview_cache, 'directory', return_value=root / 'cache'):
            self.assertIsNone(preview_cache.prepare(offset_src, 1280, root))

        # 2. HDR PQ-tagged 4K source must be rejected as ineligible.
        hdr_src = root / 'hdr-pq.mp4'
        subprocess.run([
            self.ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=2560x1440:r=24:d=1',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-color_trc', 'smpte2084',
            '-color_primaries', 'bt2020', '-colorspace', 'bt2020nc', str(hdr_src),
        ], env=self.env, check=True)
        self.assertFalse(preview_cache.is_proxy_eligible(engine.probe(hdr_src))[0])
        with mock.patch.object(preview_cache, 'directory', return_value=root / 'cache'):
            self.assertIsNone(preview_cache.prepare(hdr_src, 1280, root))

        # 3. Fractional 29.97 fps + full-range + non-square SAR proxy preserves timing and color.
        frac_src = root / 'frac-sar.mp4'
        subprocess.run([
            self.ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=960x720:r=30000/1001:d=2',
            '-vf', 'setsar=4/3,scale=out_color_matrix=bt709:out_range=pc',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '16', '-pix_fmt', 'yuvj420p',
            '-color_range', 'pc', '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709',
            str(frac_src),
        ], env=self.env, check=True)
        proj = model.new_project(1280, 720)
        proj['clips'] = [model.new_clip(frac_src)]
        model.adapt_frame_rate(proj)
        with mock.patch.object(preview_cache, 'directory', return_value=root / 'cache'):
            proxy = preview_cache.prepare(frac_src, 640, root)
            self.assertIsNotNone(proxy)
            p_meta = engine.probe(proxy)
            self.assertEqual(p_meta['color_range'], 'tv')
            self.assertEqual(p_meta['color_space'], 'bt709')
            for at in (0.05, 0.95, 1.85):
                with_proxy = engine.preview_frame(proj, at, preview_edge=640)
                self.assertTrue(with_proxy['used_proxy'])
                with mock.patch.object(preview_cache, 'lease_available', return_value=None):
                    ref = engine.preview_frame(proj, at, preview_edge=640)
                self.assertEqual(with_proxy['position'], ref['position'])
                self.assertLess(_mean_diff(with_proxy['pixels'], ref['pixels']), 6.0)

    def test_proxy_manager_priority_playback_suspend_pause_export_and_close(self):
        root = self.root / 'manager-lifecycle'
        root.mkdir(exist_ok=True)
        cache_dir = root / 'cache'
        events = []
        done_order = []

        def on_change(snap):
            events.append(snap)
            for resolved, info in snap['statuses'].items():
                if info['state'] == 'ready' and resolved not in done_order:
                    done_order.append(resolved)

        proj = model.new_project(1920, 1080)
        proj['fps'] = 60
        c0 = model.new_clip(self.heavy_4k25)
        c1 = model.new_clip(self.light)
        c2 = model.new_clip(self.heavy_4k60)
        proj['clips'] = [c0, c1, c2]
        proj['assets'] = [
            model.new_asset(c0, 'video'),
            model.new_asset(c1, 'video'),
            model.new_asset(c2, 'video'),
        ]
        rows = model.timeline(proj)
        playhead_on_c2 = rows[2]['start'] + 0.1

        with mock.patch.object(preview_cache, 'directory', return_value=cache_dir), \
             mock.patch.dict(os.environ, {'CLIPCANVAS_REALTIME': '0'}):
            mgr = preview_cache.ProxyManager(on_change=on_change, enabled=True, cpu_count=4)
            try:
                # 1. Playhead on clip 2 prioritizes heavy_4k60 before heavy_4k25; light stays original.
                mgr.schedule(proj, playhead=playhead_on_c2, preview_mode='auto')
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    snap = mgr.snapshot()
                    if snap['completed'] == 2 and snap['active'] is None and snap['queued'] == 0:
                        break
                    time.sleep(0.05)
                snap = mgr.snapshot()
                self.assertEqual(snap['completed'], 2)
                self.assertEqual(done_order[0], str(self.heavy_4k60.resolve()))
                self.assertEqual(done_order[1], str(self.heavy_4k25.resolve()))
                self.assertEqual(mgr.status_for(self.light)['state'], 'original')
                self.assertIsNotNone(preview_cache.available(self.heavy_4k60, 640))
                self.assertIsNotNone(preview_cache.available(self.heavy_4k25, 1280))

                # 2. Clear cache, start rebuild, test SIGSTOP/SIGCONT during playback,
                #    then user pause/resume, then suspend_for_export!
                mgr.clear_cache()
                self.assertIsNone(preview_cache.available(self.heavy_4k60, 640))

                # Wait for an active FFmpeg child process to appear.
                proc_pid = None
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    with mgr._lock:
                        proc = mgr._active_process
                        if proc is not None and proc.poll() is None:
                            proc_pid = proc.pid
                            break
                    time.sleep(0.02)
                if proc_pid is not None:
                    mgr.set_playback_active(True)
                    if hasattr(signal, 'SIGSTOP') and Path('/proc').is_dir():
                        stop_deadline = time.monotonic() + 2
                        saw_stopped = False
                        while time.monotonic() < stop_deadline:
                            if _proc_state(proc_pid) == 'T':
                                saw_stopped = True
                                break
                            time.sleep(0.02)
                        self.assertTrue(saw_stopped, 'Playback must SIGSTOP the active proxy encoder')
                    mgr.set_playback_active(False)

                # Pause cancels active build cleanly; Resume restarts.
                mgr.pause()
                self.assertTrue(mgr.snapshot()['paused'])
                wait_cancel = time.monotonic() + 5
                while time.monotonic() < wait_cancel and mgr.snapshot()['active'] is not None:
                    time.sleep(0.02)
                self.assertIsNone(mgr.snapshot()['active'])
                self.assertFalse(list(cache_dir.glob('.building-*')))

                mgr.resume()
                self.assertFalse(mgr.snapshot()['paused'])
                # Immediately suspend for export and verify worker/child is idle before returning.
                self.assertTrue(mgr.suspend_for_export(timeout=5.0))
                self.assertIsNone(mgr.snapshot()['active'])
                self.assertFalse(list(cache_dir.glob('.building-*')))
                mgr.resume_after_export()

                # Reset bumps generation and detaches cleanly.
                gen_before = mgr.snapshot()['generation']
                mgr.reset()
                self.assertGreater(mgr.snapshot()['generation'], gen_before)
            finally:
                mgr.close(timeout=5.0)
            self.assertFalse(mgr._thread.is_alive())
            self.assertFalse(list(cache_dir.glob('.building-*')))

    def test_cache_hardening_source_mutation_enospc_oversize_and_clear_during_lease(self):
        root = self.root / 'hardening'
        root.mkdir(exist_ok=True)
        cache_dir = root / 'cache'
        mutated = root / 'mutated.mp4'
        shutil.copyfile(self.heavy_4k25, mutated)

        with mock.patch.object(preview_cache, 'directory', return_value=cache_dir), \
             mock.patch.dict(os.environ, {'CLIPCANVAS_REALTIME': '0'}):
            preview_cache.clear_cache()

            # 1. Source modified mid-encode must NOT publish a stale proxy.
            real_execute = engine._execute
            def mutate_mid_encode(*args, **kwargs):
                res = real_execute(*args, **kwargs)
                st = mutated.stat()
                os.utime(mutated, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
                return res
            with mock.patch.object(engine, '_execute', side_effect=mutate_mid_encode):
                result = preview_cache.prepare(mutated, 1280, root, background=True)
            self.assertIsNone(result)
            self.assertFalse(list(cache_dir.glob('*.mp4')))

            # 2. Insufficient disk space raises ENOSPC and records session failure.
            fake_usage = shutil._ntuple_diskusage(1024 * 1024, 1024 * 1024, 1024)
            with mock.patch.object(shutil, 'disk_usage', return_value=fake_usage):
                with self.assertRaises(OSError):
                    preview_cache.prepare(mutated, 1280, root, background=True)
            self.assertEqual(preview_cache.failed_reason(mutated, 1280), 'insufficient-disk-space')
            # Second background attempt skips immediately without calling disk_usage/FFmpeg.
            with mock.patch.object(engine, '_execute', side_effect=AssertionError('Failed entry must not retry')):
                self.assertIsNone(preview_cache.prepare(mutated, 1280, root, background=True))
            preview_cache.clear_cache()

            # 3. Oversized background proxy is skipped cleanly.
            with mock.patch.object(preview_cache, 'MAX_BYTES', 100):
                self.assertIsNone(preview_cache.prepare(mutated, 1280, root, background=True))
                self.assertEqual(preview_cache.failed_reason(mutated, 1280), 'oversized')
            preview_cache.clear_cache()

            # 4. clear_cache() preserves active .building-* staging dirs while removing published files.
            staging = cache_dir / '.building-active-test'
            staging.mkdir(parents=True, exist_ok=True)
            (staging / 'video.mp4').write_bytes(b'in-progress')
            preview_cache.prepare(mutated, 1280, root)
            stats_before = preview_cache.cache_stats()
            self.assertEqual(stats_before['files'], 1)
            self.assertGreater(stats_before['building_bytes'], 0)
            cleared = preview_cache.clear_cache()
            self.assertEqual(cleared['removed_files'], 1)
            self.assertTrue((staging / 'video.mp4').is_file())
            shutil.rmtree(staging, ignore_errors=True)

    def test_scrubber_lease_survives_clear_cache_and_hotswaps_new_proxy(self):
        root = self.root / 'scrubber-lease'
        root.mkdir(exist_ok=True)
        cache_dir = root / 'cache'
        proj = model.new_project(1920, 1080)
        proj['fps'] = 60
        proj['clips'] = [model.new_clip(self.heavy_4k60)]

        with mock.patch.object(preview_cache, 'directory', return_value=cache_dir), \
             mock.patch.dict(os.environ, {'CLIPCANVAS_REALTIME': '0'}):
            preview_cache.clear_cache()
            session = ScrubSession()
            try:
                # Cold scrub falls back to original.
                f1 = session.frame(proj, 0.2, preview_edge='auto')
                self.assertFalse(f1['used_proxy'])
                self.assertFalse(session.last_used_proxy)
                self.assertEqual(session.open_count, 1)

                # Build proxy -> next scrub hot-swaps to leased proxy!
                target_edge = preview_cache.target_edge(engine.probe(self.heavy_4k60))
                self.assertIsNotNone(preview_cache.prepare(self.heavy_4k60, target_edge, None))
                f2 = session.frame(proj, 0.5, preview_edge='auto')
                self.assertTrue(f2['used_proxy'])
                self.assertTrue(session.last_used_proxy)
                self.assertEqual(session.open_count, 2)
                lease_dir = Path(session._lease_dir)
                self.assertTrue(lease_dir.is_dir())

                # Clear cache while ScrubSession holds its lease -> scrub keeps working without reopening!
                preview_cache.clear_cache()
                self.assertIsNone(preview_cache.available(self.heavy_4k60, target_edge))
                f3 = session.frame(proj, 0.8, preview_edge='auto')
                self.assertTrue(f3['used_proxy'])
                self.assertEqual(session.open_count, 2)
            finally:
                session.close()
            self.assertFalse(lease_dir.exists(), 'Closing ScrubSession must clean up its lease directory')

    def test_lazy_preview_hotswap_and_export_parity_without_proxy_paths(self):
        root = self.root / 'export-safety'
        root.mkdir(exist_ok=True)
        cache_dir = root / 'cache'
        proj = model.new_project(960, 540)
        proj['fps'] = 25
        proj['clips'] = [model.new_clip(self.light), model.new_clip(self.heavy_4k25), model.new_clip(self.light)]
        saved_path = root / 'project.clip'
        model.save_project(proj, saved_path)
        saved_text = saved_path.read_text(encoding='utf-8')
        self.assertNotIn('preview-video-v1', saved_text)
        self.assertNotIn('proxy-', saved_text)

        with mock.patch.object(preview_cache, 'directory', return_value=cache_dir), \
             mock.patch.dict(os.environ, {'CLIPCANVAS_REALTIME': '0'}):
            preview_cache.clear_cache()
            # Cold lazy_preview -> used_proxy False.
            m_cold = live_player.PlaybackMetrics(proj, 0.0, 0, True, 'test', preview_mode='auto')
            cancel = threading.Event()
            _, policy = preview_cache.resolve_playback_profile(proj, 0.0, 'auto')
            frames_cold = list(lazy_preview.video(proj, 0.0, 0, cancel, metrics=m_cold, proxy_policy=policy))
            self.assertGreater(len(frames_cold), 0)
            self.assertFalse(m_cold.used_proxy)

            # Build proxy for clip 1 (4K25) -> warm lazy_preview automatically leases it on clip 1's window!
            self.assertIsNotNone(preview_cache.prepare(self.heavy_4k25, 1280, None))
            m_warm = live_player.PlaybackMetrics(proj, 0.0, 0, True, 'test', preview_mode='auto')
            frames_warm = list(lazy_preview.video(proj, 0.0, 0, cancel, metrics=m_warm, proxy_policy=policy))
            self.assertEqual(len(frames_warm), len(frames_cold))
            self.assertTrue(m_warm.used_proxy)

            # Final export reads originals and matches an Auto-disabled export identically!
            out_auto = root / 'export-auto.mp4'
            out_full = root / 'export-full.mp4'
            engine.render(proj, out_auto, preview=False, quality='high', preview_edge='auto')
            engine.render(proj, out_full, preview=False, quality='high', preview_edge=0)
            pcm_auto = subprocess.check_output([
                self.ffmpeg, '-v', 'error', '-i', str(out_auto), '-vn', '-f', 's16le', '-ar', '48000', '-ac', '2', 'pipe:1',
            ], env=self.env)
            pcm_full = subprocess.check_output([
                self.ffmpeg, '-v', 'error', '-i', str(out_full), '-vn', '-f', 's16le', '-ar', '48000', '-ac', '2', 'pipe:1',
            ], env=self.env)
            self.assertEqual(pcm_auto, pcm_full)
            vid_auto = subprocess.check_output([
                self.ffmpeg, '-v', 'error', '-i', str(out_auto), '-an', '-frames:v', '5', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1',
            ], env=self.env)
            vid_full = subprocess.check_output([
                self.ffmpeg, '-v', 'error', '-i', str(out_full), '-an', '-frames:v', '5', '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1',
            ], env=self.env)
            self.assertEqual(vid_auto, vid_full)

    def test_mismatched_fps_fast_seek_matches_continuous_reference(self):
        # A 25 fps clip on a 59.94 fps timeline has LCM=2400 frames (40.04 s).
        # Verify the fast exact-PTS seek matches skip=0 continuous decoding pixel-for-pixel.
        src = self.root / 'pal25-for-ntsc60.mp4'
        subprocess.run([
            self.ffmpeg, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=25:d=4',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-g', '25', '-threads', '2', str(src),
        ], env=self.env, check=True)
        for clip_in, speed, at in ((0.0, 1.0, 2.5), (0.63, 1.0, 1.85), (0.2, 1.5, 1.6)):
            with self.subTest(clip_in=clip_in, speed=speed, at=at):
                proj = model.new_project(640, 360)
                proj['fps'] = 60000 / 1001
                clip = model.new_clip(src)
                clip['in'] = clip_in
                clip['speed'] = speed
                proj['clips'] = [clip]
                fast = engine.preview_frame(proj, at, preview_edge=0)
                # Compare against an unskipped full render seeked only at output.
                with tempfile.TemporaryDirectory() as scratch:
                    args, graph, _ = engine._graph(proj, True, scratch, video_only=True, preview_edge=0)
                    gp = Path(scratch) / 'ref.txt'
                    gp.write_text(graph, encoding='utf-8')
                    ref = subprocess.check_output([
                        self.ffmpeg, '-v', 'error', *args, *engine.filter_complex_script_args(gp),
                        '-ss', engine._fmt(fast['position']), '-map', '[outvideo]', '-frames:v', '1',
                        '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1',
                    ], env=self.env)
                self.assertEqual(_mean_diff(fast['pixels'], ref), 0.0)


class AutoProxyUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import gi
        gi.require_version('Gtk', '3.0')
        gi.require_version('Gdk', '3.0')
        from gi.repository import Gdk
        if Gdk.Screen.get_default() is None:
            raise unittest.SkipTest('Desktop display required for GTK UI tests')
        cls.folder = tempfile.TemporaryDirectory(prefix='clipcanvas-auto-proxy-ui-')
        cls.root = Path(cls.folder.name)
        cls.ffmpeg, cls.env = engine._tool('ffmpeg')
        cls.heavy = cls.root / 'heavy-4k60-ui.mp4'
        subprocess.run([
            cls.ffmpeg, '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=s=2560x1440:r=60:d=1.2',
            '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=1.2',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-threads', '2', str(cls.heavy),
        ], env=cls.env, check=True)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def pump(self, condition, timeout=15):
        from gi.repository import Gtk
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
            if condition():
                return
            time.sleep(0.01)
        self.fail('Timed out waiting for GTK condition')

    def test_import_auto_proxy_ui_controls_badges_and_preference_persistence(self):
        from gi.repository import Gtk
        from clipcanvas.app import ClipCanvasWindow
        cache_dir = self.root / 'ui-cache'
        prefs_dir = self.root / 'ui-prefs'
        rec_dir = self.root / 'ui-rec'
        with mock.patch.object(preview_cache, 'directory', return_value=cache_dir), \
             mock.patch.dict(os.environ, {'CLIPCANVAS_REALTIME': '0'}):
            preview_cache.clear_cache()
            w = ClipCanvasWindow(recovery_dir=rec_dir, preferences_dir=prefs_dir)
            w.canvas._pipeline.set_property('volume', 0)
            w.error = lambda msg: self.fail(msg)
            try:
                self.assertEqual(w.preview_quality.get_active_id(), 'auto')
                self.assertTrue(w.auto_proxy_item.get_active())
                w.start_project(1920, 1080)
                w.import_paths([str(self.heavy)], add_to_timeline=True)
                # Import finishes immediately while proxy builds in background.
                self.pump(lambda: not w.busy and len(w.project['clips']) == 1)
                # Wait for auto-proxy build to complete and reflect proxy readiness in the library tile tooltip
                # without overlaying a 'Proxy' text label on top of the thumbnail.
                resolved = preview_cache.ProxyManager._resolve(self.heavy)
                self.pump(lambda: (w.proxy_manager.status_for(self.heavy) or {}).get('state') == 'ready')
                self.pump(lambda: resolved in w._asset_badges and 'editing proxy ready' in (w._asset_badges[resolved][0].get_tooltip_text() or ''))
                preview_overlay = w.assets.get_children()[0].add_button.get_child().get_children()[0]
                overlay_texts = [c.get_text() for c in preview_overlay.get_children() if isinstance(c, Gtk.Label)]
                self.assertFalse(any('proxy' in t.lower() for t in overlay_texts))
                self.assertFalse(w.proxy_pill.get_visible(), 'Proxy pill hides cleanly once all builds finish')

                # Pause / Resume toggle works cleanly.
                w.toggle_proxy_pause()
                self.assertTrue(w.proxy_manager.snapshot()['paused'])
                w.toggle_proxy_pause()
                self.assertFalse(w.proxy_manager.snapshot()['paused'])

                # Explicit Full resolution override is remembered for future windows.
                w.preview_quality.set_active_id('0')
                self.pump(lambda: not w._scrub_settling)
                self.assertEqual(w.preferences.get('preview_quality'), '0')
            finally:
                w.cleanup()
                w.pool.shutdown(wait=True)
                w.frame_pool.shutdown(wait=True)
                w.destroy()

            # Second window honors saved explicit '0' preference instead of overriding it with 'auto'.
            w2 = ClipCanvasWindow(recovery_dir=rec_dir, preferences_dir=prefs_dir)
            try:
                self.assertEqual(w2.preview_quality.get_active_id(), '0')
                self.assertEqual(w2.canvas.preview_edge, 0)
            finally:
                w2.cleanup()
                w2.pool.shutdown(wait=True)
                w2.frame_pool.shutdown(wait=True)
                w2.destroy()


if __name__ == '__main__':
    unittest.main()
