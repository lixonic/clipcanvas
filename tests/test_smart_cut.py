import copy
import unittest

from clipcanvas import model, smart_cut


class SmartCutTests(unittest.TestCase):
    def setUp(self):
        self.project = model.new_project()
        self.clip = model.new_clip('speech.mp4', {'duration': 60})
        self.project['clips'] = [self.clip]

    def test_batch_preserves_settings_and_original(self):
        self.clip.update(zoom=1.2, fade_in=.3, fade_out=.4, rotation=90)
        before = copy.deepcopy(self.project)
        cuts = smart_cut.proposals(self.project, 0, [(3+i*6, 4+i*6) for i in range(10)], 'Tight')
        edited = smart_cut.cut_intervals(self.project, 0, cuts)
        self.assertEqual(self.project, before)
        self.assertAlmostEqual(model.project_duration(edited), 52)
        clips = edited['clips']
        self.assertEqual(len({c['id'] for c in clips}), 11)
        self.assertTrue(all(c['zoom'] == 1.2 and c['rotation'] == 90 for c in clips))
        self.assertEqual([c['fade_in'] for c in clips], [.3]+[0]*10)
        self.assertEqual([c['fade_out'] for c in clips], [0]*10+[.4])

    def test_source_mapping(self):
        self.clip.update(speed=2, **{'in': 5})
        self.project['clips'].insert(0, model.new_clip('intro.mp4', {'duration': 10}))
        cuts = smart_cut.proposals(self.project, 1, [(2, 4)], 'Tight')
        self.assertEqual(cuts, [(11.1, 11.9)])
        _, a, b = smart_cut.cut_intervals(self.project, 1, cuts)['clips']
        self.assertAlmostEqual(a['out'], 7.2)
        self.assertAlmostEqual(b['in'], 8.8)

    def test_unsafe_cuts(self):
        self.clip.update(fade_in=2)
        self.assertFalse(smart_cut.proposals(self.project, 0, [(0, 60)], 'Natural'))
        for cuts in ([(1, 3)], [(3, 5), (4, 6)], [(55, 60)], []):
            with self.assertRaises(ValueError):
                smart_cut.cut_intervals(self.project, 0, cuts)

    def test_detect_trimmed_audio(self):
        import shutil
        import subprocess
        import tempfile
        import threading
        from pathlib import Path
        if not shutil.which('ffmpeg'):
            self.skipTest('FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'tone.wav'
            subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
                            'sine=frequency=440:duration=5', '-af',
                            "volume=0:enable='between(t,2,3)'", str(path)], check=True)
            self.clip.update(path=str(path), **{'in': 1, 'out': 4})
            spans = smart_cut.detect(self.clip, -35, threading.Event())
            self.assertEqual(len(spans), 1)
            self.assertAlmostEqual(spans[0][0], 1, delta=.04)
            self.assertAlmostEqual(spans[0][1], 2, delta=.04)
