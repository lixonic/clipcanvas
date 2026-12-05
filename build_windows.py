#!/usr/bin/env python3
"""Build ClipCanvas's self-contained Windows x64 bundle, portable ZIP, and Inno Setup installer."""
from __future__ import annotations

import argparse
from collections import deque
import hashlib
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

PROJECT = Path(__file__).resolve().parent
from clipcanvas import __version__ as VERSION

NAME = "ClipCanvas"

CORE_GST_PLUGINS = (
    "libgstcoreelements.dll",
    "libgstapp.dll",
    "libgstplayback.dll",
    "libgsttypefindfunctions.dll",
    "libgstmatroska.dll",
    "libgstaudioconvert.dll",
    "libgstaudioresample.dll",
    "libgstvolume.dll",
    "libgstautodetect.dll",
)

EXTRA_GST_PLUGINS = (
    "libgstvideoconvertscale.dll",
    "libgstvideoconvert.dll",
    "libgstvideoscale.dll",
    "libgstwasapi.dll",
    "libgstwasapi2.dll",
    "libgstdirectsound.dll",
    "libgstlibav.dll",
    "libgstwavparse.dll",
    "libgstaudioparsers.dll",
    "libgstmpg123.dll",
    "libgstflac.dll",
    "libgstogg.dll",
    "libgstvorbis.dll",
    "libgstopus.dll",
    "libgstisomp4.dll",
    "libgstvideoparsersbad.dll",
    "libgstrawparse.dll",
    "libgstgio.dll",
    "libgstdebug.dll",
    "libgstaudiorate.dll",
    "libgstvideorate.dll",
    "libgstaudiofx.dll",
    "libgstvideotestsrc.dll",
    "libgstaudiotestsrc.dll",
)

REQUIRED_STDLIB_EXCLUDE = frozenset({"test", "tkinter", "idlelib", "ensurepip", "turtledemo", "__pycache__"})


def build_ico(svg_path: Path, ico_path: Path, sizes: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)) -> Path:
    """Render an SVG icon into a multi-resolution PNG-encoded Windows .ico file."""
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    images: list[tuple[int, bytes]] = []
    for size in sizes:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(svg_path), size, size, True)
        ok, buf = pixbuf.save_to_bufferv("png", [], [])
        if not ok:
            raise RuntimeError(f"Could not encode {size}x{size} icon PNG from {svg_path}")
        images.append((size, bytes(buf)))

    ico_path.parent.mkdir(parents=True, exist_ok=True)
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    directory = bytearray()
    payload = bytearray()
    for size, png_bytes in images:
        dim = 0 if size >= 256 else size
        directory.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        payload.extend(png_bytes)
        offset += len(png_bytes)
    ico_path.write_bytes(header + bytes(directory) + bytes(payload))
    return ico_path


