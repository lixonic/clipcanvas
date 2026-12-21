"""Download a single media file into persistent project source storage."""
import json
import os
from pathlib import Path
import re
import sys
import signal
import subprocess
import tempfile
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from clipcanvas import engine, platform_compat

AUDIO = {'.mp3', '.wav', '.aac', '.ogg', '.opus', '.m4a', '.flac', '.wma'}
VIDEO = {'.mp4', '.mov', '.mkv', '.webm', '.avi', '.m4v', '.ts', '.flv', '.mpeg', '.mpg'}


EXTRACTOR = Path(__file__).resolve().parent / 'vendor' / 'yt_dlp-2026.12.12-py3-none-any.whl'


def video_sizes(formats):
    sizes = {(int(f['width']), int(f['height'])) for f in formats
             if f.get('width') and f.get('height') and f.get('vcodec') != 'none'
             and not f.get('has_drm')}
    return sorted(sizes, key=lambda size: (size[0] * size[1], size), reverse=True)


def resolutions(url, cancel):
    if media_name(url).suffix.lower() in (VIDEO | AUDIO):
        return []
    with tempfile.TemporaryDirectory() as tmp:
        return from_page(url, Path(tmp), cancel, False, inspect=True)


def from_page(url, folder, cancel, audio_only, size=None, inspect=False):
    selector = 'ba/b' if audio_only else 'bv*+ba/b'
    if size and not audio_only:
        width, height = size
        match = f'[width={width:d}][height={height:d}]'
        selector = f'bv{match}+ba/b{match}/bv{match}'
    ffmpeg, env = engine._tool('ffmpeg')
    # Isolate the bundled wheel from user installations, plugins and config.
    command = [
        sys.executable, '-I', '-c',
        'import sys; sys.path.insert(0, sys.argv.pop(1)); import yt_dlp; yt_dlp.main()',
        str(EXTRACTOR), '--ignore-config', '--no-plugin-dirs', '--no-cache-dir',
        '--no-playlist', '--playlist-items', '1', '--no-progress',
        '--socket-timeout', '20', '--retries', '2', '--ffmpeg-location', ffmpeg,
    ]
    if inspect:
        command += ['--simulate', '--print-to-file',
                    '%(formats.:.{width,height,vcodec,has_drm})j', 'sizes.json']
    else:
        command += ['--no-simulate', '-f', selector, '-o', 'video.%(ext)s']
    command += ['--', url]
    with (folder / 'errors.log').open('wb') as errors, subprocess.Popen(
            command, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=errors, start_new_session=os.name != 'nt',
            **platform_compat.subprocess_kwargs()) as process:
        while process.poll() is None:
            if cancel.wait(.2):
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/T', '/F', '/PID', str(process.pid)],
                                   **platform_compat.subprocess_kwargs())
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                return
    if inspect and not process.returncode:
        output = folder / 'sizes.json'
        if not output.exists():
            return []
        return video_sizes(json.loads(output.read_text(encoding='utf8').splitlines()[0]))
    files = [p for p in folder.glob('video.*') if p.suffix.lower() in (VIDEO | AUDIO) and p.is_file()]
    if process.returncode or len(files) != 1:
        error = (folder / 'errors.log').read_text(errors='replace').lower()
        if 'requested format is not available' in error:
            raise ValueError('This resolution is unavailable. Check again or choose Best available.')
        if 'login' in error or 'sign in' in error:
            raise ValueError('This site requires sign-in. Try a public media link.')
        if 'unsupported url' in error:
            raise ValueError('This page is unsupported. Try a direct video or audio link.')
        raise ValueError('No playable media found. Check the link, connection and public access.')
    return files[0]


def media_name(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None:
        raise ValueError('Enter an HTTP or HTTPS video link without embedded credentials.')
    return Path(unquote(parsed.path))


def download(url, destination, cancel, audio_only=False, size=None):
    name = media_name(url)
    stem = re.sub(r'[^\w -]', '_', name.stem)[:70].strip() or 'video'
    destination = Path(destination).resolve()
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        folder = Path(tmp)
        if name.suffix.lower() in (VIDEO | AUDIO):
            source = folder / ('video' + name.suffix.lower())
            with urlopen(Request(url, headers={'User-Agent': 'ClipCanvas'}), timeout=15) as response:
                with source.open('wb') as output:
                    while chunk := response.read1(256 * 1024):
                        if cancel.is_set():
                            return
                        output.write(chunk)
                    if response.length:
                        raise ValueError('Download interrupted. Please try again.')
        else:
            source = from_page(url, folder, cancel, audio_only, size)
        if cancel.is_set():
            return
        info = engine.probe(source)
        if info['duration'] < .04 or not (info['has_video'] or info['has_audio']):
            raise ValueError('The download contains no usable media.')
        if audio_only and not info['has_audio']:
            raise ValueError('This video has no audio track.')
        if audio_only and info['has_video']:
            audio = folder / 'sound.m4a'
            engine._execute(['-nostdin', '-v', 'error', '-i', str(source), '-map', '0:a:0',
                             '-vn', '-c:a', 'aac', '-b:a', '192k', str(audio)],
                            info['duration'], None, cancel, folder / 'audio.log')
            source = audio
        if cancel.is_set():
            return
        # Reserve a unique name even when another download finishes concurrently.
        fd, path = tempfile.mkstemp(prefix=stem + '-', suffix=source.suffix, dir=destination)
        os.close(fd)
        try:
            source.replace(path)
        except OSError:
            Path(path).unlink(missing_ok=True)
            raise
        return path
