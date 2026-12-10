#!/usr/bin/env python3
"""Explicit one-time, per-user setup for ClipCanvas local speech captions.

No sudo and no system pip: everything is installed into a private virtual
environment. This script emits JSON progress/results for the native UI.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import urllib.request
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clipcanvas import platform_compat
from clipcanvas.captions import (MODEL_DOWNLOAD_MB, MALAYALAM_MODEL, MALAYALAM_REPO,
                                MALAYALAM_REVISION, MALAYALAM_TOKENIZER_REPO,
                                MALAYALAM_TOKENIZER_REVISION)

EMBED_PYTHON_URL = "https://www.python.org/ftp/python/3.12.9/python-3.12.9-embed-amd64.zip"
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"

FASTER_WHISPER_VERSION = "1.2.1"
# Faster-whisper 1.2.1's download helper uses the 0.x Hub API. Keep that API
# stable rather than accepting a future incompatible major release.
HUGGINGFACE_HUB_VERSION = "0.36.0"
# PyAV 19 removed metadata_errors, which faster-whisper 1.2.1 still passes.
PYAV_VERSION = "16.1.0"
MODELS = tuple(MODEL_DOWNLOAD_MB)


def emit(type_, **values):
    print(json.dumps({"type": type_, **values}, ensure_ascii=False), flush=True)


def atomic_json(path, data):
    handle, temporary = tempfile.mkstemp(prefix=".setup-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _clean_python_env(base_env=None):
    """Strip host bundle PYTHONHOME/PYTHONPATH before running an isolated Python."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    return env