def pe_imports(binary_path: Path) -> set[str]:
    """Read imported DLL names from a PE32 or PE32+ executable/DLL header."""
    data = Path(binary_path).read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        return set()
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset:pe_offset + 4] != b"PE\x00\x00":
        return set()

    num_sections = struct.unpack_from("<H", data, pe_offset + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe_offset + 20)[0]
    opt_off = pe_offset + 24
    if opt_off + opt_size > len(data) or opt_size < 96:
        return set()

    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic == 0x20B:  # PE32+
        num_rva_off, data_dir_off = opt_off + 108, opt_off + 112
    elif magic == 0x10B:  # PE32
        num_rva_off, data_dir_off = opt_off + 92, opt_off + 96
    else:
        return set()

    if num_rva_off + 4 > opt_off + opt_size:
        return set()
    num_rva = struct.unpack_from("<I", data, num_rva_off)[0]
    if num_rva < 2 or data_dir_off + 16 > opt_off + opt_size:
        return set()

    imp_rva, _ = struct.unpack_from("<II", data, data_dir_off + 8)
    if imp_rva == 0:
        return set()

    sec_off = opt_off + opt_size
    sections = []
    for idx in range(num_sections):
        entry = sec_off + idx * 40
        if entry + 40 > len(data):
            break
        v_size, v_addr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, entry + 8)
        sections.append((v_addr, max(v_size, raw_size), raw_size, raw_ptr))

    def rva_to_offset(rva: int) -> int | None:
        if rva == 0:
            return None
        for v_addr, span, raw_size, raw_ptr in sections:
            if raw_size and v_addr <= rva < v_addr + span:
                off = raw_ptr + (rva - v_addr)
                if off < raw_ptr + raw_size and off < len(data):
                    return off
        if sections and rva < min(s[3] for s in sections if s[3]) and rva < len(data):
            return rva
        return None

    imp_off = rva_to_offset(imp_rva)
    if imp_off is None:
        return set()

    imports: set[str] = set()
    cursor = imp_off
    while cursor + 20 <= len(data):
        il_rva, ts, fwd, name_rva, iat_rva = struct.unpack_from("<IIIII", data, cursor)
        if il_rva == 0 and ts == 0 and fwd == 0 and name_rva == 0 and iat_rva == 0:
            break
        name_off = rva_to_offset(name_rva)
        if name_off is not None:
            end = data.find(b"\x00", name_off)
            if end > name_off:
                dll_name = data[name_off:end].decode("ascii", errors="ignore").strip()
                if dll_name:
                    imports.add(dll_name)
        cursor += 20
    return imports


def collect_dlls(roots, mingw_bin: Path) -> list[Path]:
    """Recursively collect MinGW DLL dependencies for binaries in ``roots``."""
    available: dict[str, Path] = {
        path.name.lower(): path
        for path in mingw_bin.iterdir()
        if path.is_file() and path.suffix.lower() == ".dll"
    }
    queue: deque[Path] = deque()
    seen_binaries: set[Path] = set()
    collected: dict[str, Path] = {}

    for root in roots:
        target = Path(root)
        if target.is_file():
            resolved = target.resolve()
            if resolved not in seen_binaries:
                seen_binaries.add(resolved)
                queue.append(resolved)
        elif target.is_dir():
            for path in sorted(target.rglob("*")):
                if path.is_file() and path.suffix.lower() in (".exe", ".dll", ".pyd"):
                    resolved = path.resolve()
                    if resolved not in seen_binaries:
                        seen_binaries.add(resolved)
                        queue.append(resolved)

    while queue:
        binary = queue.popleft()
        for dll_name in pe_imports(binary):
            key = dll_name.lower()
            src = available.get(key)
            if src is None or key in collected:
                continue
            collected[key] = src
            resolved = src.resolve()
            if resolved not in seen_binaries:
                seen_binaries.add(resolved)
                queue.append(resolved)

    return [collected[key] for key in sorted(collected)]


