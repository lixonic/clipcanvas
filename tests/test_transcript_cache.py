import copy
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock

from clipcanvas import captions, model, transcript, transcript_cache as cache, visuals


class CacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)/'source.mp4'
        self.path.write_bytes(b'video')
        self.project = model.new_project()
        self.project['clips'] = [model.new_clip(self.path, {'duration':8})]
        cue = model.new_caption('ഒന്ന് രണ്ട് മൂന്ന് നാല്', 0, 8)
        cue['word_timings'] = [dict(text=t,start=i/4,end=(i+1)/4) for i,t in enumerate(cue['text'].split())]
        self.recognize = Mock(return_value=dict(language='ml', captions=[cue]))

    def run_job(self, language='ml', name='small', force=False):
        result = cache.generate(self.project, list(range(len(self.project['clips']))),
                                language, name, self.recognize, Event(), force)
        self.project.setdefault('transcripts',{}).update(result['updates'])
        return result['captions']

    def test_save_reopen_no_captions_and_remap(self):
        self.run_job()
        target = self.path.with_suffix('.clip')
        model.save_project(self.project, target)
        self.project = model.load_project(target)
        self.assertFalse(self.project['captions'])
        self.project = model.split_item(self.project,'clips',0,4)
        self.project['clips'][0]['in'] = 2
        self.project['clips'][1]['speed'] = 2
        self.project['show_captions'] = False
        self.project['captions'] = self.run_job()
        a,b = self.project['captions']
        self.assertEqual(transcript.words(a), [('രണ്ട്',0,2)])
        self.assertEqual(transcript.words(b), [('മൂന്ന്',2,3), ('നാല്',3,4)])
        self.assertEqual(visuals.active_captions(self.project,1), [])
        self.project['show_captions'] = True
        self.assertEqual(visuals.active_captions(self.project,1), [a])
        self.project['captions'].clear()
        self.run_job()
        self.recognize.assert_called_once()

    def test_settings_file_and_regeneration(self):
        self.run_job()
        self.run_job()
        self.run_job(force=True)
        self.run_job('en')
        self.run_job('en','tiny')
        self.path.write_bytes(b'other media')
        self.run_job('en','tiny')
        self.assertEqual(self.recognize.call_count,5)
        before = copy.deepcopy(self.project)
        self.recognize.side_effect = captions.CaptionError('cancelled')
        with self.assertRaises(captions.CaptionError):
            self.run_job(force=True)
        self.assertEqual(self.project,before)

    def test_duplicate_source_and_partial_words(self):
        self.project = model.split_item(self.project,'clips',0,3)
        items = self.run_job()
        self.recognize.assert_called_once()
        self.assertEqual(transcript.words(items[0])[-1], ('രണ്ട്',2,3))
        self.assertEqual(transcript.words(items[1])[0], ('രണ്ട്',3,4))
        self.assertNotEqual(items[0]['id'],items[1]['id'])