def _download_cached(url, target):
    if target.is_file():
        return
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        partial = Path(handle.name)
    try:
        urllib.request.urlretrieve(url, str(partial))
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _windows_speech_python(root, environment):
    """Provision an MSVC CPython runtime on Windows when running under MSYS2 MinGW."""
    venv = root / "venv"
    clean_env = _clean_python_env(environment)
    for candidate in (venv / "Scripts" / "python.exe", venv / "python.exe"):
        if candidate.is_file():
            try:
                probe = subprocess.run([str(candidate), "-I", "-m", "pip", "--version"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       timeout=15, env=clean_env, **platform_compat.subprocess_kwargs())
                if probe.returncode == 0:
                    return candidate
            except (OSError, subprocess.SubprocessError):
                pass
    probe_code = (
        "import sys; print(sys.executable); "
        "print(f'{sys.version_info[0]}.{sys.version_info[1]}'); "
        "print('MSC' in sys.version)"
    )
    candidates = [["py", "-3.12"], ["py", "-3.11"], ["py", "-3.10"], ["py", "-3"]]
    path_python = shutil.which("python")
    if path_python:
        candidates.append([path_python])
    for cmd in candidates:
        try:
            res = subprocess.run(
                cmd + ["-c", probe_code],
                capture_output=True, text=True, timeout=10, env=clean_env,
                **platform_compat.subprocess_kwargs(),
            )
            if res.returncode != 0:
                continue
            lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
            if len(lines) < 3 or lines[2] != "True":
                continue
            major, minor = (int(x) for x in lines[1].split(".")[:2])
            if (3, 10) <= (major, minor) < (3, 13):
                emit("progress", fraction=.02, message="Creating a private speech runtime…")
                subprocess.run([lines[0], "-m", "venv", str(venv)], check=True, env=clean_env,
                               **platform_compat.subprocess_kwargs())
                python = venv / "Scripts" / "python.exe"
                if python.is_file():
                    return python
        except (OSError, ValueError, subprocess.SubprocessError):
            continue

    emit("progress", fraction=.02, message="Downloading a private speech runtime…")
    cache_dir = root / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    embed_zip = cache_dir / "python-3.12.9-embed-amd64.zip"
    if embed_zip.exists() and not zipfile.is_zipfile(embed_zip):
        embed_zip.unlink()
    _download_cached(EMBED_PYTHON_URL, embed_zip)
    if venv.exists():
        shutil.rmtree(venv, ignore_errors=True)
    venv.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(embed_zip) as archive:
        archive.extractall(venv)
    pth_file = venv / "python312._pth"
    if pth_file.is_file():
        pth_text = pth_file.read_text(encoding="utf-8")
        if "#import site" in pth_text:
            pth_text = pth_text.replace("#import site", "import site")
        elif "import site" not in pth_text:
            pth_text += "\nimport site\n"
        pth_file.write_text(pth_text, encoding="utf-8")
    get_pip = cache_dir / "get-pip.py"
    _download_cached(GET_PIP_URL, get_pip)
    python = venv / "python.exe"
    try:
        subprocess.run([str(python), str(get_pip)], check=True, env=clean_env,
                       **platform_compat.subprocess_kwargs())
    except subprocess.CalledProcessError:
        get_pip.unlink(missing_ok=True)
        raise
    return python


def run_setup(root, model):
    root.mkdir(parents=True, exist_ok=True)
    environment = _clean_python_env()
    environment.update({"HF_HOME": str(root / "cache" / "huggingface"),
                        "PIP_CACHE_DIR": str(root / "cache" / "pip"),
                        "HF_HUB_DISABLE_TELEMETRY": "1", "HF_HUB_DISABLE_XET": "1"})
    # Setup is the sole network-enabled path; ordinary generation sets offline.
    environment.pop("HF_HUB_OFFLINE", None)
    environment.pop("TRANSFORMERS_OFFLINE", None)
    venv = root / "venv"
    if os.name == "nt" and "mingw" in sysconfig.get_platform().lower():
        python = _windows_speech_python(root, environment)
    else:
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not python.is_file():
            emit("progress", fraction=.02, message="Creating a private speech runtime…")
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, env=environment,
                           **platform_compat.subprocess_kwargs())
    emit("progress", fraction=.08, message="Installing speech libraries (first setup only)…")
    subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                    "--only-binary=:all:", f"faster-whisper=={FASTER_WHISPER_VERSION}",
                    f"huggingface-hub=={HUGGINGFACE_HUB_VERSION}",
                    f"av=={PYAV_VERSION}"], check=True, env=environment,
                   **platform_compat.subprocess_kwargs())
    subprocess.run([str(python), "-I", "-c", "import faster_whisper; import ctranslate2; import onnxruntime"],
                   check=True, env=environment, **platform_compat.subprocess_kwargs())
    atomic_json(root / "runtime.json", {"faster_whisper": FASTER_WHISPER_VERSION,
                                       "huggingface_hub": HUGGINGFACE_HUB_VERSION,
                                       "av": PYAV_VERSION,
                                       "device": "cpu", "compute_type": "int8"})
    emit("progress", fraction=.35, message=f"Downloading the {model} speech model…")
    model_path = root / "models" / model
    model_path.mkdir(parents=True, exist_ok=True)
    worker = (
        "import sys; from faster_whisper.utils import download_model; "
        "from faster_whisper import WhisperModel; "
        "download_model(sys.argv[1], output_dir=sys.argv[2]); "
        "WhisperModel(sys.argv[2], device='cpu', compute_type='int8', local_files_only=True, cpu_threads=2)"
    )
    arguments = [model, str(model_path)]
    if model == MALAYALAM_MODEL:
        # This conversion omits tokenizer.json. Include the matching standard
        # medium tokenizer explicitly so recognition never fetches a fallback.
        worker = (
            "import sys; from huggingface_hub import snapshot_download, hf_hub_download; "
            "from faster_whisper import WhisperModel; "
            "snapshot_download(sys.argv[1], revision=sys.argv[3], local_dir=sys.argv[2], "
            "allow_patterns=['model.bin','config.json','preprocessor_config.json','vocabulary.json','README.md','LICENSE*']); "
            "hf_hub_download(sys.argv[4], 'tokenizer.json', revision=sys.argv[5], local_dir=sys.argv[2]); "
            "WhisperModel(sys.argv[2], device='cpu', compute_type='int8', local_files_only=True, cpu_threads=2)"
        )
        arguments = [MALAYALAM_REPO, str(model_path), MALAYALAM_REVISION,
                     MALAYALAM_TOKENIZER_REPO, MALAYALAM_TOKENIZER_REVISION]
    subprocess.run([str(python), "-I", "-u", "-c", worker, *arguments],
                   check=True, env=environment, **platform_compat.subprocess_kwargs())
    marker = {"model": model, "device": "cpu", "compute_type": "int8"}
    if model == MALAYALAM_MODEL:
        marker.update(repo=MALAYALAM_REPO, revision=MALAYALAM_REVISION,
                      tokenizer_repo=MALAYALAM_TOKENIZER_REPO,
                      tokenizer_revision=MALAYALAM_TOKENIZER_REVISION)
    atomic_json(model_path / "ready.json", marker)
    emit("result", result={"runtime_dir": str(root), "model": model, "model_path": str(model_path), "ready": True})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-dir", type=Path, help="Private runtime directory; defaults to the user data directory")
    parser.add_argument("--model", default="small", choices=MODELS)
    args = parser.parse_args()
    root = args.runtime_dir or (platform_compat.data_dir() / "transcription")
    try:
        run_setup(root.expanduser().resolve(), args.model)
        return 0
    except Exception as error:
        emit("error", message="Speech setup failed. Check the connection, available disk space and python3-venv. " + str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
