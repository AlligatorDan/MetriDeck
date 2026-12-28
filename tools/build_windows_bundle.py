"""Build and optionally verify a standalone Windows PyInstaller bundle for MetriDeck.

Produces ``MetriDeck-<version>-win64.zip`` containing:
- ``MetriDeck.exe`` (windowed GUI launcher / background service host)
- ``metrideck-cli.exe`` (console CLI launcher sharing the same ``_internal/`` directory)
- ``Run-MetriDeck-Demo.bat`` (double-click demo launcher)
- ``README-Windows.txt``, ``LICENSE``, and ``NOTICE``
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

EXCLUDED_MODULES = (
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DAnimation",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuick3D",
    "PySide6.QtQml",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtSql",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtGraphs",
    "PySide6.QtSensors",
    "PySide6.QtPositioning",
    "PySide6.QtLocation",
    "PySide6.QtBluetooth",
    "PySide6.QtNfc",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSpatialAudio",
    "PySide6.QtStateMachine",
    "PySide6.QtTextToSpeech",
    "PySide6.QtWebSockets",
    "PySide6.QtWebChannel",
    "matplotlib",
    "tkinter",
    "pytest",
    "pyvisa_py.testsuite",
    # Optional heavy ML / data-science / web / dev packages probed dynamically
    # by scipy (array_api_compat), pyqtgraph, or transitive hooks on developer machines.
    "torch",
    "torchvision",
    "torchaudio",
    "torchmetrics",
    "transformers",
    "timm",
    "jax",
    "cupy",
    "dask",
    "numba",
    "llvmlite",
    "sympy",
    "pandas",
    "polars",
    "pyarrow",
    "skimage",
    "sklearn",
    "cv2",
    "imageio",
    "PIL",
    "h5py",
    "OpenGL",
    "pyqtgraph.opengl",
    "pyqtgraph.examples",
    "pyqtgraph.jupyter",
    "IPython",
    "jupyter",
    "notebook",
    "ipywidgets",
    "botocore",
    "boto3",
    "openai",
    "anthropic",
    "fastapi",
    "gradio",
    "huggingface_hub",
    "sqlalchemy",
    "lxml",
    "networkx",
    "pygments",
    "sphinx",
    "black",
    "mypy",
    "coverage",
    "ruff",
    "playwright",
    "Cython",
    "scipy.tests",
    "numpy.tests",
)

HIDDEN_IMPORTS = (
    "metrideck.cli",
    "metrideck.desk",
    "metrideck.desk.demo",
    "metrideck.desk.demo_script",
    "metrideck.desk.launch",
    "metrideck.desk.window",
    "metrideck.service.app",
    "metrideck.service.tray",
    "metrideck.instruments.fluke.sim123",
    "metrideck.instruments.fluke.sim190",
    "metrideck.instruments.fluke.sim199c",
    "metrideck.drivers",
    "metrideck.instruments.scpi_scopes",
    "metrideck.storage",
    "metrideck.importers",
    "yaml",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    "PySide6.QtSvg",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "pyqtgraph",
    "libusb_package",
    "importlib_resources",
    "pyvisa",
    "usb",
    "usb.backend.libusb1",
    "send2trash",
    "platformdirs",
    "xlsxwriter",
)

ENTRY_SCRIPT_SOURCE = """\
from metrideck.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
"""

DEMO_BAT_SOURCE = "@echo off\r\nstart \"\" \"%~dp0MetriDeck.exe\" --demo\r\n"


def _readme_text(version: str) -> str:
    return (
        f"MetriDeck {version} - Standalone Windows Bundle\r\n"
        "===========================================\r\n"
        "\r\n"
        "Quick Start\r\n"
        "-----------\r\n"
        "- Try immediately with no hardware: double-click Run-MetriDeck-Demo.bat\r\n"
        "- Launch the desktop app: double-click MetriDeck.exe\r\n"
        "- Run CLI commands in PowerShell:\r\n"
        "    .\\metrideck-cli.exe --fake info\r\n"
        "    .\\metrideck-cli.exe --help\r\n"
        "\r\n"
        "Keep MetriDeck.exe, metrideck-cli.exe, and the _internal\\ folder together\r\n"
        "in the same directory.\r\n"
        "\r\n"
        "Windows Defender SmartScreen Notice\r\n"
        "-----------------------------------\r\n"
        "This beta bundle is not Authenticode code-signed yet, so Windows Defender\r\n"
        "SmartScreen may show \"Windows protected your PC\" on first launch.\r\n"
        "Click \"More info\" -> \"Run anyway\" to proceed, verify the archive hash\r\n"
        "against SHA256SUMS.txt on the GitHub Release, or install from PyPI via\r\n"
        "uvx / pip instead.\r\n"
        "\r\n"
        "Hardware Scope\r\n"
        "--------------\r\n"
        "- Hantek DSO2D15 (DSO2000 family) over USB using the WinUSB driver\r\n"
        "  (installable via Zadig).\r\n"
        "- Fluke 123 and Fluke 199C ScopeMeters over optical serial (COM port).\r\n"
        "\r\n"
        "License & Attribution\r\n"
        "---------------------\r\n"
        "Released under the MIT License (see LICENSE). The MetriDeck waveform icon\r\n"
        "(metrideck.ico) was created by Patrick Murray (see NOTICE).\r\n"
    )


def _read_version(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    raw = pyproject.read_text(encoding="utf-8")
    try:
        import tomllib  # Python 3.11+
        return str(tomllib.loads(raw)["project"]["version"])
    except ModuleNotFoundError:
        in_project = False
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("["):
                in_project = stripped == "[project]"
                continue
            if in_project:
                match = re.match(r'^version\s*=\s*"([^"]+)"', stripped)
                if match:
                    return match.group(1)
    raise RuntimeError(f"Could not read [project].version from {pyproject}")


def _ensure_prerequisites(repo_root: Path) -> None:
    if os.name != "nt":
        raise SystemExit("build_windows_bundle.py must be run on Windows to build Windows executables.")
    if importlib.util.find_spec("PyInstaller") is None:
        raise SystemExit("PyInstaller is required in the active Python environment.")
    required_paths = (
        repo_root / "src" / "metrideck" / "desk" / "metrideck.ico",
        repo_root / "src" / "metrideck" / "desk" / "help.html",
        repo_root / "src" / "metrideck" / "instruments" / "fluke" / "sim_data" / "123" / "id.txt",
        repo_root / "LICENSE",
        repo_root / "NOTICE",
    )
    for path in required_paths:
        if not path.exists():
            raise SystemExit(f"Required source asset missing: {path}")


def _render_spec(repo_root: Path, entry_script: Path, bundle_name: str) -> str:
    src_dir = repo_root / "src"
    icon_path = src_dir / "metrideck" / "desk" / "metrideck.ico"
    help_path = src_dir / "metrideck" / "desk" / "help.html"
    sim_data_dir = src_dir / "metrideck" / "instruments" / "fluke" / "sim_data"
    profiles_dir = src_dir / "metrideck" / "drivers" / "profiles"

    return f"""# -*- mode: python ; coding: utf-8 -*-
