"""Exercise detection and the actual export/preview filter on compressed video."""
from pathlib import Path
import subprocess
import tempfile
import unittest

from clipcanvas import engine, model, watermark


class WatermarkTests(unittest.TestCase):
    def test_detect_skip_preview_and_export(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary, env = engine._tool('ffmpeg')
            width, height = 1280, 720
            base = bytearray([64]) * (width*height)
            output = root/'marked.mp4'
            def encode(pixels, path):
                subprocess.run([binary, '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray',
                    '-s', '1280x720', '-i', 'pipe:0', '-vf', 'tpad=stop_mode=clone:stop_duration=0.4',
                    '-threads', '1', '-pix_fmt', 'yuv420p', '-c:v', 'libx264', str(path)],
                    input=pixels, env=env, check=True)
            encode(base, root/'clean.mp4')
            self.assertIsNone(watermark.detect(model.new_clip(root/'clean.mp4')))
            side = 48
            for i, alpha in enumerate(watermark._template('720')):
                y, x = divmod(i, side)
                base[(height-120+y)*width+width-120+x] += round(.7*alpha)
            encode(base, output)
            clip = model.new_clip(output)
            clip['sparkle_patch'] = watermark.detect(clip)
            self.assertEqual(clip['sparkle_patch'], {'template':'720', 'offset':120})
            p = model.new_project(width,height)
            p['clips'] = [clip]
            model.validate_project(p)
            # The flat background makes any surviving mark measurable.
            picture = engine.preview_frame(p,.1,preview_edge=0)['pixels']
            repaired = [picture[3*((height-120+y)*width+width-120+x)]
                        for y in range(side) for x in range(side)]
            self.assertLess(sum(abs(value-64) for value in repaired)/len(repaired), 2)
            self.assertLess(max(repaired), 85)
            target = root/'exported.mp4'
            engine.render(p, target)
            self.assertIsNone(watermark.detect(model.new_clip(target)))

    def test_two_sparkles_iterative_detection_preview_export_and_save(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary, env = engine._tool('ffmpeg')
            width, height = 1280, 720
            side = 48
            base = bytearray([64]) * (width * height)
            template = watermark._template('720')
            # Place one sparkle at a standard offset and a second shifted sparkle nearby.
            for ox, oy, strength in ((144, 144, 0.6), (111, 115, 0.75)):
                for i, alpha in enumerate(template):
                    y, x = divmod(i, side)
                    idx = (height - oy + y) * width + (width - ox + x)
                    base[idx] = min(255, base[idx] + round(strength * alpha))
            source = root / 'double.mp4'
            subprocess.run([binary, '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray',
                '-s', '1280x720', '-i', 'pipe:0', '-vf', 'tpad=stop_mode=clone:stop_duration=0.4',
                '-threads', '1', '-pix_fmt', 'yuv420p', '-c:v', 'libx264', str(source)],
                input=base, env=env, check=True)
            clip = model.new_clip(source)
            first = watermark.detect(clip)
            self.assertIsNotNone(first)
            clip['sparkle_patch'] = watermark.merge_patches(clip.get('sparkle_patch'), first)
            second = watermark.detect(clip)
            self.assertIsNotNone(second)
            clip['sparkle_patch'] = watermark.merge_patches(clip.get('sparkle_patch'), second)
            self.assertIsInstance(clip['sparkle_patch'], list)
            self.assertEqual(len(clip['sparkle_patch']), 2)
            # A third scan on the already-repaired clip finds no remaining sparkle.
            self.assertIsNone(watermark.detect(clip))
            project = model.new_project(width, height)
            project['clips'] = [clip]
            model.validate_project(project)
            saved = root / 'double.clip'
            model.save_project(project, saved)
            reloaded = model.load_project(saved)
            self.assertEqual(reloaded['clips'][0]['sparkle_patch'], clip['sparkle_patch'])
            picture = engine.preview_frame(reloaded, .1, preview_edge=0)['pixels']
            for ox, oy in ((144, 144), (111, 115)):
                repaired = [picture[3 * ((height - oy + y) * width + (width - ox + x))]
                            for y in range(side) for x in range(side)]
                self.assertLess(sum(abs(value - 64) for value in repaired) / len(repaired), 2.5)
                self.assertLess(max(repaired), 85)
            target = root / 'double-exported.mp4'
            engine.render(reloaded, target)
            self.assertIsNone(watermark.detect(model.new_clip(target)))

    def test_disappearing_static_sparkle(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary, env = engine._tool('ffmpeg')
            width, height, fps = 1280, 720, 24
            side = 48
            ox, oy = 144, 154
            template = watermark._template('2026-48')
            raw = bytearray()
            for idx in range(48):
                frame = bytearray([64]) * (width * height)
                if idx < 6:
                    for i, alpha in enumerate(template):
                        y, x = divmod(i, side)
                        frame[(height - oy + y) * width + (width - ox + x)] = min(255, 64 + round(0.8 * alpha))
                elif idx >= 20:
                    # Place a distinct bright square where the sparkle used to be; it must stay untouched.
                    for y in range(18, 30):
                        for x in range(18, 30):
                            frame[(height - oy + y) * width + (width - ox + x)] = 200
                raw.extend(frame)
            source = root / 'transient.mp4'
            subprocess.run([binary, '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray',
                '-s', f'{width}x{height}', '-r', str(fps), '-i', 'pipe:0',
                '-threads', '1', '-pix_fmt', 'yuv420p', '-c:v', 'libx264', str(source)],
                input=bytes(raw), env=env, check=True)
            clip = model.new_clip(source)
            patch = watermark.detect(clip)
            self.assertIsNotNone(patch)
            self.assertIn('start', patch)
            self.assertIn('end', patch)
            self.assertLess(patch['end'], 0.5)
            clip['sparkle_patch'] = patch
            self.assertIsNone(watermark.detect(clip))
            project = model.new_project(width, height)
            project['fps'] = float(fps)
            project['clips'] = [clip]
            model.validate_project(project)
            saved = root / 'transient.clip'
            model.save_project(project, saved)
            reloaded = model.load_project(saved)
            self.assertEqual(reloaded['clips'][0]['sparkle_patch'], patch)
            early = engine.preview_frame(reloaded, 0.0, preview_edge=0)['pixels']
            repaired = [early[3 * ((height - oy + y) * width + (width - ox + x))]
                        for y in range(side) for x in range(side)]
            self.assertLess(sum(abs(v - 64) for v in repaired) / len(repaired), 2.5)
            self.assertLess(max(repaired), 85)
            late = engine.preview_frame(reloaded, 1.2, preview_edge=0)['pixels']
            marker = [late[3 * ((height - oy + y) * width + (width - ox + x))]
                      for y in range(20, 28) for x in range(20, 28)]
            self.assertGreater(sum(marker) / len(marker), 180)
            target = root / 'transient-exported.mp4'
            engine.render(reloaded, target)
            self.assertIsNone(watermark.detect(model.new_clip(target)))

    def test_drifting_and_disappearing_sparkle_and_split(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary, env = engine._tool('ffmpeg')
            width, height, fps = 1280, 720, 24
            side = 48
            template = watermark._template('2026-48')
            raw = bytearray()
            positions = {}
            for idx in range(60):
                frame = bytearray([64]) * (width * height)
                if idx < 30:
                    ox = 140 - idx // 2
                    oy = 144 - idx // 2
                    positions[idx] = (ox, oy)
                    for i, alpha in enumerate(template):
                        y, x = divmod(i, side)
                        frame[(height - oy + y) * width + (width - ox + x)] = min(255, 64 + round(0.85 * alpha))
                elif idx < 34:
                    ox, oy = 125, 129
                    strength = 0.85 * (34 - idx) / 5.0
                    for i, alpha in enumerate(template):
                        y, x = divmod(i, side)
                        frame[(height - oy + y) * width + (width - ox + x)] = min(255, 64 + round(strength * alpha))
                raw.extend(frame)
            source = root / 'drifting.mp4'
            subprocess.run([binary, '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'gray',
                '-s', f'{width}x{height}', '-r', str(fps), '-i', 'pipe:0',
                '-threads', '1', '-pix_fmt', 'yuv420p', '-c:v', 'libx264', str(source)],
                input=bytes(raw), env=env, check=True)
            clip = model.new_clip(source)
            patch = watermark.detect(clip)
            self.assertIsNotNone(patch)
            self.assertIn('segments', patch)
            self.assertGreaterEqual(len(patch['segments']), 3)
            self.assertLess(patch['segments'][-1][1], 2.0)
            clip['sparkle_patch'] = patch
            self.assertIsNone(watermark.detect(clip))
            project = model.new_project(width, height)
            project['fps'] = float(fps)
            project['clips'] = [clip]
            model.validate_project(project)
            saved = root / 'drifting.clip'
            model.save_project(project, saved)
            reloaded = model.load_project(saved)
            self.assertEqual(reloaded['clips'][0]['sparkle_patch'], patch)
            # Check both original and split clips at start, mid-drift, and late-drift.
            split = model.split_item(reloaded, 'clips', 0, 0.5)
            for candidate in (reloaded, split):
                for frame_idx in (0, 14, 26):
                    ox, oy = positions[frame_idx]
                    pic = engine.preview_frame(candidate, frame_idx / fps, preview_edge=0)['pixels']
                    repaired = [pic[3 * ((height - oy + y) * width + (width - ox + x))]
                                for y in range(side) for x in range(side)]
                    self.assertLess(sum(abs(v - 64) for v in repaired) / len(repaired), 2.5)
                    self.assertLess(max(repaired), 85)
            target = root / 'drifting-exported.mp4'
            engine.render(reloaded, target)
            self.assertIsNone(watermark.detect(model.new_clip(target)))

    def test_validate_and_merge_patches(self):
        single = {'template': '720', 'offset': 120}
        shifted = {'template': '2026-48', 'offset_x': 111, 'offset_y': 115}
        timed = {'template': '2026-48', 'offset_x': 143, 'offset_y': 154, 'start': 0.0, 'end': 0.25}
        tracked = {'template': '2026-48', 'segments': [[0.0, 0.5, 139, 145], [0.5, 1.0, 135, 141]]}
        watermark.validate(single)
        watermark.validate(shifted)
        watermark.validate(timed)
        watermark.validate(tracked)
        watermark.validate([single, shifted, timed, tracked])
        self.assertEqual(watermark.merge_patches(None, single), single)
        self.assertEqual(watermark.merge_patches(single, single), single)
        self.assertEqual(watermark.merge_patches(single, shifted), [single, shifted])
        self.assertEqual(watermark.merge_patches(timed, timed), timed)
        self.assertEqual(watermark.merge_patches(tracked, tracked), tracked)
        self.assertEqual(watermark.merge_patches(single, tracked), [single, tracked])
        for bad in ([], 'bad', {'template': '720', 'offset': True},
                    {'template': '720', 'offset': 40},
                    {'template': '720', 'offset': 250},
                    {'template': '720', 'offset': 120, 'offset_x': 120},
                    {'template': 'unknown', 'offset': 120},
                    {'template': '720', 'offset': 120, 'start': 0.0},
                    {'template': '720', 'offset': 120, 'start': -0.1, 'end': 1.0},
                    {'template': '720', 'offset': 120, 'start': 1.0, 'end': 1.0},
                    {'template': '720', 'offset': 120, 'start': True, 'end': 1.0},
                    {'template': '720', 'segments': []},
                    {'template': '720', 'segments': [[0.0, 0.5, 40, 120]]},
                    {'template': '720', 'segments': [[0.5, 1.0, 120, 120], [0.2, 0.8, 120, 120]]},
                    {'template': '720', 'segments': [[0.0, 0.5, 120, 120]], 'offset': 120}):
            with self.assertRaises(ValueError):
                watermark.validate(bad)

    def test_manual_region_preview_export_and_persistence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary, env = engine._tool('ffmpeg')
            source = root/'source.mp4'
            subprocess.run([binary, '-v', 'error', '-f', 'lavfi', '-i',
                            'color=gray:s=320x180:d=0.4,drawbox=x=40:y=60:w=20:h=12:c=white:t=fill',
                            '-threads', '1', str(source)], check=True, env=env)
            clip = model.new_clip(source)
            clip['watermark_region'] = [36/320, 56/180, 64/320, 76/180]
            project = model.new_project(320, 180)
            project['clips'] = [clip]
            path = root/'edit.clip'
            model.save_project(project, path)
            project = model.load_project(path)
            self.assertEqual(project['clips'][0]['watermark_region'], clip['watermark_region'])
            target = root/'export.mp4'
            engine.render(project, target)
            exported = model.new_project(320, 180)
            exported['clips'] = [model.new_clip(target)]
            for timeline in (project, exported):
                pixels = engine.preview_frame(timeline, .1, preview_edge=0)['pixels']
                center = pixels[3*(66*320+50)]
                background = pixels[3*(66*320+20)]
                self.assertLess(abs(center-background), 5)
            engine.thumbnail(source, root/'edge.png', watermark_region=[0, 0, .2, .2])

    def test_invalid_manual_regions(self):
        for region in ([0, 0, 0, .1], [0, 0, 2, 1], [False, 0, 1, 1],
                       [0, float('nan'), .5, .5], 'invalid'):
            with self.assertRaises(ValueError):
                watermark.validate_region(region)

    def test_magic_fill_moving_texture_split_export_and_thumbnail(self):
        import math
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary, env = engine._tool('ffmpeg')
            width, height, fps = 320, 240, 24
            frames = 18
            # Generate moving textured video: left side has a vertically-striped
            # moving green wave (changes over time t), right side is dark wall.
            raw = bytearray()
            for f in range(frames):
                phase = f * 0.45
                frame = bytearray(width * height * 3)
                for y in range(height):
                    wave_y = 22.0 * math.sin(y / 14.0 + phase)
                    row = y * width * 3
                    for x in range(width):
                        i = row + x * 3
                        if x < 245:
                            v = int(max(15, min(140, round(62 + 16 * math.sin(x / 9.0) + wave_y))))
                            frame[i] = v
                            frame[i + 1] = min(255, v + 14)
                            frame[i + 2] = v
                        else:
                            frame[i] = 18
                            frame[i + 1] = 14
                            frame[i + 2] = 12
                # Stamp two bright stacked boxes/sparkles crossing x=245 near bottom-right.
                for cx, cy in ((224, 196), (250, 196)):
                    for y in range(cy - 10, cy + 11):
                        for x in range(cx - 10, cx + 11):
                            i = (y * width + x) * 3
                            frame[i] = 215
                            frame[i + 1] = 215
                            frame[i + 2] = 215
                raw.extend(frame)

            source = root / 'moving-stacked.mp4'
            subprocess.run([
                binary, '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                '-s', f'{width}x{height}', '-r', str(fps), '-i', 'pipe:0',
                '-threads', '1', '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-crf', '16',
                str(source),
            ], input=bytes(raw), env=env, check=True)

            region = [204 / width, 178 / height, 272 / width, 216 / height]
            magic = watermark.solve_magic_region(source, region, at=0.0)
            watermark.validate_magic_region(magic)

            clip = model.new_clip(source)
            clip['watermark_magic'] = magic
            self.assertTrue(watermark.active(clip))

            project = model.new_project(width, height)
            project['fps'] = float(fps)
            project['clips'] = [clip]
            saved = root / 'magic.clip'
            model.save_project(project, saved)
            reloaded = model.load_project(saved)
            self.assertEqual(reloaded['clips'][0]['watermark_magic'], magic)

            # Split clip must preserve watermark_magic on both halves without pad collision.
            split = model.split_item(reloaded, 'clips', 0, 0.35)
            self.assertEqual(split['clips'][0]['watermark_magic'], magic)
            self.assertEqual(split['clips'][1]['watermark_magic'], magic)

            # Export and verify repaired pixels on first and later frames.
            target = root / 'magic-export.mp4'
            engine.render(split, target)
            exported = model.new_project(width, height)
            exported['fps'] = float(fps)
            exported['clips'] = [model.new_clip(target)]

            early = engine.preview_frame(exported, 0.0, preview_edge=0)['pixels']
            late = engine.preview_frame(exported, 0.5, preview_edge=0)['pixels']

            # Both stacked bright marks (215) must be erased cleanly on early & late frames.
            for pic in (early, late):
                left_star = [pic[3 * (y * width + x)] for y in range(190, 203) for x in range(218, 231)]
                right_star = [pic[3 * (y * width + x)] for y in range(190, 203) for x in range(247, 258)]
                self.assertLess(sum(left_star) / len(left_star), 135)
                self.assertLess(max(left_star), 175)
                self.assertLess(sum(right_star) / len(right_star), 65)

            # Repaired interior must track live moving texture (not a frozen frame 0 copy).
            early_patch = [early[3 * (y * width + x)] for y in range(186, 208) for x in range(212, 240)]
            late_patch = [late[3 * (y * width + x)] for y in range(186, 208) for x in range(212, 240)]
            mean_diff = sum(abs(a - b) for a, b in zip(early_patch, late_patch)) / len(early_patch)
            self.assertGreater(mean_diff, 5.0, 'Magic Fill remap must update live pixels across frames')

            # Dialog thumbnail path + flush bottom-right corner must succeed cleanly.
            engine.thumbnail(source, root / 'thumb-magic.png', at=0.1, watermark_magic=magic)
            self.assertTrue((root / 'thumb-magic.png').is_file())
            corner_magic = watermark.solve_magic_region(source, [0.75, 0.80, 1.0, 1.0], at=0.0)
            engine.thumbnail(source, root / 'thumb-corner.png', at=0.1, watermark_magic=corner_magic)
            self.assertTrue((root / 'thumb-corner.png').is_file())

    def test_temporal_magic_fill_tracks_panning_edge_split_cache_and_cancel(self):
        import math
        import os
        import threading
        from unittest import mock

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache_home = root / 'xdg-cache'
            binary, env = engine._tool('ffmpeg')
            width, height, fps = 320, 240, 24
            frames = 18

            # Hard-panning scene: a sharp vertical boundary between textured
            # bright-green wall (left) and dark doorway (right) slides rightward
            # at 4 px/frame directly across a stationary 2-sparkle watermark box.
            raw = bytearray()
            for f in range(frames):
                edge_x = 198 + f * 4  # f=0 -> 198 (left of box); f=15 -> 258 (across box)
                frame = bytearray(width * height * 3)
                for y in range(height):
                    row = y * width * 3
                    for x in range(width):
                        i = row + x * 3
                        if x < edge_x:
                            # Textured green background that moves with the pan
                            wx = x - f * 4
                            v = int(max(45, min(145, round(86 + 14 * math.sin(wx / 7.0) + 10 * math.cos(y / 9.0)))))
                            frame[i] = max(0, v - 22)
                            frame[i + 1] = min(255, v + 32)
                            frame[i + 2] = max(0, v - 24)
                        else:
                            frame[i] = 18
                            frame[i + 1] = 16
                            frame[i + 2] = 15
                # Stationary bright dual watermark marks inside [204..264, 178..216].
                for cx, cy in ((222, 196), (244, 196)):
                    for y in range(cy - 8, cy + 9):
                        for x in range(cx - 8, cx + 9):
                            i = (y * width + x) * 3
                            frame[i] = 235
                            frame[i + 1] = 235
                            frame[i + 2] = 235
                raw.extend(frame)

            source = root / 'panning-watermark.mp4'
            subprocess.run([
                binary, '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                '-s', f'{width}x{height}', '-r', str(fps), '-i', 'pipe:0',
                '-threads', '1', '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-crf', '16',
                str(source),
            ], input=bytes(raw), env=env, check=True)

            region = [204 / width, 178 / height, 266 / width, 216 / height]
            with mock.patch.dict(os.environ, {'XDG_CACHE_HOME': str(cache_home), 'LOCALAPPDATA': str(cache_home)}):
                progress_events = []
                magic = watermark.bake_magic_region(
                    source, region, bake_start=0.0, bake_end=frames / fps,
                    progress=lambda d, t: progress_events.append((d, t)),
                )
                self.assertEqual(magic['mode'], 'temporal')
                watermark.validate_magic_region(magic)
                self.assertTrue(progress_events)
                self.assertEqual(progress_events[-1][0], progress_events[-1][1])

                cached_files = list(watermark.magic_cache_dir().glob('*.mkv'))
                self.assertEqual(len(cached_files), 1)
                cached_mkv = cached_files[0]
                cached_mtime = cached_mkv.stat().st_mtime_ns

                # Pre-set cancel aborts cleanly without writing a new cache entry.
                cancel_evt = threading.Event()
                cancel_evt.set()
                with self.assertRaises(engine.RenderCancelled):
                    watermark.bake_magic_region(
                        source, [0.1, 0.1, 0.3, 0.3], bake_start=0.0, bake_end=frames / fps,
                        cancel=cancel_evt,
                    )

                clip = model.new_clip(source)
                clip['watermark_magic'] = magic
                project = model.new_project(width, height)
                project['fps'] = float(fps)
                project['clips'] = [clip]

                saved = root / 'temporal-magic.clip'
                model.save_project(project, saved)
                reloaded = model.load_project(saved)
                self.assertEqual(reloaded['clips'][0]['watermark_magic'], magic)

                # Split must preserve watermark_magic and reuse existing cache (0ms rebuild).
                split = model.split_item(reloaded, 'clips', 0, 0.35)
                target = root / 'temporal-export.mp4'
                engine.render(split, target)
                self.assertEqual(cached_mkv.stat().st_mtime_ns, cached_mtime)

                exported = model.new_project(width, height)
                exported['fps'] = float(fps)
                exported['clips'] = [model.new_clip(target)]

                early = engine.preview_frame(exported, 0.0, preview_edge=0)['pixels']
                late = engine.preview_frame(exported, 15 / fps, preview_edge=0)['pixels']

                # On frame 0, edge_x=198 is LEFT of the box -> both watermark sites must be DARK.
                for cx in (222, 244):
                    early_g = [early[3 * (y * width + x) + 1] for y in range(190, 203) for x in range(cx - 5, cx + 6)]
                    self.assertLess(sum(early_g) / len(early_g), 45)
                    self.assertLess(max(early_g), 70)

                # On frame 15, edge_x=258 has panned PAST both marks -> both sites must now be GREEN!
                for cx in (222, 244):
                    late_r = [late[3 * (y * width + x)] for y in range(190, 203) for x in range(cx - 5, cx + 6)]
                    late_g = [late[3 * (y * width + x) + 1] for y in range(190, 203) for x in range(cx - 5, cx + 6)]
                    mean_r = sum(late_r) / len(late_r)
                    mean_g = sum(late_g) / len(late_g)
                    self.assertGreater(mean_g, 85, 'Late frame must track newly arrived green wall')
                    self.assertLess(mean_g, 175, 'Sparkle white (235) must be erased on late frame')
                    self.assertGreater(mean_g - mean_r, 30, 'Late frame must preserve green tint')

                # Fast 1-frame dialog preview + cached thumbnail both work cleanly.
                engine.thumbnail(source, root / 'thumb-preview.png', at=0.25, watermark_magic_preview=region)
                engine.thumbnail(source, root / 'thumb-temporal.png', at=0.25, watermark_magic=magic)
                self.assertTrue((root / 'thumb-preview.png').is_file())
                self.assertTrue((root / 'thumb-temporal.png').is_file())

                # Deleting cache auto-rebakes seamlessly on demand.
                cached_mkv.unlink()
                rebuilt_pic = engine.preview_frame(reloaded, 15 / fps, preview_edge=0)['pixels']
                rebuilt_g = [rebuilt_pic[3 * (y * width + x) + 1] for y in range(190, 203) for x in range(217, 228)]
                self.assertGreater(sum(rebuilt_g) / len(rebuilt_g), 85)
                self.assertTrue(cached_mkv.is_file())

    def test_temporal_magic_fill_preserves_multiclip_audio(self):
        """A later clip with temporal Magic Fill must not starve earlier clips' audio during export."""
        import array
        import math
        from unittest import mock

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cache_dir = root / 'magic-cache'
            binary, env = engine._tool('ffmpeg')
            first = root / 'first.mp4'
            second = root / 'second.mp4'
            subprocess.run([
                binary, '-v', 'error', '-y',
                '-f', 'lavfi', '-i', 'color=blue:s=320x180:r=24:d=5',
                '-f', 'lavfi', '-i', 'sine=f=440:r=48000:d=5',
                '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-preset', 'ultrafast',
                '-c:a', 'aac', str(first),
            ], env=env, check=True)
            subprocess.run([
                binary, '-v', 'error', '-y',
                '-f', 'lavfi', '-i', 'color=red:s=320x180:r=24:d=2',
                '-f', 'lavfi', '-i', 'sine=f=880:r=48000:d=2',
                '-pix_fmt', 'yuv420p', '-c:v', 'libx264', '-preset', 'ultrafast',
                '-c:a', 'aac', str(second),
            ], env=env, check=True)

            region = [0.60, 0.60, 0.80, 0.80]
            with mock.patch.object(watermark, 'magic_cache_dir', return_value=cache_dir):
                magic = watermark.bake_magic_region(second, region, bake_start=0.0, bake_end=2.0)
                self.assertEqual(magic['mode'], 'temporal')

                clip0 = model.new_clip(first)
                clip0['transition'] = 'fade'
                clip0['transition_duration'] = 0.5
                clip1 = model.new_clip(second)
                clip1['watermark_magic'] = magic

                project = model.new_project(320, 180)
                project['fps'] = 24.0
                project['clips'] = [clip0, clip1]

                _, graph, _ = engine._graph(project, scratch=root)
                self.assertNotIn('nullsink', graph)

                preview_flt = watermark.preview_magic_overlay_filter(
                    second, region, at=0.0, metadata=engine.probe(second), scratch=root,
                )
                self.assertNotIn('nullsink', ','.join(preview_flt))

                target = root / 'multiclip-magic-export.mp4'
                engine.render(project, target)

                raw = subprocess.check_output([
                    binary, '-v', 'error', '-i', str(target),
                    '-f', 's16le', '-ac', '1', '-ar', '8000', '-',
                ], env=env)
                samples = array.array('h')
                samples.frombytes(raw)
                # Total timeline is 5 + 2 - 0.5 = 6.5 s; every full second must carry tone audio.
                for sec in range(6):
                    chunk = samples[sec * 8000:(sec + 1) * 8000]
                    rms = math.sqrt(sum(v * v for v in chunk) / len(chunk)) / 32768.0
                    db = 20.0 * math.log10(rms) if rms > 1e-9 else -99.9
                    self.assertGreater(db, -35.0, f'Audio dropped to silence at {sec}s ({db:.1f} dB)')

    def test_invalid_magic_regions(self):
        for bad in (
            'bad',
            {},
            {'region': [0, 0, .2, .2], 'size': [320, 180], 'roi': [0, 0, 100, 100],
             'grid': [0, 0, 4, 4, 2], 'offsets': 'not-base64!!!', 'feather': 4},
            {'region': [0, 0, .2, .2], 'size': [320, 180], 'roi': [0, 0, 400, 100],
             'grid': [0, 0, 4, 4, 2], 'offsets': '', 'feather': 4},
            {'mode': 'temporal', 'region': [0, 0, .2, .2], 'size': [320, 180],
             'bake_start': 2.0, 'bake_end': 1.0, 'fps': 24.0, 'feather': 4},
            {'mode': 'temporal', 'region': [0, 0, .2, .2], 'size': [320, 180],
             'bake_start': 0.0, 'bake_end': 1.0, 'fps': 0.0, 'feather': 4},
            {'mode': 'temporal', 'region': [0, 0, .2, .2], 'size': [320, 180],
             'bake_start': -1.0, 'bake_end': 1.0, 'fps': 24.0, 'feather': 4},
        ):
            with self.assertRaises(ValueError):
                watermark.validate_magic_region(bad)
