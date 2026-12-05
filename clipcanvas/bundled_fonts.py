"""Licensed Malayalam fonts shared by preview, font pickers and export."""
import ctypes
from functools import lru_cache
from pathlib import Path
import sys


MALAYALAM_FONTS = (
    ('Noto Sans Malayalam', 'Noto Sans Malayalam · everyday captions'),
    ('Manjari', 'Manjari · soft, rounded text'),
    ('Anek Malayalam', 'Anek Malayalam · bold captions and titles'),
)
MALAYALAM_SAMPLE = 'മലയാളം അടിക്കുറിപ്പുകൾ'


def has_malayalam(text):
    return any('\u0d00' <= char <= '\u0d7f' for char in text)


@lru_cache(maxsize=1)
def register():
    """Add app fonts to the active font backend without installing into system folders."""
    files = sorted((Path(__file__).parent/'fonts').glob('*/*.ttf'))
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
            library = ctypes.CDLL('libfontconfig-1.dll')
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
        from gi.repository import PangoCairo
        PangoCairo.FontMap.get_default().changed()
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
    from gi.repository import PangoCairo
    PangoCairo.FontMap.get_default().changed()
    return True