from importlib.metadata import PackageNotFoundError
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

datas = [
    ({str(icon_path)!r}, "metrideck/desk"),
    ({str(help_path)!r}, "metrideck/desk"),
    ({str(sim_data_dir)!r}, "metrideck/instruments/fluke/sim_data"),
    ({str(profiles_dir)!r}, "metrideck/drivers/profiles"),
]
datas += collect_data_files("libusb_package")
try:
    datas += copy_metadata("metrideck")
except PackageNotFoundError:
    pass

hiddenimports = list({list(HIDDEN_IMPORTS)!r})
hiddenimports += collect_submodules("pyvisa_py", filter=lambda name: not name.startswith("pyvisa_py.testsuite"))
hiddenimports += collect_submodules("serial")
hiddenimports += collect_submodules("send2trash")

excludes = list({list(EXCLUDED_MODULES)!r})
pathex = [{str(src_dir)!r}]

a = Analysis(
    [{str(entry_script)!r}],
    pathex=pathex,
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe_gui = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MetriDeck",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon={str(icon_path)!r},
)
exe_cli = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="metrideck-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon={str(icon_path)!r},
)

coll = COLLECT(
    exe_gui,
    exe_cli,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name={bundle_name!r},
)
"""


def _write_bundle_extras(bundle_dir: Path, repo_root: Path, version: str) -> None:
    (bundle_dir / "Run-MetriDeck-Demo.bat").write_bytes(DEMO_BAT_SOURCE.encode("ascii"))
    (bundle_dir / "README-Windows.txt").write_bytes(_readme_text(version).encode("utf-8"))
    shutil.copy2(repo_root / "LICENSE", bundle_dir / "LICENSE")
    shutil.copy2(repo_root / "NOTICE", bundle_dir / "NOTICE")


def _create_zip(bundle_dir: Path, zip_path: Path) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = zip_path.with_suffix(".zip.tmp")
    if tmp_zip.exists():
        tmp_zip.unlink()
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(bundle_dir.rglob("*")):
                if path.is_file():
                    arcname = Path(bundle_dir.name) / path.relative_to(bundle_dir)
                    zf.write(path, arcname.as_posix())
        os.replace(tmp_zip, zip_path)
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink()


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed (exit {proc.returncode}): {cmd}\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
    return proc


def _isolated_env(sandbox: Path) -> dict[str, str]:
    local_app = sandbox / "localappdata"
    roaming_app = sandbox / "appdata"
    svc_dir = sandbox / "service"
    user_profile = sandbox / "profile"
    for path in (local_app, roaming_app, svc_dir, user_profile, user_profile / "Documents"):
        path.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("METRIDECK_SERVICE_EXTRA_ARGS", None)
    env["LOCALAPPDATA"] = str(local_app)
    env["APPDATA"] = str(roaming_app)
    env["USERPROFILE"] = str(user_profile)
    env["METRIDECK_SERVICE_DIR"] = str(svc_dir)
    env["METRIDECK_DESK_CONFIG"] = str(roaming_app / "MetriDeck" / "metrideck.json")
    env["METRIDECK_INSTRUMENTS"] = str(roaming_app / "MetriDeck" / "instruments.json")
    env["METRIDECK_PROFILES_DIR"] = str(roaming_app / "MetriDeck" / "profiles")
    env["METRIDECK_DEMO_DIR"] = str(local_app / "MetriDeck Demo")
    env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def _verify_bundle(zip_path: Path, version: str) -> None:
    bundle_name = f"MetriDeck-{version}-win64"
    with tempfile.TemporaryDirectory(prefix="metrideck-bundle-verify-") as td:
        temp_root = Path(td)
        unpack_dir = temp_root / "unpacked"
        workdir = temp_root / "work"
        unpack_dir.mkdir()
        workdir.mkdir()
        env = _isolated_env(temp_root / "sandbox")

        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(unpack_dir)

        bundle_dir = unpack_dir / bundle_name
        required_files = (
            "MetriDeck.exe",
            "metrideck-cli.exe",
            "Run-MetriDeck-Demo.bat",
            "README-Windows.txt",
            "LICENSE",
            "NOTICE",
            "_internal/metrideck/desk/help.html",
            "_internal/metrideck/desk/metrideck.ico",
            "_internal/metrideck/instruments/fluke/sim_data/123/id.txt",
            "_internal/metrideck/instruments/fluke/sim_data/199c/id.bin",
        )
        for rel in required_files:
            candidate = bundle_dir / rel
            if not candidate.is_file():
                raise AssertionError(f"Unpacked bundle missing required file: {candidate}")
        print(f"[ok] bundle structure and packaged resources verified: {bundle_name}")

        gui_exe = bundle_dir / "MetriDeck.exe"
        cli_exe = bundle_dir / "metrideck-cli.exe"

        _run([str(gui_exe), "--help"], cwd=workdir, env=env)
        print("[ok] MetriDeck.exe --help exited 0")

        info = _run([str(cli_exe), "--fake", "--json", "info"], cwd=workdir, env=env)
        info_data = json.loads(info.stdout)
        model = info_data.get("identity", {}).get("model")
        if model != "DSO2D15":
            raise AssertionError(f"Unexpected `metrideck-cli.exe --fake --json info` payload: {info_data}")
        print("[ok] metrideck-cli.exe --fake --json info returned DSO2D15")

        npz_path = workdir / "bundle_capture.npz"
        csv_path = workdir / "bundle_capture.csv"
        _run(
            [str(cli_exe), "--fake", "capture", "--npz", str(npz_path), "--csv", str(csv_path)],
            cwd=workdir,
            env=env,
        )
        if not npz_path.is_file() or npz_path.stat().st_size == 0:
            raise AssertionError(f"Expected non-empty NPZ capture: {npz_path}")
        if not csv_path.is_file() or csv_path.stat().st_size == 0:
            raise AssertionError(f"Expected non-empty CSV capture: {csv_path}")
        print("[ok] metrideck-cli.exe --fake capture created NPZ and CSV")

        proc = subprocess.Popen(
            [str(cli_exe), "service", "--fake", "--no-tray", "--idle-minutes", "1"],
            cwd=str(workdir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 15.0
            status_data = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=5)
                    raise RuntimeError(
                        f"Frozen service exited early ({proc.returncode}):\n{out}\n{err}"
                    )
                st = _run([str(cli_exe), "service", "--status"], cwd=workdir, env=env, check=False)
                if st.returncode == 0:
                    status_data = json.loads(st.stdout)
                    break
                time.sleep(0.2)
            if status_data is None:
                raise TimeoutError("Frozen service did not report ready within 15 s")

            svc_info = _run([str(cli_exe), "--json", "info"], cwd=workdir, env=env)
            svc_payload = json.loads(svc_info.stdout)
            svc_model = svc_payload.get("identity", {}).get("model")
            if svc_model != "DSO2D15":
                raise AssertionError(f"Unexpected service `info` payload: {svc_payload}")

            _run([str(cli_exe), "service", "--stop"], cwd=workdir, env=env)
            proc.wait(timeout=15)
            if proc.returncode != 0:
                raise AssertionError(f"Frozen service exited with {proc.returncode} after --stop")
        finally:
            if proc.poll() is None:
                _run([str(cli_exe), "service", "--stop", "--force"], cwd=workdir, env=env, check=False)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        print("[ok] isolated frozen service start, status, CLI query, and stop passed")

        # Verify frozen GUI executable boots into --demo offscreen with its in-process simulated bench
        demo_tmp = temp_root / "demo_tmp"
        demo_tmp.mkdir()
        demo_env = dict(env)
        demo_env["TMP"] = str(demo_tmp)
        demo_env["TEMP"] = str(demo_tmp)
        demo_dir = Path(demo_env["METRIDECK_DEMO_DIR"])

        demo_proc = subprocess.Popen(
            [str(gui_exe), "--demo"],
            cwd=str(workdir),
            env=demo_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 20.0
            svc_file: Path | None = None
            while time.monotonic() < deadline:
                if demo_proc.poll() is not None:
                    out, err = demo_proc.communicate(timeout=5)
                    raise RuntimeError(
                        f"Frozen MetriDeck.exe --demo exited early ({demo_proc.returncode}):\n{out}\n{err}"
                    )
                matches = list(demo_tmp.glob("metrideck-demo-*/service.json"))
                if matches and (demo_dir / "desk.json").is_file() and (demo_dir / "instruments.json").is_file():
                    svc_file = matches[0]
                    break
                time.sleep(0.2)
            if svc_file is None:
                raise TimeoutError(
                    f"Frozen MetriDeck.exe --demo did not publish demo service.json within 20 s "
                    f"(demo_dir={sorted(p.name for p in demo_dir.glob('*')) if demo_dir.exists() else []})"
                )

            query_env = dict(demo_env)
            query_env["METRIDECK_SERVICE_DIR"] = str(svc_file.parent)
            query_env["METRIDECK_INSTRUMENTS"] = str(demo_dir / "instruments.json")
            query_env["METRIDECK_PROFILES_DIR"] = str(demo_dir / "profiles")
            demo_info = _run([str(cli_exe), "--json", "info"], cwd=workdir, env=query_env)
            demo_model = json.loads(demo_info.stdout).get("identity", {}).get("model")
            if demo_model != "DSO2D15":
                raise AssertionError(f"Unexpected demo service `info` model: {demo_model!r}")

            demo_inst = _run([str(cli_exe), "--json", "instruments", "list"], cwd=workdir, env=query_env)
            inst_ids = {entry["id"] for entry in json.loads(demo_inst.stdout)}
            if not {"hantek", "fluke123", "fixture", "spd3303x"}.issubset(inst_ids):
                raise AssertionError(f"Expected hantek, fluke123, fixture and spd3303x in frozen demo instruments, got: {inst_ids}")

            script = _run([str(cli_exe), "demo-script", "--seconds", "1"], cwd=workdir, env=query_env)
            if "dut_power is on, and CH1 at 5 V" not in script.stdout or "CH1:" not in script.stdout:
                raise AssertionError(f"Unexpected output of the frozen demo script: {script.stdout!r}")
        finally:
            if demo_proc.poll() is None:
                demo_proc.terminate()
                try:
                    demo_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    demo_proc.kill()
                    demo_proc.wait(timeout=5)
            if svc_file is not None:
                stop_env = dict(demo_env)
                stop_env["METRIDECK_SERVICE_DIR"] = str(svc_file.parent)
                _run([str(cli_exe), "service", "--stop", "--force"], cwd=workdir, env=stop_env, check=False)
        print("[ok] frozen MetriDeck.exe --demo GUI, simulated instruments and fixture + supply script passed")


def build_bundle(outdir: Path, *, keep_stage: bool = False, verify: bool = False) -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    _ensure_prerequisites(repo_root)
    version = _read_version(repo_root)
    bundle_name = f"MetriDeck-{version}-win64"
    zip_path = outdir.resolve() / f"{bundle_name}.zip"

    stage_dir = Path(tempfile.mkdtemp(prefix="metrideck-bundle-stage-"))
    try:
        entry_script = stage_dir / "metrideck_entry.py"
        spec_path = stage_dir / f"{bundle_name}.spec"
        dist_dir = stage_dir / "dist"
        work_dir = stage_dir / "work"

        entry_script.write_text(ENTRY_SCRIPT_SOURCE, encoding="utf-8")
        spec_path.write_text(_render_spec(repo_root, entry_script, bundle_name), encoding="utf-8")

        _run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--noconfirm",
                "--clean",
                "--distpath",
                str(dist_dir),
                "--workpath",
                str(work_dir),
                str(spec_path),
            ],
            cwd=stage_dir,
            env=os.environ.copy(),
        )

        bundle_dir = dist_dir / bundle_name
        if not bundle_dir.is_dir():
            raise RuntimeError(f"Expected PyInstaller output directory missing: {bundle_dir}")
        _write_bundle_extras(bundle_dir, repo_root, version)
        _create_zip(bundle_dir, zip_path)
        size_mb = zip_path.stat().st_size / (1024 * 1024)
        print(f"[ok] built Windows bundle: {zip_path} ({size_mb:.1f} MB)")
    finally:
        if keep_stage:
            print(f"[info] kept build staging directory: {stage_dir}")
        else:
            shutil.rmtree(stage_dir, ignore_errors=True)

    if verify:
        _verify_bundle(zip_path, version)
        print("ALL WINDOWS BUNDLE CHECKS PASSED")
    return zip_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build (and optionally verify) the standalone Windows MetriDeck PyInstaller bundle."
    )
    parser.add_argument(
        "--outdir",
        type=Path,
        default=Path("dist-bundle"),
        help="Output directory for MetriDeck-<version>-win64.zip (default: dist-bundle)",
    )
    parser.add_argument(
        "--keep-stage",
        action="store_true",
        help="Keep the temporary PyInstaller staging directory after building",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Unpack the built .zip into an isolated temp directory and run smoke tests",
    )
    args = parser.parse_args(argv)
    build_bundle(args.outdir, keep_stage=args.keep_stage, verify=args.verify)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
