"""Disposable, bounded video proxies for Auto/HD/Fast preview; originals supply sound."""
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
import threading
import time

from . import platform_compat


MAX_BYTES = 4 * 1024 * 1024 * 1024
MAX_FILES = 128
MIN_FREE_BYTES = 256 * 1024 * 1024
RECIPE_TAG = 'h264-crf18-gop05-v2'

_HIGH_BIT_DEPTH_RE = re.compile(r'(?:p|gray|rgb|bgr|xyz|ya|p0)(?:10|12|14|16|48|64)|f32')
_UNSUPPORTED_TRANSFERS = frozenset({'smpte2084', 'arib-std-b67', 'smpte428', 'linear', 'log', 'log_sqrt'})
_UNSUPPORTED_PRIMARIES = frozenset({'bt2020'})
_UNSUPPORTED_SPACES = frozenset({'bt2020nc', 'bt2020c', 'ictcp'})
_HIGH_COST_CODECS = frozenset({'hevc', 'h265', 'av1', 'vp9'})
_KNOWN_SDR_PRIMARIES = frozenset({'bt709', 'bt470bg', 'smpte170m', 'smpte240m', 'bt470m'})
_KNOWN_SDR_SPACES = frozenset({'bt709', 'bt470bg', 'smpte170m', 'smpte240m', 'fcc'})
_KNOWN_SDR_TRANSFERS = frozenset({'bt709', 'gamma22', 'gamma28', 'smpte170m', 'smpte240m',
                                  'iec61966-2-1', 'bt470m', 'bt470bg'})

_lock = threading.Lock()
_failed_lock = threading.Lock()
_failed_keys = {}


def directory():
    return platform_compat.cache_dir() / 'preview-video-v1'


def _fingerprint(path, edge, stat=None):
    source = Path(path).resolve()
    info = stat if stat is not None else source.stat()
    payload = [str(source), info.st_size, info.st_mtime_ns, int(edge), RECIPE_TAG]
    return source, info, hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def _target(path, edge, stat=None):
    _, _, key = _fingerprint(path, edge, stat=stat)
    return directory() / (key + '.mp4')


def is_proxy_eligible(metadata):
    """Return ``(eligible, reason)`` for safe, timing- and color-accurate proxying."""
    if not isinstance(metadata, dict) or not metadata.get('has_video'):
        return False, 'no-video'
    width = float(metadata.get('width') or 0)
    height = float(metadata.get('height') or 0)
    fps = float(metadata.get('fps') or 0)
    duration = float(metadata.get('duration') or 0)
    if width <= 0 or height <= 0 or fps <= 0 or duration <= 0:
        return False, 'invalid-media'
    pix_fmt = str(metadata.get('pix_fmt') or '').lower()
    if pix_fmt and _HIGH_BIT_DEPTH_RE.search(pix_fmt):
        return False, 'high-bit-depth'
    transfer = str(metadata.get('color_transfer') or '').lower()
    if transfer in _UNSUPPORTED_TRANSFERS:
        return False, 'hdr-transfer'
    primaries = str(metadata.get('color_primaries') or '').lower()
    space = str(metadata.get('color_space') or '').lower()
    if primaries in _UNSUPPORTED_PRIMARIES or space in _UNSUPPORTED_SPACES:
        return False, 'wide-gamut'
    r_fps = float(metadata.get('r_frame_rate') or 0)
    if r_fps > 0:
        if r_fps > 240.0 or abs(r_fps - fps) / max(r_fps, fps) > 0.05:
            return False, 'variable-frame-rate'
    start_time = float(metadata.get('video_start_time') or 0.0)
    if not math.isfinite(start_time) or abs(start_time) > 0.025:
        return False, 'nonzero-start-time'
    return True, 'eligible'


def needs_proxy(metadata):
    """Return ``(heavy, reason)`` indicating whether Auto mode should build a proxy."""
    eligible, reason = is_proxy_eligible(metadata)
    if not eligible:
        return False, reason
    sar = float(metadata.get('sample_aspect_ratio') or 1.0)
    display_w = max(2, round(float(metadata['width']) * sar))
    display_h = max(2, round(float(metadata['height'])))
    longest = max(display_w, display_h)
    fps = float(metadata.get('fps') or 0.0)
    bit_rate = int(metadata.get('bit_rate') or 0)
    codec = str(metadata.get('video_codec') or '').lower()
    if longest > 1920:
        return True, 'high-resolution'
    if display_w * display_h * fps > 1920 * 1080 * 35:
        return True, 'high-frame-rate'
    if bit_rate > 35_000_000:
        return True, 'high-bitrate'
    if codec in _HIGH_COST_CODECS and longest >= 1920:
        return True, 'high-cost-codec'
    return False, 'light-media'


