"""Cross-platform path, process, URI, and desktop integration helpers."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import unquote, urlparse


def is_windows() -> bool:
    """Return True when running on Windows."""
    return os.name == 'nt'


def config_dir() -> Path:
    """Return the per-user configuration directory for ClipCanvas."""
    if is_windows():
        base = os.environ.get('APPDATA') or os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Roaming')
        return Path(base) / 'ClipCanvas'
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(base) / 'clipcanvas'


def cache_dir() -> Path:
    """Return the per-user disposable cache directory for ClipCanvas."""
    if is_windows():
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
        return Path(base) / 'ClipCanvas' / 'cache'
    base = os.environ.get('XDG_CACHE_HOME') or str(Path.home() / '.cache')
    return Path(base) / 'clipcanvas'


def data_dir() -> Path:
    """Return the per-user persistent application data directory for ClipCanvas."""
    if is_windows():
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
        return Path(base) / 'ClipCanvas' / 'data'
    base = os.environ.get('XDG_DATA_HOME') or str(Path.home() / '.local' / 'share')
    return Path(base) / 'clipcanvas'


def state_dir() -> Path:
    """Return the per-user state directory for ClipCanvas."""
    if is_windows():
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
        return Path(base) / 'ClipCanvas'
    base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return Path(base) / 'clipcanvas'


def subprocess_kwargs(*, background: bool = False) -> dict:
    """Return platform-specific subprocess creation keyword arguments.

    On Windows, suppresses console popups with ``CREATE_NO_WINDOW`` and lowers
    priority for background tasks with ``BELOW_NORMAL_PRIORITY_CLASS``.
    """
    if not is_windows():
        return {}
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    if background:
        flags |= getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0x00004000)
    return {'creationflags': flags}


def bundled_bin_dirs() -> list[Path]:
    """Return existing bundled binary directories beside the launcher or package."""
    candidates: list[Path] = []
    env_bin = os.environ.get('CLIPCANVAS_BIN_DIR')
    if env_bin:
        candidates.append(Path(env_bin))
    exe_dir = Path(sys.executable).resolve().parent
    candidates.append(exe_dir)
    candidates.append(exe_dir / 'ffmpeg')
    repo_or_bundle = Path(__file__).resolve().parent.parent
    candidates.append(repo_or_bundle / 'bin')
    candidates.append(repo_or_bundle / 'bin' / 'ffmpeg')
    seen: set[str] = set()
    existing: list[Path] = []
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_dir():
            existing.append(candidate)
    return existing


def uri_to_path(uri: str, *, windows: bool | None = None) -> str | None:
    """Convert a ``file://`` URI into a native filesystem path, or ``None``."""
    parsed = urlparse(uri)
    if parsed.scheme.lower() != 'file':
        return None
    win = is_windows() if windows is None else bool(windows)
    raw = unquote(parsed.path)
    if win:
        if parsed.netloc and parsed.netloc.lower() != 'localhost':
            return '\\\\' + parsed.netloc + raw.replace('/', '\\')
        if len(raw) >= 3 and raw[0] == '/' and raw[2] == ':':
            raw = raw[1:]
        raw = raw.replace('/', '\\')
        return raw or None
    return raw or None


def open_path(path: str | Path, window=None) -> None:
    """Open a file or folder in the desktop's default handler."""
    target = Path(path)
    if is_windows():
        os.startfile(str(target))
        return
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    from gi.repository import Gdk, Gtk
    Gtk.show_uri_on_window(window, target.as_uri(), Gdk.CURRENT_TIME)


def configure_windows_desktop() -> None:
    """Apply Windows taskbar identity and dark-mode preference when on Windows."""
    if not is_windows():
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('io.clipcanvas.ClipCanvas')
    except Exception:
        pass
    try:
        import winreg
        key_path = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, 'AppsUseLightTheme')
        if value == 0:
            import gi
            gi.require_version('Gtk', '3.0')
            from gi.repository import Gtk
            settings = Gtk.Settings.get_default()
            if settings is not None:
                settings.set_property('gtk-application-prefer-dark-theme', True)
    except Exception:
        pass


_gst_configured = False
_WINDOWS_HW_DECODER_PLUGINS = frozenset({
    'd3d11', 'd3d12', 'mediafoundation', 'nvcodec', 'qsv', 'amfcodec',
})


def windows_has_audio_output() -> bool:
    """Return True when Windows reports at least one audio playback endpoint."""
    if not is_windows():
        return True
    try:
        return int(ctypes.windll.winmm.waveOutGetNumDevs()) > 0
    except Exception:
        return True


def configure_gstreamer() -> None:
    """Initialize GStreamer and disable unstable Windows GPU hardware decoders.

    ClipCanvas's preview and scrubber pipelines read CPU-memory RGB/I420 frames
    via ``appsink``. On Windows systems with MSYS2 or system GStreamer plugins,
    higher-rank D3D11/D3D12/MediaFoundation/NVDEC decoders can be autoplugged by
    ``playbin``/``decodebin`` and fail preroll on headless VMs, Basic Render
    Driver adapters, or 4:4:4/lossless H.264 streams where ``avdec_*`` succeeds.
    """
    global _gst_configured
    import gi
    gi.require_version('Gst', '1.0')
    from gi.repository import Gst
    Gst.init(None)
    if _gst_configured:
        return
    _gst_configured = True
    if not is_windows():
        return
    registry = Gst.Registry.get()
    for plugin_name in _WINDOWS_HW_DECODER_PLUGINS:
        for feature in registry.get_feature_list_by_plugin(plugin_name):
            if isinstance(feature, Gst.ElementFactory):
                klass = feature.get_metadata('klass') or ''
                if 'Decoder' in klass:
                    feature.set_rank(Gst.Rank.NONE)


def app_icon_path() -> Path | None:
    """Locate the bundled SVG application icon if present."""
    root = Path(__file__).resolve().parent.parent
    candidates = (
        root / 'packaging' / 'clipcanvas.svg',
        root / 'share' / 'icons' / 'hicolor' / 'scalable' / 'apps' / 'clipcanvas.svg',
        Path('/usr/share/icons/hicolor/scalable/apps/clipcanvas.svg'),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None
