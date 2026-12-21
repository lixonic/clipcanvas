import io
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from clipcanvas.download import download


class DownloadTests(unittest.TestCase):
    def test_reject_local_link(self):
        with self.assertRaises(ValueError):
            download('file:///tmp/movie.mp4', '.', Event())

    def test_cancel_cleans_up(self):
        cancel = Event()
        cancel.set()
        with TemporaryDirectory() as folder, patch('clipcanvas.download.urlopen', return_value=io.BytesIO(b'data')):
            self.assertIsNone(download('https://example.org/movie.mp4', folder, cancel))
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_direct_audio_preserved(self):
        response = io.BytesIO(b'audio')
        response.length = 0
        info = dict(duration=2, has_audio=True, has_video=False)
        with TemporaryDirectory() as folder, patch('clipcanvas.download.urlopen', return_value=response), \
                patch('clipcanvas.download.engine.probe', return_value=info):
            path = download('https://example.org/song.mp3?q=1', folder, Event(), True)
            self.assertEqual(Path(path).read_bytes(), b'audio')
            self.assertEqual(Path(path).suffix, '.mp3')

    def test_resolution_list(self):
        from clipcanvas.download import video_sizes
        formats = [dict(width=720, height=1280), dict(width=1920, height=1080),
                   dict(width=720, height=1280), dict(vcodec='none'),
                   dict(width=3840, height=2160, has_drm=True)]
        self.assertEqual(video_sizes(formats), [(1920, 1080), (720, 1280)])