def typelib_dlls(typelib_dir: Path, mingw_bin: Path) -> list[Path]:
    """Return MinGW DLLs referenced by GI typelibs plus core GTK/Fontconfig DLLs."""
    available: dict[str, Path] = {
        path.name.lower(): path
        for path in mingw_bin.iterdir()
        if path.is_file() and path.suffix.lower() == ".dll"
    }
    wanted = {
        "libgtk-3-0.dll",
        "libgdk-3-0.dll",
        "libepoxy-0.dll",
        "libatk-1.0-0.dll",
        "libpangocairo-1.0-0.dll",
        "libpango-1.0-0.dll",
        "libpangowin32-1.0-0.dll",
        "libpangoft2-1.0-0.dll",
        "libgdk_pixbuf-2.0-0.dll",
        "libgstreamer-1.0-0.dll",
        "libgstapp-1.0-0.dll",
        "libgstvideo-1.0-0.dll",
        "libgstaudio-1.0-0.dll",
        "libgstpbutils-1.0-0.dll",
        "libfontconfig-1.dll",
        "libgio-2.0-0.dll",
        "libglib-2.0-0.dll",
        "libgobject-2.0-0.dll",
        "libcairo-2.dll",
        "libcairo-gobject-2.dll",
        "librsvg-2-2.dll",
    }
    if typelib_dir.is_dir():
        for typelib in sorted(typelib_dir.glob("*.typelib")):
            data = typelib.read_bytes()
            for match in re.findall(rb"[A-Za-z0-9_.+-]+\.dll", data):
                wanted.add(match.decode("ascii", errors="ignore").lower())
    return [available[key] for key in sorted(wanted) if key in available]


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def _rewrite_loaders_cache(text: str) -> str:
    """Normalize gdk-pixbuf loaders.cache paths to bundle-relative paths."""
    lines = []
    for line in text.splitlines():
        normalized = line.replace("\\\\", "/").replace("\\", "/")
        match = re.match(r'^"([^"]*?/?)(lib/gdk-pixbuf-2\.0/[^"]+)"$', normalized.strip())
        if match:
            lines.append(f'"{match.group(2)}"')
        else:
            lines.append(line)
    return "\n".join(lines) + "\n"


