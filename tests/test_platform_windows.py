"""Cross-platform Windows compatibility and packaging tests (runnable on Linux and Windows)."""
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

import build_windows
from clipcanvas import audio_effects, captions, color_grading, engine, platform_compat, watermark
from tools import setup_transcription


def _make_synthetic_pe64(dll_names: list[str]) -> bytes:
    """Build a minimal PE32+ binary with an import directory listing ``dll_names``."""
    e_lfanew = 0x80
    sec_rva = 0x2000
    sec_raw = 0x400
    opt_size = 240  # Standard PE32+ optional header with 16 data directories.

    # Build .rdata payload: import descriptors followed by null-terminated DLL names.
    num_desc = len(dll_names) + 1
    str_offset_in_sec = num_desc * 20
    rdata = bytearray(str_offset_in_sec)
    descriptors = bytearray()
    for name in dll_names:
        name_rva = sec_rva + len(rdata)
        rdata.extend(name.encode("ascii") + b"\x00")
        # OriginalFirstThunk, TimeDateStamp, ForwarderChain, NameRVA, FirstThunk
        descriptors.extend(struct.pack("<IIIII", 0, 0, 0, name_rva, 0))
    descriptors.extend(b"\x00" * 20)
    rdata[:str_offset_in_sec] = descriptors

    # Pad headers to sec_raw (0x400)
    buf = bytearray(sec_raw + len(rdata))
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    buf[e_lfanew:e_lfanew + 4] = b"PE\x00\x00"
    # COFF FileHeader: Machine=AMD64 (0x8664), NumberOfSections=1, SizeOfOptionalHeader=240
    struct.pack_into("<HHIIIHH", buf, e_lfanew + 4, 0x8664, 1, 0, 0, 0, opt_size, 0x0022)

    opt_off = e_lfanew + 24
    struct.pack_into("<H", buf, opt_off, 0x20B)  # PE32+ magic
    struct.pack_into("<I", buf, opt_off + 108, 16)  # NumberOfRvaAndSizes
    # DataDirectory[1] = Import Table (RVA, Size) at opt_off + 112 + 8
    struct.pack_into("<II", buf, opt_off + 120, sec_rva, len(descriptors))

    sec_off = opt_off + opt_size
    buf[sec_off:sec_off + 8] = b".rdata\x00\x00"
    struct.pack_into("<IIII", buf, sec_off + 8, len(rdata), sec_rva, len(rdata), sec_raw)
    buf[sec_raw:sec_raw + len(rdata)] = rdata
    return bytes(buf)


