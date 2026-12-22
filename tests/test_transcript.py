import copy
from pathlib import Path
import tempfile
import unittest

from clipcanvas import model, transcript


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.project = model.new_project()
        self.project['clips'] = [model.new_clip('video.mp4', {'duration': 20})]

    def cue(self, text, start):
        tokens = text.split()
        n = len(tokens)
        cue = model.new_caption(text, start, start+n)
        cue['word_timings'] = [dict(text=t, start=i/n, end=(i+1)/n) for i, t in enumerate(tokens)]
        self.project['captions'].append(cue)
        return cue

    def test_middle_and_reopen(self):
        for phrase in ('one two three', 'ഒന്ന് രണ്ട് മൂന്ന്'):
            self.project['captions'] = []
            self.cue(phrase, 2)
            self.cue('next', 8)
            before = copy.deepcopy(self.project)
            edited = transcript.cut(self.project, 0, 3, 4)
            self.assertEqual(before, self.project)
            self.assertEqual(model.project_duration(edited), 19)
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder)/'result.clip'
                model.save_project(edited, path)
                loaded = model.load_project(path)
            first, second = loaded['captions']
            a, _, b = phrase.split()
            self.assertEqual(transcript.words(first), [(a, 2, 3), (b, 3, 4)])
            self.assertEqual(first['text'], a+' '+b)
            self.assertEqual(second['start'], 7)

    def test_across_cues_and_speed(self):
        self.project['clips'][0]['speed'] = 2
        self.cue('a b', 1)
        self.cue('middle', 3)
        self.cue('c d', 5)
        result = transcript.cut(self.project, 0, 2, 6)
        self.assertEqual([c['text'] for c in result['captions']], ['a','d'])
        self.assertEqual(result['clips'][1]['in'], 12)
        self.assertEqual(result['captions'][1]['start'], 2)

    def test_trim_edges(self):
        self.cue('start here', 0)
        self.cue('the end', 18)
        for a, b in [(0, 1), (19, 20)]:
            edited = transcript.cut(self.project, 0, a, b)
            self.assertEqual(len(edited['clips']), 1)
            self.assertEqual(model.project_duration(edited), 19)

    def test_stale_words_and_protected_edges(self):
        cue = self.cue('one two', 1)
        cue['text'] = 'corrected'
        self.assertFalse(transcript.clip_words(self.project, 0))
        with self.assertRaises(ValueError):
            transcript.cut(self.project, 0, 1, 2)
        self.project['clips'][0]['fade_in'] = 3
        with self.assertRaises(ValueError):
            transcript.cut(self.project, 0, 1, 2)

    def test_missing_timing_inside_selection_is_protected(self):
        self.cue('before', 1)
        self.project['captions'].append(model.new_caption('manual', 2, 3))
        self.cue('after', 3)
        with self.assertRaises(ValueError):
            transcript.cut(self.project, 0, 1, 4)

    def test_multiple_ranges_same_cue_and_later_caption(self):
        self.cue('ഒന്ന് രണ്ട് മൂന്ന് നാല് അഞ്ച്', 1)
        self.cue('later', 12)
        before = copy.deepcopy(self.project)
        edited = transcript.cut_many(self.project, 0, [(4,5), (2,3), (2,3)])
        self.assertEqual(self.project, before)
        self.assertEqual(model.project_duration(edited), 18)
        self.assertEqual(transcript.words(edited['captions'][0]),
                         [('ഒന്ന്',1,2), ('മൂന്ന്',2,3), ('അഞ്ച്',3,4)])
        self.assertEqual(edited['captions'][1]['start'], 10)
        self.assertEqual(len(edited['clips']), 3)

    def test_edges_and_middle(self):
        self.cue('first second', 0)
        self.cue('last', 19)
        edited = transcript.cut_many(self.project, 0, [(0,1),(4,6),(5,7),(19,20)])
        self.assertEqual([(c['in'],c['out']) for c in edited['clips']], [(1,4),(7,19)])
        self.assertEqual(transcript.words(edited['captions'][0]), [('second',0,1)])
        with self.assertRaises(ValueError):
            transcript.cut_many(self.project, 0, [(0,10),(10,20)])