def target_edge(metadata, cpu_count=None):
    """Choose proxy longest edge for heavy media; return 0 for light or ineligible clips."""
    heavy, _ = needs_proxy(metadata)
    if not heavy:
        return 0
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    fps = float(metadata.get('fps') or 0.0)
    if fps >= 48.0 and cpus <= 4:
        return 640
    return 1280


def normalize_quality(quality):
    """Normalize UI/API preview quality to ``'auto'`` or a non-negative integer edge."""
    if isinstance(quality, str):
        text = quality.strip().lower()
        if text == 'auto':
            return 'auto'
        return max(0, int(text))
    return max(0, int(quality or 0))


class ProxyPolicy:
    """Per-playback proxy resolution rules decoupled from the stable output canvas size."""

    def __init__(self, mode, output_edge, *, auto_enabled=True, cpu_count=None):
        self.mode = mode
        self.output_edge = int(output_edge)
        self.auto_enabled = bool(auto_enabled)
        self.cpu_count = cpu_count
        self._meta_cache = {}

    def _metadata(self, path):
        if path not in self._meta_cache:
            from . import engine
            try:
                self._meta_cache[path] = engine.probe(path)
            except (OSError, engine.RenderError):
                self._meta_cache[path] = None
        return self._meta_cache[path]

    def classify_clip(self, clip, metadata=None):
        from . import model, watermark
        if model.is_still(clip):
            return 0, 'still'
        if watermark.active(clip):
            return 0, 'watermark-patched'
        meta = metadata if metadata is not None else self._metadata(clip['path'])
        if meta is None:
            return 0, 'unreadable'
        if self.mode == 'auto':
            if not self.auto_enabled:
                return 0, 'auto-disabled'
            heavy, reason = needs_proxy(meta)
            if not heavy:
                return 0, reason
            return target_edge(meta, cpu_count=self.cpu_count), reason
        if not self.output_edge:
            return 0, 'full-resolution'
        eligible, reason = is_proxy_eligible(meta)
        if not eligible:
            return 0, reason
        return self.output_edge, 'explicit-preview'

    def edge_for_clip(self, clip, metadata=None):
        return self.classify_clip(clip, metadata=metadata)[0]


def resolve_playback_profile(project, start, quality, *, rows=None, auto_enabled=True, cpu_count=None):
    """Resolve one stable output edge and per-clip proxy policy for a playback generation.

    In ``'auto'`` mode, the output canvas size is derived solely from the clip(s)
    active at ``start`` so distant heavy clips never shrink a light opening, while
    individual heavy clips later in the same session still lease their proxies.
    """
    mode = normalize_quality(quality)
    if mode != 'auto':
        return mode, ProxyPolicy(mode, mode, auto_enabled=auto_enabled, cpu_count=cpu_count)
    policy = ProxyPolicy('auto', 0, auto_enabled=auto_enabled, cpu_count=cpu_count)
    clips = project.get('clips') or []
    if not auto_enabled or not clips:
        return 0, policy
    from . import model
    timeline_rows = rows if rows is not None else model.timeline(project)
    if not timeline_rows:
        return 0, policy
    total = timeline_rows[-1]['start'] + timeline_rows[-1]['duration']
    at = max(0.0, min(float(start), max(0.0, total - 1e-6)))
    active_clips = [
        clip for clip, row in zip(clips, timeline_rows)
        if row['start'] <= at < row['start'] + row['duration']
    ]
    if not active_clips:
        active_clips = [clips[-1]]
    edges = [policy.edge_for_clip(clip) for clip in active_clips]
    nonzero = [edge for edge in edges if edge > 0]
    output_edge = min(nonzero) if nonzero else 0
    policy.output_edge = output_edge
    return output_edge, policy


def available(path, edge):
    """Never start background work from a scrub request."""
    if not edge or edge == 'auto':
        return None
    try:
        target = _target(path, edge)
        return str(target) if target.is_file() else None
    except OSError:
        return None