class PlatformWindowsTests(unittest.TestCase):
    def test_uri_to_path_windows_and_posix(self):
        self.assertEqual(
            platform_compat.uri_to_path("file:///C:/Users/My%20User/clip%201.mp4", windows=True),
            r"C:\Users\My User\clip 1.mp4",
        )
        self.assertEqual(
            platform_compat.uri_to_path("file://fileserver/media/a%20b.mp4", windows=True),
            r"\\fileserver\media\a b.mp4",
        )
        self.assertEqual(
            platform_compat.uri_to_path("file://localhost/D:/Projects/story.clip", windows=True),
            r"D:\Projects\story.clip",
        )
        self.assertEqual(
            platform_compat.uri_to_path("file:///home/alice/My%20Video.mp4", windows=False),
            "/home/alice/My Video.mp4",
        )
        self.assertIsNone(platform_compat.uri_to_path("https://example.com/video.mp4", windows=True))
        self.assertIsNone(platform_compat.uri_to_path("https://example.com/video.mp4", windows=False))

    def test_directories_windows_and_posix(self):
        with mock.patch.object(platform_compat, "is_windows", return_value=True), \
             mock.patch.dict(os.environ, {"APPDATA": "/tmp/win-roaming", "LOCALAPPDATA": "/tmp/win-local"}, clear=False):
            self.assertEqual(platform_compat.config_dir(), Path("/tmp/win-roaming/ClipCanvas"))
            self.assertEqual(platform_compat.cache_dir(), Path("/tmp/win-local/ClipCanvas/cache"))
            self.assertEqual(platform_compat.data_dir(), Path("/tmp/win-local/ClipCanvas/data"))
            self.assertEqual(platform_compat.state_dir(), Path("/tmp/win-local/ClipCanvas"))

        with mock.patch.object(platform_compat, "is_windows", return_value=False), \
             mock.patch.dict(os.environ, {
                 "XDG_CONFIG_HOME": "/tmp/xdg-cfg",
                 "XDG_CACHE_HOME": "/tmp/xdg-cache",
                 "XDG_DATA_HOME": "/tmp/xdg-data",
                 "XDG_STATE_HOME": "/tmp/xdg-state",
             }, clear=False):
            self.assertEqual(platform_compat.config_dir(), Path("/tmp/xdg-cfg/clipcanvas"))
            self.assertEqual(platform_compat.cache_dir(), Path("/tmp/xdg-cache/clipcanvas"))
            self.assertEqual(platform_compat.data_dir(), Path("/tmp/xdg-data/clipcanvas"))
            self.assertEqual(platform_compat.state_dir(), Path("/tmp/xdg-state/clipcanvas"))

    def test_subprocess_kwargs_windows_and_posix(self):
        with mock.patch.object(platform_compat, "is_windows", return_value=True):
            fg = platform_compat.subprocess_kwargs()
            bg = platform_compat.subprocess_kwargs(background=True)
            self.assertEqual(fg["creationflags"] & 0x08000000, 0x08000000)
            self.assertEqual(bg["creationflags"] & 0x08004000, 0x08004000)
        with mock.patch.object(platform_compat, "is_windows", return_value=False):
            self.assertEqual(platform_compat.subprocess_kwargs(), {})
            self.assertEqual(platform_compat.subprocess_kwargs(background=True), {})

    def test_filter_path_windows_escaping_and_noise_filters(self):
        escaped = color_grading._escape_filter_path(r"C:\Users\Me\a'b[1],;.cube", windows=True)
        self.assertEqual(escaped, r"C\\:/Users/Me/a\\\'b\[1\]\,\;.cube")
        filters = audio_effects.noise_filters({"remove_noise": True})
        self.assertTrue(any(f.startswith("arnndn=m=") and "sh.rnnn" in f for f in filters))

    def test_engine_tool_discovers_bundled_windows_executable_and_hw_encoders(self):
        with tempfile.TemporaryDirectory() as d:
            bin_dir = Path(d) / "bin"
            bin_dir.mkdir()
            fake_ffmpeg = bin_dir / "ffmpeg.exe"
            fake_ffmpeg.write_bytes(b"MZ")
            engine._tool.cache_clear()
            try:
                with mock.patch.object(engine.os, "name", "nt"), \
                     mock.patch.object(platform_compat, "is_windows", return_value=True), \
                     mock.patch.object(platform_compat, "bundled_bin_dirs", return_value=[bin_dir]), \
                     mock.patch.object(engine.shutil, "which", return_value=None), \
                     mock.patch.object(engine.subprocess, "run", return_value=mock.Mock(returncode=0)):
                    binary, env = engine._tool("ffmpeg")
                    self.assertEqual(binary, str(fake_ffmpeg))
                    self.assertIsNone(env)
            finally:
                engine._tool.cache_clear()

        self.assertIn("h264_nvenc", engine._windows_hw_encoding("h264_nvenc", "master", "fast"))
        self.assertIn("h264_qsv", engine._windows_hw_encoding("h264_qsv", "high", "balanced"))
        self.assertIn("h264_amf", engine._windows_hw_encoding("h264_amf", "smaller", "compact"))
        with mock.patch.object(engine, "_probe_windows_encoder", side_effect=[False, True]):
            self.assertEqual(engine._windows_hw_encoder(1920, 1080, 30, "high", "fast"), "h264_qsv")

    def test_watermark_magic_lib_filename_and_cache_dir(self):
        with mock.patch.object(watermark.os, "name", "nt"):
            self.assertEqual(watermark._magic_lib_filename(), "_magic_fill.dll")
        with mock.patch.object(watermark.os, "name", "posix"):
            self.assertEqual(watermark._magic_lib_filename(), "_magic_fill.so")
        self.assertEqual(watermark.magic_cache_dir().name, "magic-fill-v1")

    def test_pe_imports_and_collect_dlls(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            mingw_bin = root / "mingw_bin"
            mingw_bin.mkdir()
            stage_bin = root / "stage_bin"
            stage_bin.mkdir()

            app_exe = stage_bin / "pythonw.exe"
            app_exe.write_bytes(_make_synthetic_pe64(["KERNEL32.dll", "libgtk-3-0.dll"]))
            (mingw_bin / "libgtk-3-0.dll").write_bytes(_make_synthetic_pe64(["libglib-2.0-0.dll", "USER32.dll"]))
            (mingw_bin / "libglib-2.0-0.dll").write_bytes(_make_synthetic_pe64(["KERNEL32.dll"]))
            (mingw_bin / "unused.dll").write_bytes(_make_synthetic_pe64([]))

            self.assertEqual(build_windows.pe_imports(app_exe), {"KERNEL32.dll", "libgtk-3-0.dll"})
            collected = build_windows.collect_dlls([stage_bin], mingw_bin)
            self.assertEqual([p.name for p in collected], ["libglib-2.0-0.dll", "libgtk-3-0.dll"])

            typelib_dir = root / "girepository-1.0"
            typelib_dir.mkdir()
            typelib_bin = root / "typelib_mingw_bin"
            typelib_bin.mkdir()
            (typelib_bin / "libcustom-typelib-0.dll").write_bytes(_make_synthetic_pe64(["libcustom-dep-0.dll"]))
            (typelib_bin / "libcustom-dep-0.dll").write_bytes(_make_synthetic_pe64(["KERNEL32.dll"]))
            (typelib_dir / "Custom-1.0.typelib").write_bytes(b"\x00GTYP\x00libcustom-typelib-0.dll\x00")
            discovered = build_windows.typelib_dlls(typelib_dir, typelib_bin)
            self.assertEqual([p.name for p in discovered], ["libcustom-typelib-0.dll"])
            transitive = build_windows.collect_dlls(discovered, typelib_bin)
            self.assertEqual([p.name for p in transitive], ["libcustom-dep-0.dll"])

    def test_rewrite_loaders_cache_normalizes_windows_and_relative_paths(self):
        raw = (
            "# GdkPixbuf Image Loader Modules file\n"
            '"C:\\\\msys64\\\\ucrt64\\\\lib\\\\gdk-pixbuf-2.0\\\\2.10.0\\\\loaders\\\\libpixbufloader-svg.dll"\n'
            '"lib/gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader-png.dll"\n'
            '"svg" 6 "librsvg" "Scalable Vector Graphics" "LGPL"\n'
        )
        rewritten = build_windows._rewrite_loaders_cache(raw)
        self.assertIn('"lib/gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader-svg.dll"\n', rewritten)
        self.assertIn('"lib/gdk-pixbuf-2.0/2.10.0/loaders/libpixbufloader-png.dll"\n', rewritten)
        self.assertNotIn("C:", rewritten)

    def test_build_ico_creates_valid_multi_icon(self):
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf  # noqa: F401
        except (ImportError, ValueError):
            self.skipTest("GdkPixbuf is required to render SVG icons")
        svg = Path(__file__).resolve().parent.parent / "packaging" / "clipcanvas.svg"
        with tempfile.TemporaryDirectory() as d:
            ico = Path(d) / "clipcanvas.ico"
            build_windows.build_ico(svg, ico)
            data = ico.read_bytes()
            reserved, ico_type, count = struct.unpack_from("<HHH", data, 0)
            self.assertEqual((reserved, ico_type, count), (0, 1, 7))
            for idx in range(count):
                _, _, _, _, _, _, size, offset = struct.unpack_from("<BBBBHHII", data, 6 + idx * 16)
                self.assertEqual(data[offset:offset + 8], b"\x89PNG\r\n\x1a\n")
                self.assertGreater(size, 64)

    def test_ffmpeg_filter_complex_flag_supports_ffmpeg_9_and_legacy(self):
        engine._filter_complex_file_flag.cache_clear()
        try:
            with mock.patch.object(engine, "_tool", return_value=("/fake/ffmpeg9", None)), \
                 mock.patch.object(engine.subprocess, "run", return_value=mock.Mock(returncode=0)) as run_mock:
                self.assertEqual(engine.filter_complex_script_args("graph.txt"), ["-/filter_complex", "graph.txt"])
                self.assertIn("-/filter_complex", run_mock.call_args[0][0])

            engine._filter_complex_file_flag.cache_clear()
            with mock.patch.object(engine, "_tool", return_value=("/fake/ffmpeg6", None)), \
                 mock.patch.object(engine.subprocess, "run", return_value=mock.Mock(returncode=8)):
                self.assertEqual(
                    engine.filter_complex_script_args("graph.txt"),
                    ["-filter_complex_script", "graph.txt"],
                )
        finally:
            engine._filter_complex_file_flag.cache_clear()

    def test_configure_gstreamer_demotes_windows_gpu_decoders_only(self):
        try:
            import gi
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
        except (ImportError, ValueError):
            self.skipTest("GStreamer is required")

        class FakeFeature(Gst.ElementFactory.__mro__[1]):
            pass

        d3d_dec = mock.MagicMock(spec=Gst.ElementFactory)
        d3d_dec.get_metadata.return_value = "Codec/Decoder/Video/Hardware"
        d3d_sink = mock.MagicMock(spec=Gst.ElementFactory)
        d3d_sink.get_metadata.return_value = "Sink/Video"

        def fake_features(plugin_name):
            return [d3d_dec, d3d_sink] if plugin_name == "d3d11" else []

        fake_registry = mock.Mock()
        fake_registry.get_feature_list_by_plugin.side_effect = fake_features
        saved = platform_compat._gst_configured
        try:
            platform_compat._gst_configured = False
            with mock.patch.object(platform_compat, "is_windows", return_value=True), \
                 mock.patch.object(Gst.Registry, "get", return_value=fake_registry):
                platform_compat.configure_gstreamer()
            d3d_dec.set_rank.assert_called_once_with(Gst.Rank.NONE)
            d3d_sink.set_rank.assert_not_called()
        finally:
            platform_compat._gst_configured = saved

    def test_worker_json_roundtrips_malayalam_over_ansi_pipe(self):
        result = subprocess.check_output([
            sys.executable, '-c',
            "import sys; sys.stdout.reconfigure(encoding='cp1252'); "
            "from clipcanvas.captions import _emit; _emit({'text': 'മലയാളം'})",
        ], cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(json.loads(result), {'text': 'മലയാളം'})

    def test_interrupted_embedded_runtime_bootstraps_pip_again(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            python = root / 'venv' / 'python.exe'
            python.parent.mkdir()
            python.touch()
            cache = root / 'cache'
            cache.mkdir()
            with zipfile.ZipFile(cache / 'python-3.12.9-embed-amd64.zip', 'w') as archive:
                archive.writestr('python.exe', b'embedded')
            (cache / 'get-pip.py').touch()
            with mock.patch.object(setup_transcription.shutil, 'which', return_value=None), \
                 mock.patch.object(setup_transcription.subprocess, 'run', return_value=mock.Mock(returncode=1)) as run:
                self.assertEqual(setup_transcription._windows_speech_python(root, {}), python)
            self.assertEqual(run.call_args.args[0], [str(python), str(cache / 'get-pip.py')])

    def test_packed_export_preserves_frames_and_sound_across_transition(self):
        from clipcanvas import model
        binary, env = engine._tool('ffmpeg')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / 'source.mkv'
            subprocess.run([binary, '-loglevel', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=96x64:rate=25:duration=1', '-f', 'lavfi', '-i',
                            'sine=sample_rate=48000:duration=1', '-c:v', 'ffv1', '-c:a',
                            'pcm_s16le', str(source)], env=env, check=True)
            project = model.new_project(96, 64)
            for index in range(17):
                clip = model.new_clip(source)
                clip.update({'in': .08, 'out': .40 + (index % 2) * .04})
                project['clips'].append(clip)
            project['clips'][15].update(transition='fade', transition_duration=.12)
            args, graph, _ = engine._graph(project, scratch=d)
            packed, packed_graph = engine._pack_export_inputs(args, graph, d, None)
            self.assertEqual(packed.count('-i'), 2)

            def decoded_hash(inputs, filters):
                script = root / 'compare.txt'
                script.write_text(filters, encoding='utf-8')
                return subprocess.check_output([binary, '-v', 'error', '-filter_complex_threads', '1',
                    *inputs, *engine.filter_complex_script_args(script), '-map', '[outvideo]',
                    '-map', '[outaudio]', '-threads', '1', '-f', 'streamhash', '-'], env=env, cwd=d)

            self.assertEqual(decoded_hash(args, graph), decoded_hash(packed, packed_graph))

    def test_speech_subprocesses_strip_bundled_pythonhome_and_pythonpath(self):
        with mock.patch.dict(os.environ, {"PYTHONHOME": "/bundle", "PYTHONPATH": "/bundle"}, clear=False):
            cleaned = setup_transcription._clean_python_env()
            self.assertNotIn("PYTHONHOME", cleaned)
            self.assertNotIn("PYTHONPATH", cleaned)

            with tempfile.TemporaryDirectory() as d:
                wav = Path(d) / "speech.wav"
                wav.write_bytes(b"RIFF")
                captured_env = {}

                def fake_worker(cmd, progress, cancel, env=None):
                    captured_env.update(env or {})
                    return {"language": "en", "captions": []}

                with mock.patch.object(
                    captions,
                    "runtime_status",
                    return_value={"ready": True, "python": "python", "model_path": d},
                ), mock.patch.object(captions, "_run_worker", side_effect=fake_worker):
                    captions.generate_from_audio(wav, runtime_dir=d, language="en")

                self.assertNotIn("PYTHONHOME", captured_env)
                self.assertNotIn("PYTHONPATH", captured_env)


if __name__ == "__main__":
    unittest.main()