def _find_iscc() -> Path | None:
    found = shutil.which("iscc") or shutil.which("ISCC.exe")
    if found:
        return Path(found)
    candidates: list[Path] = []
    for env_var in ("ProgramFiles(x86)", "PROGRAMFILES(X86)", "ProgramFiles", "PROGRAMFILES"):
        base = os.environ.get(env_var)
        if base:
            candidates.append(Path(base) / "Inno Setup 6" / "ISCC.exe")
    drive = os.environ.get("SystemDrive", "C:")
    candidates.append(Path(f"{drive}\\Program Files (x86)\\Inno Setup 6\\ISCC.exe"))
    candidates.append(Path(f"{drive}\\Program Files\\Inno Setup 6\\ISCC.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _version_tuple(version_str: str) -> tuple[int, int, int]:
    parts = [int(p) for p in re.findall(r"\d+", version_str)[:3]]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def build_bundle(output: Path) -> Path:
    """Stage a standalone Windows x64 ClipCanvas directory under ``output``."""
    prefix = Path(sys.prefix).resolve()
    mingw_bin = prefix / "bin"
    if not (mingw_bin / "pythonw.exe").is_file() or not (mingw_bin / "ffmpeg.exe").is_file():
        raise SystemExit(
            f"MSYS2 UCRT64 runtime (pythonw.exe and ffmpeg.exe) was not found in {mingw_bin}."
        )

    gcc = shutil.which("gcc")
    windres = shutil.which("windres")
    if not gcc or not windres:
        raise SystemExit("MinGW gcc and windres are required to compile ClipCanvas.exe and _magic_fill.dll.")

    staging = output / f"{NAME}-{VERSION}-windows-x64"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    # 1. Application source & documentation
    for source in sorted((PROJECT / "clipcanvas").rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts or source.suffix in (".pyc", ".so"):
            continue
        _copy_file(source, staging / source.relative_to(PROJECT))
    _copy_file(PROJECT / "tools" / "setup_transcription.py", staging / "tools" / "setup_transcription.py")
    _copy_file(PROJECT / "packaging" / "clipcanvas.svg", staging / "packaging" / "clipcanvas.svg")
    _copy_file(PROJECT / "packaging" / "copyright", staging / "copyright")
    _copy_file(PROJECT / "LICENSE", staging / "LICENSE")
    _copy_file(PROJECT / "README.md", staging / "README.md")

    # 2. Native PatchMatch DLL
    magic_src = PROJECT / "clipcanvas" / "magic_fill.c"
    magic_dll = staging / "clipcanvas" / "_magic_fill.dll"
    subprocess.run(
        [gcc, "-O3", "-ffast-math", "-static-libgcc", "-shared", "-o", str(magic_dll), str(magic_src), "-lm"],
        check=True,
    )

    # 3. Icon & native Win32 GUI launcher (ClipCanvas.exe)
    with tempfile.TemporaryDirectory(prefix="clipcanvas-win-build-") as build_tmp:
        tmp_path = Path(build_tmp)
        ico_path = build_ico(PROJECT / "packaging" / "clipcanvas.svg", tmp_path / "clipcanvas.ico")
        res_obj = tmp_path / "clipcanvas.res"
        maj, min_, pat = _version_tuple(VERSION)
        rc_src = (PROJECT / "packaging" / "windows" / "clipcanvas.rc").read_text(encoding="utf-8")
        rc_file = tmp_path / "clipcanvas.rc"
        rc_file.write_text(
            f"#define CC_VER_MAJOR {maj}\n"
            f"#define CC_VER_MINOR {min_}\n"
            f"#define CC_VER_PATCH {pat}\n"
            f'#define CC_VER_STR "{VERSION}"\n'
            + rc_src,
            encoding="utf-8",
        )
        subprocess.run(
            [
                windres,
                str(rc_file),
                "-I", str(ico_path.parent),
                "-O", "coff",
                "-o", str(res_obj),
            ],
            check=True,
        )
        subprocess.run(
            [
                gcc, "-O2", "-Wall", "-Wextra", "-mwindows", "-municode", "-static-libgcc",
                str(PROJECT / "packaging" / "windows" / "launcher.c"),
                str(res_obj),
                "-o", str(staging / "ClipCanvas.exe"),
                "-lshell32", "-luser32",
            ],
            check=True,
        )

    # 4. Core bin executables
    bin_dst = staging / "bin"
    bin_dst.mkdir(parents=True, exist_ok=True)
    for exe in (
        "pythonw.exe", "python.exe", "ffmpeg.exe", "ffprobe.exe",
        "gdbus.exe", "gspawn-win64-helper.exe", "gspawn-win64-helper-console.exe",
    ):
        src = mingw_bin / exe
        if src.is_file():
            _copy_file(src, bin_dst / exe)

    # 5. Python stdlib + PyGObject (gi) + pycairo (cairo)
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    py_lib_src = prefix / "lib" / py_ver
    py_lib_dst = staging / "lib" / py_ver
    for source in sorted(py_lib_src.rglob("*")):
        rel = source.relative_to(py_lib_src)
        if not rel.parts:
            continue
        if rel.parts[0] in REQUIRED_STDLIB_EXCLUDE or rel.parts[0] == "site-packages":
            continue
        if "__pycache__" in rel.parts or source.suffix == ".pyc":
            continue
        if source.is_file():
            _copy_file(source, py_lib_dst / rel)

    site_src = py_lib_src / "site-packages"
    site_dst = py_lib_dst / "site-packages"
    for pkg_name in ("gi", "cairo"):
        pkg_dir = site_src / pkg_name
        if not pkg_dir.is_dir():
            raise SystemExit(f"Required Python package '{pkg_name}' is missing in {site_src}.")
        for source in sorted(pkg_dir.rglob("*")):
            if source.is_file() and "__pycache__" not in source.parts and source.suffix != ".pyc":
                _copy_file(source, site_dst / source.relative_to(site_src))
    for meta in sorted(site_src.iterdir()):
        low = meta.name.lower()
        if meta.is_dir() and (low.startswith(("pygobject", "pycairo")) and low.endswith((".dist-info", ".egg-info"))):
            for source in sorted(meta.rglob("*")):
                if source.is_file():
                    _copy_file(source, site_dst / source.relative_to(site_src))

    # 6. GI typelibs
    typelib_src = prefix / "lib" / "girepository-1.0"
    typelib_dst = staging / "lib" / "girepository-1.0"
    for typelib in sorted(typelib_src.glob("*.typelib")):
        _copy_file(typelib, typelib_dst / typelib.name)

    # 7. GDK-Pixbuf loaders & bundle-relative loaders.cache
    loaders_src = prefix / "lib" / "gdk-pixbuf-2.0" / "2.10.0" / "loaders"
    loaders_dst = staging / "lib" / "gdk-pixbuf-2.0" / "2.10.0" / "loaders"
    loaders_dst.mkdir(parents=True, exist_ok=True)
    loader_dlls = []
    for dll in sorted(loaders_src.glob("*.dll")):
        dst = loaders_dst / dll.name
        _copy_file(dll, dst)
        loader_dlls.append(dst)
    query_loaders = mingw_bin / "gdk-pixbuf-query-loaders.exe"
    if query_loaders.is_file() and loader_dlls:
        env = os.environ.copy()
        env["PATH"] = f"{mingw_bin};{env.get('PATH', '')}"
        res = subprocess.run(
            [str(query_loaders), *[str(p) for p in loader_dlls]],
            capture_output=True, text=True, check=True, env=env,
        )
        cache_file = staging / "lib" / "gdk-pixbuf-2.0" / "2.10.0" / "loaders.cache"
        cache_file.write_text(_rewrite_loaders_cache(res.stdout), encoding="utf-8")

    # 8. GStreamer plugins & scanner
    gst_src = prefix / "lib" / "gstreamer-1.0"
    gst_dst = staging / "lib" / "gstreamer-1.0"
    gst_dst.mkdir(parents=True, exist_ok=True)
    for plugin in CORE_GST_PLUGINS:
        src = gst_src / plugin
        if not src.is_file():
            raise SystemExit(f"Required GStreamer plugin missing: {src}")
        _copy_file(src, gst_dst / plugin)
    for plugin in EXTRA_GST_PLUGINS:
        src = gst_src / plugin
        if src.is_file():
            _copy_file(src, gst_dst / plugin)
    if not any((gst_dst / name).is_file() for name in ("libgstvideoconvertscale.dll", "libgstvideoconvert.dll")):
        raise SystemExit("GStreamer videoconvert plugin is missing in MSYS2 installation.")
    scanner_src = prefix / "libexec" / "gstreamer-1.0" / "gst-plugin-scanner.exe"
    if scanner_src.is_file():
        _copy_file(scanner_src, staging / "libexec" / "gstreamer-1.0" / "gst-plugin-scanner.exe")

    # 9. GLib schemas, GTK settings, Fontconfig, and Icons
    schemas_src = prefix / "share" / "glib-2.0" / "schemas"
    schemas_dst = staging / "share" / "glib-2.0" / "schemas"
    schemas_dst.mkdir(parents=True, exist_ok=True)
    compiled_schema = schemas_src / "gschemas.compiled"
    if compiled_schema.is_file():
        _copy_file(compiled_schema, schemas_dst / "gschemas.compiled")
    else:
        for xml in sorted(schemas_src.glob("*.xml")):
            _copy_file(xml, schemas_dst / xml.name)
        compiler = mingw_bin / "glib-compile-schemas.exe"
        if compiler.is_file():
            subprocess.run([str(compiler), str(schemas_dst)], check=True)

    settings_text = "[Settings]\ngtk-theme-name=Adwaita\ngtk-icon-theme-name=Adwaita\n"
    for gtk_ini in (
        staging / "etc" / "gtk-3.0" / "settings.ini",
        staging / "share" / "gtk-3.0" / "settings.ini",
    ):
        gtk_ini.parent.mkdir(parents=True, exist_ok=True)
        gtk_ini.write_text(settings_text, encoding="utf-8")

    fonts_etc = prefix / "etc" / "fonts"
    if fonts_etc.is_dir():
        for source in sorted(fonts_etc.rglob("*")):
            if source.is_file():
                _copy_file(source, staging / "etc" / "fonts" / source.relative_to(fonts_etc))

    adwaita_src = prefix / "share" / "icons" / "Adwaita"
    adwaita_dst = staging / "share" / "icons" / "Adwaita"
    if adwaita_src.is_dir():
        for item in ("index.theme", "icon-theme.cache"):
            src = adwaita_src / item
            if src.is_file():
                _copy_file(src, adwaita_dst / item)
        for sub in ("symbolic", "scalable", "16x16", "24x24", "32x32", "48x48", "cursors"):
            subdir = adwaita_src / sub
            if subdir.is_dir():
                for source in sorted(subdir.rglob("*")):
                    if source.is_file():
                        _copy_file(source, adwaita_dst / source.relative_to(adwaita_src))

    hicolor_src = prefix / "share" / "icons" / "hicolor"
    hicolor_dst = staging / "share" / "icons" / "hicolor"
    for item in ("index.theme", "icon-theme.cache"):
        src = hicolor_src / item
        if src.is_file():
            _copy_file(src, hicolor_dst / item)
    _copy_file(PROJECT / "packaging" / "clipcanvas.svg", hicolor_dst / "scalable" / "apps" / "clipcanvas.svg")

    # 10. Recursively trace & copy all required MinGW DLLs (including GI typelib DLLs) into bin/
    extra_typelib_dlls = typelib_dlls(typelib_dst, mingw_bin)
    for dll in extra_typelib_dlls:
        if not (bin_dst / dll.name).is_file():
            _copy_file(dll, bin_dst / dll.name)
    dll_roots = [
        bin_dst,
        py_lib_dst / "lib-dynload",
        site_dst,
        loaders_dst,
        gst_dst,
        magic_dll,
        staging / "libexec",
        *extra_typelib_dlls,
    ]
    for dll in collect_dlls(dll_roots, mingw_bin):
        if not (bin_dst / dll.name).is_file():
            _copy_file(dll, bin_dst / dll.name)

    return staging


def build_zip(staging: Path, output: Path) -> Path:
    """Create a portable ZIP archive from the staged Windows directory."""
    zip_path = output / f"{staging.name}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for source in sorted(staging.rglob("*")):
            if source.is_file():
                archive.write(source, arcname=str(source.relative_to(staging.parent)))
    return zip_path


def build_installer(staging: Path, output: Path) -> Path | None:
    """Compile the Inno Setup Windows installer if ISCC.exe is installed."""
    iscc = _find_iscc()
    if iscc is None:
        return None
    with tempfile.TemporaryDirectory(prefix="clipcanvas-inno-ico-") as tmp:
        ico_path = build_ico(PROJECT / "packaging" / "clipcanvas.svg", Path(tmp) / "clipcanvas.ico")
        subprocess.run(
            [
                str(iscc),
                f"/DMyAppVersion={VERSION}",
                f"/DSourceDir={staging}",
                f"/DOutputDir={output}",
                f"/DIconFile={ico_path}",
                str(PROJECT / "packaging" / "windows" / "clipcanvas.iss"),
            ],
            check=True,
        )
    installer = output / f"{NAME}-{VERSION}-Setup-x64.exe"
    if not installer.is_file():
        raise SystemExit(f"Inno Setup finished without creating {installer}")
    return installer


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=PROJECT / "dist")
    parser.add_argument("--skip-installer", action="store_true", help="Build only the portable folder and ZIP")
    args = parser.parse_args()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)

    staging = build_bundle(output)
    artifacts: list[Path] = [build_zip(staging, output)]
    if not args.skip_installer:
        installer = build_installer(staging, output)
        if installer is not None:
            artifacts.insert(0, installer)
        else:
            print("Note: Inno Setup (ISCC.exe) not found; built portable ZIP only.")

    checksum_path = output / f"{NAME}-{VERSION}-windows-SHA256SUMS.txt"
    checksum_path.write_text(
        "".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in artifacts),
        encoding="utf-8",
    )
    print(f"Windows bundle:    {staging}")
    for path in artifacts:
        print(f"Windows artifact:  {path}")
    print(f"Checksums:         {checksum_path}")


if __name__ == "__main__":
    main()