def lease_available(path, edge, scratch):
    target = available(path, edge)
    if target is None:
        return None
    lease = Path(scratch) / ('proxy-' + Path(target).name)
    try:
        if not lease.exists():
            if os.name == 'nt':
                shutil.copyfile(target, lease)
            else:
                try:
                    os.link(target, lease)
                except OSError:
                    shutil.copyfile(target, lease)
        # Playback leases hits without calling prepare(). Retain LRU
        # recency, but keep a valid lease even if concurrent eviction won.
        try:
            os.utime(target, None)
        except OSError:
            pass
        return str(lease)
    except OSError:
        return None


def _check(cancel):
    if cancel is not None and cancel.is_set():
        from .engine import RenderCancelled
        raise RenderCancelled('Preview cancelled.')


def _evict(root, keep):
    entries = []
    for path in root.glob('*.mp4'):
        try:
            st = path.stat()
            entries.append((st.st_mtime_ns, st.st_size, path))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0], reverse=True)
    size = 0
    for index, (_, file_size, path) in enumerate(entries):
        size += file_size
        if path != keep and (index >= MAX_FILES or size > MAX_BYTES):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def failed_reason(path, edge):
    if not edge or edge == 'auto':
        return None
    try:
        _, _, key = _fingerprint(path, edge)
    except OSError:
        return None
    with _failed_lock:
        return _failed_keys.get(key)


def _record_failure(key, reason):
    with _failed_lock:
        _failed_keys[key] = str(reason)


def cache_stats():
    """Inspect published proxies and in-flight staging directories separately."""
    root = directory()
    published_files = 0
    published_bytes = 0
    building_bytes = 0
    if root.is_dir():
        for entry in root.iterdir():
            try:
                if entry.is_file() and entry.suffix == '.mp4':
                    published_files += 1
                    published_bytes += entry.stat().st_size
                elif entry.is_dir() and entry.name.startswith('.building-'):
                    for child in entry.rglob('*'):
                        if child.is_file():
                            building_bytes += child.stat().st_size
            except OSError:
                continue
    return {
        'files': published_files,
        'bytes': published_bytes,
        'building_bytes': building_bytes,
        'max_bytes': MAX_BYTES,
        'max_files': MAX_FILES,
        'directory': str(root),
    }


def clear_cache():
    """Remove published cached proxies without disturbing active staging dirs or leases."""
    root = directory()
    removed_files = 0
    removed_bytes = 0
    if root.is_dir():
        for entry in list(root.glob('*.mp4')):
            try:
                size = entry.stat().st_size
                entry.unlink(missing_ok=True)
                removed_files += 1
                removed_bytes += size
            except OSError:
                continue
    with _failed_lock:
        _failed_keys.clear()
    return {'removed_files': removed_files, 'removed_bytes': removed_bytes}


