"""Licensed Malayalam fonts shared by preview, font pickers and export."""
import contextlib
import ctypes
from functools import lru_cache
import os
from pathlib import Path
import sys

from . import platform_compat


MALAYALAM_FONTS = (
    ('Noto Sans Malayalam', 'Noto Sans Malayalam · everyday captions'),
    ('Manjari', 'Manjari · soft, rounded text'),
    ('Anek Malayalam', 'Anek Malayalam · bold captions and titles'),
)
MALAYALAM_SAMPLE = 'മലയാളം അടിക്കുറിപ്പുകൾ'


def has_malayalam(text):
    return any('\u0d00' <= char <= '\u0d7f' for char in text)


def _load_win_fontconfig():
    """Locate and load libfontconfig-1.dll on Windows across bundled/MSYS2 paths."""
    with contextlib.ExitStack() as stack:
        add_dll_dir = getattr(os, 'add_dll_directory', None)
        for folder in platform_compat.bundled_bin_dirs():
            candidate = folder / 'libfontconfig-1.dll'
            if candidate.is_file():
                if add_dll_dir is not None:
                    try:
                        stack.enter_context(add_dll_dir(str(folder)))
                    except OSError:
                        pass
                return ctypes.CDLL(str(candidate), winmode=0)
        return ctypes.CDLL('libfontconfig-1.dll', winmode=0)


@lru_cache(maxsize=1)
def register():
    """Add app fonts to the active font backend without installing into system folders."""
    files = sorted((Path(__file__).resolve().parent/'fonts').glob('*/*.ttf'))
    if sys.platform == 'win32':
        if not files:
            raise RuntimeError('Bundled Malayalam fonts are missing. Reinstall ClipCanvas.')
        gdi32 = ctypes.windll.gdi32
        gdi32.AddFontResourceExW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p)
        gdi32.AddFontResourceExW.restype = ctypes.c_int
        for path in files:
            if not gdi32.AddFontResourceExW(str(path), 0x10, None):
                raise RuntimeError(f'Could not load bundled font {path.name}.')
        try:
            library = _load_win_fontconfig()
            library.FcConfigGetCurrent.restype = ctypes.c_void_p
            library.FcConfigAppFontAddFile.argtypes = (ctypes.c_void_p, ctypes.c_char_p)
            library.FcConfigAppFontAddFile.restype = ctypes.c_int
            library.FcConfigBuildFonts.argtypes = (ctypes.c_void_p,)
            library.FcConfigBuildFonts.restype = ctypes.c_int
            config = library.FcConfigGetCurrent()
            if config:
                for path in files:
                    library.FcConfigAppFontAddFile(config, str(path).encode('utf-8'))
                library.FcConfigBuildFonts(config)
        except OSError:
            pass
        import gi
        gi.require_version('PangoCairo', '1.0')
        from gi.repository import PangoCairo
        font_map = PangoCairo.FontMap.get_default()
        if hasattr(font_map, 'add_font_file'):
            for path in files:
                try:
                    font_map.add_font_file(str(path))
                except Exception:
                    pass
        font_map.changed()
        return True
    if not sys.platform.startswith('linux'):
        return False
    library = ctypes.CDLL('libfontconfig.so.1')
    library.FcConfigGetCurrent.restype = ctypes.c_void_p
    library.FcConfigAppFontAddFile.argtypes = (ctypes.c_void_p, ctypes.c_char_p)
    library.FcConfigAppFontAddFile.restype = ctypes.c_int
    library.FcConfigBuildFonts.argtypes = (ctypes.c_void_p,)
    library.FcConfigBuildFonts.restype = ctypes.c_int
    config = library.FcConfigGetCurrent()
    if not config or not files:
        raise RuntimeError('Bundled Malayalam fonts are missing. Reinstall ClipCanvas.')
    for path in files:
        if not library.FcConfigAppFontAddFile(config, bytes(path)):
            raise RuntimeError(f'Could not load bundled font {path.name}.')
    if not library.FcConfigBuildFonts(config):
        raise RuntimeError('Could not prepare bundled Malayalam fonts.')
    import gi
    gi.require_version('PangoCairo', '1.0')
    from gi.repository import PangoCairo
    PangoCairo.FontMap.get_default().changed()
    return True