def prepare(path, edge, scratch=None, cancel=None, status=None, *,
            background=False, progress_callback=None, on_process=None):
    """Build once, then optionally lease an immutable file into the active stream workspace.

    A lease survives eviction or source changes during another preview. A cancelled
    or failed build never becomes a cache hit. Video-only proxies cannot alter the
    soundtrack, project paths, saved edits, or exported media.
    """
    from . import engine
    if not edge or edge == 'auto':
        return None
    edge = int(edge)
    _check(cancel)
    metadata = engine.probe(path)
    eligible, _ = is_proxy_eligible(metadata)
    if not eligible:
        return None
    if max(metadata['width'] * metadata.get('sample_aspect_ratio', 1), metadata['height']) <= edge:
        return None
    while not _lock.acquire(timeout=.05):
        _check(cancel)
    try:
        _check(cancel)
        source, initial_stat, fp_key = _fingerprint(path, edge)
        if background:
            with _failed_lock:
                if fp_key in _failed_keys:
                    return None
        target = directory() / (fp_key + '.mp4')
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file():
            try:
                usage = shutil.disk_usage(target.parent)
                if usage.free < MIN_FREE_BYTES:
                    _record_failure(fp_key, 'insufficient-disk-space')
                    raise OSError(errno.ENOSPC, 'Insufficient free disk space for preview proxies.')
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise
            title = 'Preparing ' + ('Fast' if edge <= 640 else 'HD') + ' preview · ' + source.name
            if status:
                status(title + '…')
            last_percent = -1

            def progress(fraction, _):
                nonlocal last_percent
                clamped = max(0.0, min(1.0, float(fraction)))
                percent = int(clamped * 100)
                if status and percent != last_percent:
                    status(f'{title} · {percent}%')
                if progress_callback is not None and percent != last_percent:
                    progress_callback(clamped)
                last_percent = percent

            gop = max(1, min(30, math.ceil(metadata['fps'] / 2)))
            # Normalize camera rotation/SAR as the existing renderer does. Keep
            # the source frame timestamps and cadence; only spatial detail is
            # reduced. A half-second keyframe interval makes random seeks and
            # interactive scrubbing fast with minimal size overhead.
            filters = (
                'scale=trunc(iw*sar/2)*2:ih,setsar=1,'
                f'scale={edge}:{edge}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1'
            )
            color_args = ['-color_range', 'tv']
            if metadata.get('color_space') in _KNOWN_SDR_SPACES:
                color_args += ['-colorspace', metadata['color_space']]
            if metadata.get('color_primaries') in _KNOWN_SDR_PRIMARIES:
                color_args += ['-color_primaries', metadata['color_primaries']]
            if metadata.get('color_transfer') in _KNOWN_SDR_TRANSFERS:
                color_args += ['-color_trc', metadata['color_transfer']]
            with tempfile.TemporaryDirectory(prefix='.building-', dir=target.parent) as folder:
                output = Path(folder) / 'video.mp4'
                bg_threads = max(1, min(4, (os.cpu_count() or 1) // 2))
                threads = str(bg_threads if background else max(2, bg_threads))
                arguments = [
                    '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-filter_threads', '1',
                    '-threads', threads, '-i', str(source), '-map', f"0:{metadata['video_index']}",
                    '-an', '-sn', '-dn', '-vf', filters, '-fps_mode', 'passthrough',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '18', '-pix_fmt', 'yuv420p',
                    *color_args,
                    '-g', str(gop), '-keyint_min', str(gop), '-sc_threshold', '0', '-bf', '0',
                    '-threads', threads, '-movflags', '+faststart', '-progress', 'pipe:1', str(output),
                ]
                exec_kwargs = {'background': background}
                if on_process is not None:
                    exec_kwargs['on_process'] = on_process
                try:
                    engine._execute(
                        arguments, metadata['duration'], progress, cancel,
                        Path(folder) / 'ffmpeg.log', **exec_kwargs,
                    )
                except engine.RenderCancelled:
                    raise
                except (OSError, engine.RenderError) as exc:
                    if background:
                        _record_failure(fp_key, str(exc) or 'encode-failed')
                    raise
                _check(cancel)
                if not output.is_file() or not output.stat().st_size:
                    if background:
                        _record_failure(fp_key, 'empty-output')
                    raise engine.RenderError('Could not prepare the lower-resolution video preview.')
                # Revalidate source fingerprint so a source modified mid-encode never publishes stale data.
                try:
                    final_stat = source.stat()
                except OSError:
                    return None
                if (final_stat.st_size, final_stat.st_mtime_ns) != (initial_stat.st_size, initial_stat.st_mtime_ns):
                    return None
                if output.stat().st_size > MAX_BYTES:
                    _record_failure(fp_key, 'oversized')
                    if scratch is not None and not background:
                        lease = Path(scratch) / ('proxy-' + target.name)
                        shutil.move(str(output), lease)
                        return str(lease)
                    return None
                os.replace(output, target)
        try:
            os.utime(target, None)
        except OSError:
            pass
        result = str(target)
        if scratch is not None:
            lease = Path(scratch) / ('proxy-' + target.name)
            if not lease.exists():
                if os.name == 'nt':
                    shutil.copyfile(target, lease)
                else:
                    try:
                        os.link(target, lease)
                    except OSError:
                        shutil.copyfile(target, lease)
            result = str(lease)
        _evict(target.parent, target)
        return result
    finally:
        _lock.release()


class PreviewWarmup:
    """Prepare future-playback proxies without holding up the active stream.

    Retained for standalone non-editor callers (`engine.live_stream` and
    `StreamPlayer(..., warmup=True)`). The editor window owns `ProxyManager`
    instead and passes `warmup=False` to avoid duplicate concurrent encoders.
    """

    def __init__(self, paths, edge, cancel=None):
        self.targets = []
        seen = set()
        for item in paths:
            if isinstance(item, tuple) and len(item) == 2:
                path, item_edge = item
            else:
                path, item_edge = item, edge
            if not item_edge:
                continue
            key = (path, int(item_edge))
            if key not in seen:
                seen.add(key)
                self.targets.append(key)
        self.paths = [path for path, _ in self.targets]
        self.edge = edge
        self.parent_cancel = cancel
        self.cancel = threading.Event()
        self.thread = None

    def is_set(self):
        return self.cancel.is_set() or (self.parent_cancel is not None and self.parent_cancel.is_set())

    def _run(self):
        from . import engine
        with tempfile.TemporaryDirectory(prefix='clipcanvas-preview-warmup-') as scratch:
            for path, edge in self.targets:
                if self.is_set():
                    break
                # Warm hits need no new lease. The active graph already owns
                # any leases it needs, independently of eviction here.
                if available(path, edge):
                    continue
                try:
                    lease = prepare(path, edge, scratch, self, background=True)
                    # This worker never reads the leased picture. Drop it so
                    # cache eviction can reclaim space during long playback.
                    if lease:
                        Path(lease).unlink(missing_ok=True)
                except engine.RenderCancelled:
                    break
                except (OSError, engine.RenderError):
                    # Cache optimization must not turn a playable original
                    # into a preview failure (disk full, unsupported encoder…).
                    continue

    def start(self):
        if self.targets and self.thread is None:
            self.thread = threading.Thread(target=self._run, name='preview-warmup', daemon=True)
            self.thread.start()
        return self

    def stop(self):
        self.cancel.set()
        if self.thread is not None:
            self.thread.join()

    def __enter__(self):
        return self.start()

    def __exit__(self, *args):
        self.stop()


class ProxyManager:
    """Window-scoped background proxy scheduler with playback & export cooperation.

    Owns all background proxy generation for an editor window:
    - Starts on import, project open, relink, and quality change (probing off GTK).
    - Prioritizes timeline clips from playhead forward, then earlier timeline clips,
      then media-library-only assets.
    - Suspends (`SIGSTOP`/`SIGCONT`) the active FFmpeg encoder during live playback
      so cold playback never loses CPU headroom or wastes completed encode work.
    - Cancels and joins active work before final export (`suspend_for_export`),
      and cancels cleanly on user Pause, project switch (`reset`), or window close.
    """

    def __init__(self, on_change=None, *, enabled=True, cpu_count=None):
        self._on_change = on_change
        self._cpu_count = cpu_count
        self._lock = threading.Lock()
        self._wakeup = threading.Condition(self._lock)
        self._generation = 0
        self._enabled = bool(enabled)
        self._user_paused = False
        self._playback_active = False
        self._export_suspended = False
        self._closed = False
        self._planning = False
        self._pending_plan = None
        self._last_request = None
        self._queue = []
        self._active = None
        self._active_cancel = None
        self._active_process = None
        self._suspended_pid = None
        self._statuses = {}
        self._completed = 0
        self._total = 0
        self._thread = threading.Thread(target=self._loop, name='clipcanvas-proxy-manager', daemon=True)
        self._thread.start()

    @staticmethod
    def _resolve(path):
        try:
            return str(Path(path).resolve())
        except OSError:
            return str(path)

    def _emit(self):
        callback = self._on_change
        if callback is None:
            return
        snap = self.snapshot()
        try:
            callback(snap)
        except Exception:
            pass

    def _suspend_process_locked(self):
        proc = self._active_process
        if proc is None or proc.poll() is not None or not hasattr(signal, 'SIGSTOP'):
            return
        if self._suspended_pid == proc.pid:
            return
        try:
            if getattr(proc, '_clipcanvas_group', False):
                os.killpg(proc.pid, signal.SIGSTOP)
            else:
                proc.send_signal(signal.SIGSTOP)
            self._suspended_pid = proc.pid
        except OSError:
            pass

    def _resume_process_locked(self):
        proc = self._active_process
        if proc is None or self._suspended_pid is None or not hasattr(signal, 'SIGCONT'):
            self._suspended_pid = None
            return
        try:
            if getattr(proc, '_clipcanvas_group', False):
                os.killpg(proc.pid, signal.SIGCONT)
            else:
                proc.send_signal(signal.SIGCONT)
        except OSError:
            pass
        self._suspended_pid = None

    def _cancel_active_locked(self):
        self._resume_process_locked()
        if self._active_cancel is not None:
            self._active_cancel.set()

    def _collect_entries(self, project, playhead, preview_mode, metadata_map):
        from . import model, watermark
        clips = project.get('clips') or []
        rows = model.timeline(project) if clips else []
        first_idx = next((i for i, row in enumerate(rows) if row['start'] + row['duration'] > playhead), 0)
        ordered_clips = list(clips[first_idx:]) + list(clips[:first_idx])
        entries = []
        seen = set()
        for clip in ordered_clips:
            if model.is_still(clip):
                continue
            raw_path = clip.get('path')
            if not raw_path:
                continue
            resolved = self._resolve(raw_path)
            if resolved in seen:
                continue
            seen.add(resolved)
            patched = watermark.active(clip)
            entries.append((raw_path, resolved, True, patched))
        for asset in project.get('assets', []):
            if asset.get('kind') != 'video':
                continue
            raw_path = asset.get('path')
            if not raw_path:
                continue
            resolved = self._resolve(raw_path)
            if resolved in seen:
                continue
            seen.add(resolved)
            entries.append((raw_path, resolved, False, False))
        meta_copy = {self._resolve(k): dict(v) for k, v in (metadata_map or {}).items() if isinstance(v, dict)}
        return entries, normalize_quality(preview_mode), meta_copy

    def schedule(self, project, playhead=0.0, *, preview_mode='auto', metadata_map=None):
        """Queue proxy evaluation and background builds without blocking the caller thread."""
        entries, mode, meta_copy = self._collect_entries(project, float(playhead), preview_mode, metadata_map)
        wanted_paths = {resolved for _, resolved, _, patched in entries if not patched}
        with self._lock:
            if self._closed:
                return
            self._last_request = (entries, mode, meta_copy)
            self._pending_plan = (self._generation, entries, mode, meta_copy)
            if self._active is not None:
                active = self._active
                still_present = active['resolved'] in wanted_paths
                mode_mismatch = (
                    (isinstance(mode, int) and mode > 0 and active['edge'] != mode)
                    or (mode == 'auto' and active['explicit'] and not self._enabled)
                )
                if not still_present or mode_mismatch:
                    self._cancel_active_locked()
            self._wakeup.notify_all()

    def prioritize(self, project, playhead=0.0, *, preview_mode='auto', metadata_map=None):
        """Reprioritize pending proxies from the current playhead forward."""
        self.schedule(project, playhead, preview_mode=preview_mode, metadata_map=metadata_map)

    def set_enabled(self, enabled):
        changed = False
        with self._lock:
            enabled = bool(enabled)
            if self._enabled == enabled:
                return
            self._enabled = enabled
            changed = True
            if not enabled:
                self._queue = [item for item in self._queue if item['explicit']]
                if self._active is not None and not self._active['explicit']:
                    self._cancel_active_locked()
            if self._last_request is not None:
                entries, mode, meta_copy = self._last_request
                self._pending_plan = (self._generation, entries, mode, meta_copy)
            self._wakeup.notify_all()
        if changed:
            self._emit()

    def set_playback_active(self, active):
        """Suspend/resume the active FFmpeg encoder during live playback to avoid CPU contention."""
        changed = False
        with self._lock:
            active = bool(active)
            if self._playback_active == active:
                return
            self._playback_active = active
            changed = True
            if active:
                self._suspend_process_locked()
            else:
                self._resume_process_locked()
                self._wakeup.notify_all()
        if changed:
            self._emit()

    def pause(self):
        """User pause: stop scheduling and cleanly cancel the active build."""
        changed = False
        with self._lock:
            if not self._user_paused:
                self._user_paused = True
                self._cancel_active_locked()
                changed = True
                self._wakeup.notify_all()
        if changed:
            self._emit()

    def resume(self):
        """Resume scheduling and restart unfinished proxy builds."""
        changed = False
        with self._lock:
            if self._user_paused:
                self._user_paused = False
                changed = True
                if self._last_request is not None:
                    entries, mode, meta_copy = self._last_request
                    self._pending_plan = (self._generation, entries, mode, meta_copy)
                self._wakeup.notify_all()
        if changed:
            self._emit()

    def suspend_for_export(self, timeout=8.0):
        """Cancel and join any active background build/probe before export begins."""
        deadline = time.monotonic() + float(timeout)
        with self._lock:
            self._export_suspended = True
            self._cancel_active_locked()
            self._wakeup.notify_all()
            while (self._active is not None or self._planning) and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    from . import engine
                    raise engine.RenderError('Background proxy optimization is still stopping. Please try again.')
                self._wakeup.wait(timeout=min(0.05, remaining))
        self._emit()
        return True

    def resume_after_export(self):
        with self._lock:
            if not self._export_suspended:
                return
            self._export_suspended = False
            if self._last_request is not None:
                entries, mode, meta_copy = self._last_request
                self._pending_plan = (self._generation, entries, mode, meta_copy)
            self._wakeup.notify_all()
        self._emit()

    def clear_cache(self):
        """Clear published proxies and refresh per-asset state."""
        result = clear_cache()
        with self._lock:
            for status in self._statuses.values():
                if status.get('state') == 'ready':
                    status['state'] = 'queued' if self._enabled else 'original'
                    status['progress'] = 0.0
            if self._last_request is not None:
                entries, mode, meta_copy = self._last_request
                self._pending_plan = (self._generation, entries, mode, meta_copy)
            self._wakeup.notify_all()
        self._emit()
        return result

    def reset(self):
        """Detach old callbacks immediately and cancel any active build for a project switch."""
        with self._lock:
            self._generation += 1
            self._pending_plan = None
            self._last_request = None
            self._queue.clear()
            self._statuses.clear()
            self._completed = 0
            self._total = 0
            self._cancel_active_locked()
            self._wakeup.notify_all()
        self._emit()

    def close(self, timeout=8.0):
        """Stop worker thread cleanly and reap any active child process."""
        with self._lock:
            self._generation += 1
            self._closed = True
            self._pending_plan = None
            self._queue.clear()
            self._cancel_active_locked()
            self._wakeup.notify_all()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)

    def status_for(self, path):
        resolved = self._resolve(path)
        with self._lock:
            info = self._statuses.get(resolved)
            return dict(info) if info is not None else None

    def snapshot(self):
        stats = cache_stats()
        with self._lock:
            active = dict(self._active) if self._active is not None else None
            queued = len(self._queue)
            completed = self._completed
            total = self._total
            remaining = queued + (1 if active is not None else 0)
            if total < completed + remaining:
                total = completed + remaining
            return {
                'generation': self._generation,
                'enabled': self._enabled,
                'paused': self._user_paused,
                'playback_paused': self._playback_active,
                'export_suspended': self._export_suspended,
                'active': active,
                'queued': queued,
                'completed': completed,
                'total': total,
                'statuses': {k: dict(v) for k, v in self._statuses.items()},
                'cache_bytes': stats['bytes'],
                'cache_files': stats['files'],
                'building_bytes': stats['building_bytes'],
            }

    def _apply_plan(self, plan):
        from . import engine
        plan_gen, entries, mode, meta_map = plan
        new_queue = []
        new_statuses = {}
        ready_count = 0
        with self._lock:
            enabled = self._enabled
            active_key = (self._active['resolved'], self._active['edge']) if self._active else None
            if plan_gen != self._generation or self._closed or self._export_suspended:
                return
        for raw_path, resolved, on_timeline, patched in entries:
            with self._lock:
                if plan_gen != self._generation or self._closed or self._export_suspended:
                    return
            if patched:
                new_statuses[resolved] = {'state': 'original', 'edge': 0, 'progress': 0.0, 'reason': 'watermark-patched'}
                continue
            metadata = meta_map.get(resolved)
            if metadata is None:
                try:
                    metadata = engine.probe(raw_path)
                except (OSError, engine.RenderError):
                    new_statuses[resolved] = {'state': 'original', 'edge': 0, 'progress': 0.0, 'reason': 'unreadable'}
                    continue
            explicit = isinstance(mode, int) and mode > 0 and on_timeline
            if explicit:
                eligible, reason = is_proxy_eligible(metadata)
                edge = mode if eligible else 0
            elif enabled:
                heavy, reason = needs_proxy(metadata)
                edge = target_edge(metadata, cpu_count=self._cpu_count) if heavy else 0
            else:
                heavy, reason = needs_proxy(metadata)
                edge = 0
                if heavy:
                    reason = 'auto-disabled'
            if not edge:
                new_statuses[resolved] = {'state': 'original', 'edge': 0, 'progress': 0.0, 'reason': reason}
                continue
            # Never build proxies larger than the source itself.
            if max(metadata['width'] * metadata.get('sample_aspect_ratio', 1), metadata['height']) <= edge:
                new_statuses[resolved] = {'state': 'original', 'edge': 0, 'progress': 0.0, 'reason': 'source-smaller'}
                continue
            if available(raw_path, edge):
                ready_count += 1
                new_statuses[resolved] = {'state': 'ready', 'edge': edge, 'progress': 1.0, 'reason': reason}
                continue
            fail = failed_reason(raw_path, edge)
            if fail:
                new_statuses[resolved] = {'state': 'failed', 'edge': edge, 'progress': 0.0, 'reason': fail}
                continue
            task = {
                'path': raw_path,
                'resolved': resolved,
                'name': Path(raw_path).name,
                'edge': int(edge),
                'reason': reason,
                'explicit': explicit,
                'progress': 0.0,
            }
            if active_key == (resolved, int(edge)):
                new_statuses[resolved] = {
                    'state': 'building', 'edge': int(edge),
                    'progress': self._active['progress'] if self._active else 0.0,
                    'reason': reason,
                }
            else:
                new_queue.append(task)
                new_statuses[resolved] = {'state': 'queued', 'edge': int(edge), 'progress': 0.0, 'reason': reason}

        with self._lock:
            if plan_gen != self._generation or self._closed:
                return
            self._queue = new_queue
            self._statuses = new_statuses
            self._completed = ready_count
            active_in_plan = bool(
                self._active and self._statuses.get(self._active['resolved'], {}).get('state') == 'building'
            )
            if self._active is not None and not active_in_plan:
                self._cancel_active_locked()
            self._total = ready_count + len(new_queue) + (1 if active_in_plan else 0)
        self._emit()

    def _loop(self):
        from . import engine
        while True:
            plan = None
            task = None
            gen = 0
            cancel = None
            with self._lock:
                while True:
                    if self._closed:
                        return
                    if self._pending_plan is not None and not self._export_suspended:
                        plan, self._pending_plan = self._pending_plan, None
                        self._planning = True
                        break
                    if (self._queue and not self._user_paused and not self._playback_active
                            and not self._export_suspended):
                        task = self._queue.pop(0)
                        gen = self._generation
                        cancel = threading.Event()
                        self._active = dict(task)
                        self._active_cancel = cancel
                        self._statuses[task['resolved']] = {
                            'state': 'building', 'edge': task['edge'],
                            'progress': 0.0, 'reason': task['reason'],
                        }
                        break
                    self._wakeup.wait(timeout=0.2)

            if plan is not None:
                try:
                    self._apply_plan(plan)
                finally:
                    with self._lock:
                        self._planning = False
                        self._wakeup.notify_all()
                continue

            self._emit()

            def on_process(proc):
                with self._lock:
                    self._active_process = proc
                    if proc is None:
                        self._suspended_pid = None
                    elif (self._playback_active and not self._user_paused
                          and not self._export_suspended and not self._closed
                          and not cancel.is_set()):
                        self._suspend_process_locked()

            def on_progress(fraction):
                changed = False
                with self._lock:
                    if self._generation == gen and self._active is not None:
                        self._active['progress'] = fraction
                        st = self._statuses.get(task['resolved'])
                        if st is not None:
                            st['progress'] = fraction
                        changed = True
                if changed:
                    self._emit()

            try:
                built = prepare(
                    task['path'], task['edge'], scratch=None, cancel=cancel,
                    background=True, progress_callback=on_progress, on_process=on_process,
                )
                with self._lock:
                    same_gen = (self._generation == gen and not self._closed)
                    if same_gen:
                        if built is not None:
                            self._completed += 1
                            self._statuses[task['resolved']] = {
                                'state': 'ready', 'edge': task['edge'],
                                'progress': 1.0, 'reason': task['reason'],
                            }
                        else:
                            reason = failed_reason(task['path'], task['edge']) or 'skipped'
                            self._statuses[task['resolved']] = {
                                'state': 'failed' if reason != 'skipped' else 'original',
                                'edge': task['edge'], 'progress': 0.0, 'reason': reason,
                            }
            except engine.RenderCancelled:
                with self._lock:
                    same_gen = (self._generation == gen and not self._closed)
                    if same_gen and (self._user_paused or self._export_suspended):
                        # Requeue unfinished build so Resume restarts cleanly from zero.
                        task['progress'] = 0.0
                        if not any(item['resolved'] == task['resolved'] and item['edge'] == task['edge']
                                   for item in self._queue):
                            self._queue.insert(0, task)
                        self._statuses[task['resolved']] = {
                            'state': 'queued', 'edge': task['edge'],
                            'progress': 0.0, 'reason': task['reason'],
                        }
            except (OSError, engine.RenderError) as exc:
                with self._lock:
                    if self._generation == gen and not self._closed:
                        self._statuses[task['resolved']] = {
                            'state': 'failed', 'edge': task['edge'],
                            'progress': 0.0, 'reason': str(exc) or 'encode-failed',
                        }
            finally:
                with self._lock:
                    self._active = None
                    self._active_cancel = None
                    self._active_process = None
                    self._suspended_pid = None
                    self._wakeup.notify_all()
            self._emit()
