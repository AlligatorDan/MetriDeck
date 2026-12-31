"""Build and/or verify release artifacts (sdist + wheel) in clean environments outside the checkout.

Checks performed:
1. Inspects both .whl and .tar.gz for required packaged runtime resources (metrideck.ico, help.html)
   and entry points (metrideck, metrideck-gui, pytest11).
2. Rebuilds a wheel from the sdist in an isolated temp directory and verifies its resources too.
3. Installs the wheel (CLI-only, no PySide6) into a clean venv outside the checkout, verifies package
   import location, simulated CLI capture, offline find/stats/spectrum, a simulated I/O board from a
   description file (without pyserial), isolated `metrideck service` start/status/client/stop, and the
   installed pytest `scope` fixture.
4. Installs the wheel with `[gui]` into a second independent clean venv outside the checkout,
   verifies `metrideck` / `metrideck-gui` launchers, packaged resources, offscreen demo workflow
   (capture, glitch sample, pulse analysis, Excel export), installed Help -> User guide dialog,
   Help -> Copy diagnostics, and isolated `metrideck service`.
"""
from __future__ import annotations

import argparse
import configparser
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import venv
import zipfile
from pathlib import Path

REQUIRED_RESOURCES = (
    "metrideck/desk/metrideck.ico",
    "metrideck/desk/help.html",
)
REQUIRED_SCRIPTS = ("metrideck",)
REQUIRED_GUI_SCRIPTS = ("metrideck-gui",)
IO_BOARD = """\
format: 1
id: smoke-board
display_name: Smoke board
archetype: io
connection: serial
identify: { send: "ID?", reply: "smoke-board" }
outputs:
  relay: { send: "K1 {value}", reply: "OK", values: { off: 0, on: 1 }, safe: off }
inputs:
  t_board: { unit: degC, min: -40, max: 150 }
reads:
  - { send: "STATUS?", reply: "K1={relay} T={t_board}" }
"""


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed (exit {proc.returncode}): {cmd}\n"
            f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
    return proc


def _venv_scripts(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if os.name == "nt" else "bin")


def _venv_python(venv_dir: Path) -> Path:
    return _venv_scripts(venv_dir) / ("python.exe" if os.name == "nt" else "python")


def _isolated_env(sandbox: Path) -> dict[str, str]:
    local_app = sandbox / "localappdata"
    roaming_app = sandbox / "appdata"
    svc_dir = sandbox / "service"
    user_profile = sandbox / "profile"
    for p in (local_app, roaming_app, svc_dir, user_profile, user_profile / "Documents"):
        p.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("METRIDECK_SERVICE_EXTRA_ARGS", None)
    env["LOCALAPPDATA"] = str(local_app)
    env["APPDATA"] = str(roaming_app)
    env["USERPROFILE"] = str(user_profile)
    env["HOME"] = str(user_profile)
    env["XDG_CONFIG_HOME"] = str(roaming_app)
    env["XDG_DATA_HOME"] = str(local_app)
    env["METRIDECK_SERVICE_DIR"] = str(svc_dir)
    env["METRIDECK_DESK_CONFIG"] = str(roaming_app / "MetriDeck" / "metrideck.json")
    env["METRIDECK_INSTRUMENTS"] = str(roaming_app / "MetriDeck" / "instruments.json")
    env["METRIDECK_DEMO_DIR"] = str(local_app / "MetriDeck Demo")
    env["METRIDECK_PROFILES_DIR"] = str(roaming_app / "MetriDeck" / "profiles")
    env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def _inspect_wheel(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        for res in REQUIRED_RESOURCES:
            if res not in names:
                raise AssertionError(f"Wheel {wheel.name} is missing required resource: {res}")
        if not any(n.endswith(".dist-info/licenses/LICENSE") for n in names):
            raise AssertionError(f"Wheel {wheel.name} is missing LICENSE")
        if not any(n.endswith(".dist-info/licenses/NOTICE") for n in names):
            raise AssertionError(f"Wheel {wheel.name} is missing the icon attribution notice")
        metadata = next(n for n in names if n.endswith(".dist-info/METADATA"))
        if "License-Expression: MIT" not in zf.read(metadata).decode("utf-8").splitlines():
            raise AssertionError(f"Wheel {wheel.name} does not declare MIT")
        ep_candidates = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        if not ep_candidates:
            raise AssertionError(f"Wheel {wheel.name} is missing entry_points.txt")
        ep_text = zf.read(ep_candidates[0]).decode("utf-8")
        # Note: setuptools omits empty entry-point groups (such as metrideck.drivers) from entry_points.txt.
        ep = configparser.ConfigParser()
        ep.read_string(ep_text)
        console_scripts = set(ep["console_scripts"]) if ep.has_section("console_scripts") else set()
        gui_scripts = set(ep["gui_scripts"]) if ep.has_section("gui_scripts") else set()
        pytest11 = set(ep["pytest11"]) if ep.has_section("pytest11") else set()
        if console_scripts != set(REQUIRED_SCRIPTS):
            raise AssertionError(f"Wheel {wheel.name} console_scripts={sorted(console_scripts)}, expected {list(REQUIRED_SCRIPTS)}")
        if gui_scripts != set(REQUIRED_GUI_SCRIPTS):
            raise AssertionError(f"Wheel {wheel.name} gui_scripts={sorted(gui_scripts)}, expected {list(REQUIRED_GUI_SCRIPTS)}")
        if pytest11 != {"metrideck"}:
            raise AssertionError(f"Wheel {wheel.name} pytest11={sorted(pytest11)}, expected ['metrideck']")
    print(f"[ok] wheel contents verified: {wheel.name}")


def _inspect_sdist(sdist: Path) -> None:
    with tarfile.open(sdist, "r:gz") as tf:
        names = tf.getnames()
    for suffix in ("/pyproject.toml", "/README.md", "/LICENSE", "/NOTICE", "/src/metrideck/desk/metrideck.ico",
                   "/src/metrideck/desk/help.html"):
        if not any(n.endswith(suffix) for n in names):
            raise AssertionError(f"sdist {sdist.name} is missing {suffix}")
    print(f"[ok] sdist contents verified: {sdist.name} ({len(names)} entries)")


def _build_wheel_from_sdist(sdist: Path, out_dir: Path, *, pip_args: list[str], no_build_isolation: bool) -> Path:
    cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(out_dir)]
    if no_build_isolation:
        cmd.append("--no-build-isolation")
    cmd.extend(pip_args)
    cmd.append(str(sdist))
    _run(cmd, cwd=out_dir, env=os.environ.copy())
    wheels = sorted(out_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise AssertionError(f"Expected 1 wheel built from sdist, found: {[w.name for w in wheels]}")
    _inspect_wheel(wheels[0])
    print(f"[ok] rebuilt wheel from sdist: {wheels[0].name}")
    return wheels[0]


def _make_venv(venv_dir: Path, *, system_site_packages: bool = False) -> Path:
    venv.EnvBuilder(with_pip=True, system_site_packages=system_site_packages).create(venv_dir)
    return _venv_python(venv_dir)


def _install_into_venv(py: Path, specs: list[str], *, cwd: Path, env: dict[str, str],
                       pip_args: list[str]) -> None:
    cmd = [str(py), "-m", "pip", "install", *pip_args, *specs]
    _run(cmd, cwd=cwd, env=env)


def _exercise_isolated_service(scripts_dir: Path, *, workdir: Path, env: dict[str, str], label: str) -> None:
    cli = scripts_dir / ("metrideck.exe" if os.name == "nt" else "metrideck")
    proc = subprocess.Popen(
        [str(cli), "service", "--fake", "--no-tray", "--idle-minutes", "1"],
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
                raise RuntimeError(f"metrideck service exited early ({proc.returncode}):\n{out}\n{err}")
            st = _run([str(cli), "service", "--status"], cwd=workdir, env=env, check=False)
            if st.returncode == 0:
                status_data = json.loads(st.stdout)
                break
            time.sleep(0.2)
        if status_data is None:
            raise TimeoutError("metrideck service did not report ready within 15 s")

        # Exercise CLI talking to the isolated fake service (without --fake on `metrideck`)
        info = _run([str(cli), "--json", "info"], cwd=workdir, env=env)
        payload = json.loads(info.stdout)
        model = payload.get("identity", {}).get("model") or payload.get("model")
        if model != "DSO2D15":
            raise AssertionError(f"Unexpected `metrideck --json info` payload via service: {payload}")

        _run([str(cli), "service", "--stop"], cwd=workdir, env=env)
        proc.wait(timeout=15)
        if proc.returncode != 0:
            raise AssertionError(f"metrideck service exited with {proc.returncode} after --stop")
    finally:
        if proc.poll() is None:
            _run([str(cli), "service", "--stop", "--force"], cwd=workdir, env=env, check=False)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    print(f"[ok] {label}: isolated metrideck service start, status, CLI query, and stop passed")


def _exercise_io_board(cli: Path, py: Path, *, workdir: Path, env: dict[str, str]) -> None:
    """A board from a description file, simulated: nothing of it may need pyserial."""
    profiles = Path(env["METRIDECK_PROFILES_DIR"])
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "smoke_board.yaml").write_text(IO_BOARD, encoding="utf-8")
    help_text = _run([str(cli), "io", "--help"], cwd=workdir, env=env).stdout
    for command in ("set", "read", "safe", "check"):
        assert command in help_text, f"`metrideck io --help` does not name `{command}`:\n{help_text}"
    board = """
import importlib.util
from metrideck import open_instrument
assert importlib.util.find_spec("serial") is None, "the CLI-only venv must not have pyserial"
with open_instrument("smoke-board", fake=True) as io:
    io.set("relay", "on")
    assert io.read("relay").value == "on"
    assert io.read("t_board").unit == "degC"
    assert [r.outcome for r in io.safe_state()] == ["confirmed"], io.last_stop
    assert io.read("relay").value == "off"
"""
    _run([str(py), "-c", board], cwd=workdir, env=env)
    print("[ok] cli-only: simulated I/O board from a description file passed, without pyserial")


def _smoke_cli_only(wheel: Path, repo_root: Path, temp_root: Path, *, pip_args: list[str]) -> None:
    sandbox = temp_root / "cli_only"
    venv_dir = sandbox / "venv"
    workdir = sandbox / "work"
    workdir.mkdir(parents=True)
    env = _isolated_env(sandbox)

    py = _make_venv(venv_dir)
    _install_into_venv(py, [str(wheel), "pytest>=8"], cwd=workdir, env=env, pip_args=pip_args)
    scripts = _venv_scripts(venv_dir)
    cli = scripts / ("metrideck.exe" if os.name == "nt" else "metrideck")

    # 1. Verify import path is inside the clean venv (outside repo checkout), PySide6 is absent,
    #    and headless report dependencies import without PySide6.
    check_import = f"""
import importlib.util, pathlib, metrideck
import xlsxwriter, platformdirs, send2trash
import metrideck.records.report
pkg = pathlib.Path(metrideck.__file__).resolve()
repo = pathlib.Path({str(repo_root)!r}).resolve()
venv_dir = pathlib.Path({str(venv_dir)!r}).resolve()
assert venv_dir in pkg.parents, f"Expected package inside venv, got {{pkg}}"
assert repo not in pkg.parents, f"Package leaked from checkout: {{pkg}}"
assert importlib.util.find_spec("PySide6") is None, "CLI-only venv must not have PySide6"
print("import ok:", pkg)
"""
    _run([str(py), "-c", check_import], cwd=workdir, env=env)

    # 2. Simulated CLI info + `metrideck --demo` refusal without GUI extras + capture + offline analysis
    for info_cmd in ([str(cli), "--json", "--fake", "info"], [str(py), "-m", "metrideck", "--json", "--fake", "info"]):
        info = _run(info_cmd, cwd=workdir, env=env)
        info_json = json.loads(info.stdout)
        assert info_json["identity"]["model"] == "DSO2D15"

    demo_dir = Path(env["METRIDECK_DEMO_DIR"])
    demo_res = _run([str(cli), "--demo"], cwd=workdir, env=env, check=False)
    assert demo_res.returncode == 2, (
        f"Expected exit 2 for `metrideck --demo` in CLI-only venv, got {demo_res.returncode}: {demo_res.stderr}"
    )
    assert "metrideck[gui]" in demo_res.stderr, f"Expected `metrideck[gui]` hint in stderr: {demo_res.stderr}"
    assert "Traceback" not in demo_res.stderr, f"Unexpected traceback in stderr: {demo_res.stderr}"
    assert not demo_dir.exists() or not any(demo_dir.iterdir()), (
        f"METRIDECK_DEMO_DIR must remain empty when GUI extras are absent: {demo_dir}"
    )

    npz_path = workdir / "sim_capture.npz"
    csv_path = workdir / "sim_capture.csv"
    _run([str(cli), "--fake", "capture", "--npz", str(npz_path), "--csv", str(csv_path)], cwd=workdir, env=env)
    assert npz_path.is_file() and csv_path.is_file()

    verify_npz = f"""
from metrideck import Capture
cap = Capture.load({str(npz_path)!r})
assert cap.fresh is True, f"Expected fresh=True, got {{cap.fresh!r}}"
assert cap.ch1 is not None and len(cap.ch1.volts) > 0
"""
    _run([str(py), "-c", verify_npz], cwd=workdir, env=env)

    for args in (
        ["--json", "find", "ch1", "pulses", "width_lt=20u", "--from", str(npz_path)],
        ["--json", "stats", "ch1", "periods", "--from", str(npz_path)],
        ["--json", "spectrum", "ch1", "--from", str(npz_path)],
        ["--json", "--fake", "lcr", "measure"],
        ["--json", "--fake", "lcr", "sweep", "--freqs", "100,1000,10000"],
    ):
        res = _run([str(cli), *args], cwd=workdir, env=env)
        json.loads(res.stdout)

    print("[ok] cli-only: simulated capture, OpenLCR measure/sweep, and offline find/stats/spectrum passed")

    _exercise_io_board(cli, py, workdir=workdir, env=env)

    # 3. Isolated service check in CLI-only environment (headless, no PySide6)
    _exercise_isolated_service(scripts, workdir=workdir, env=env, label="cli-only")

    # 4. Installed pytest fixture (`pytest11` entry point) outside checkout
    test_file = workdir / "test_installed_scope_fixture.py"
    test_file.write_text(
        "def test_installed_scope_fixture(scope):\n"
        "    scope.ch1.set(enabled=True, scale=2, offset=0, coupling='DC')\n"
        "    scope.timebase.scale = 500e-6\n"
        "    scope.trigger.edge(source=1, level=2.5, slope='rise')\n"
        "    scope.check(1, 'freq', 990, 1010)\n"
        "    cap = scope.capture()\n"
        "    assert cap.fresh is True\n",
        encoding="utf-8",
    )
    _run(
        [str(py), "-m", "pytest", str(test_file), "-v", "--metrideck-fake", "--metrideck-artifacts", str(workdir / "artifacts")],
        cwd=workdir,
        env=env,
    )
    print("[ok] cli-only: installed pytest `scope` fixture passed")


def _smoke_desktop_extra(wheel: Path, repo_root: Path, temp_root: Path, *, pip_args: list[str]) -> None:
    sandbox = temp_root / "desktop_gui"
    venv_dir = sandbox / "venv"
    workdir = sandbox / "work"
    workdir.mkdir(parents=True)
    env = _isolated_env(sandbox)

    py = _make_venv(venv_dir)
    _install_into_venv(py, [f"{wheel}[gui]"], cwd=workdir, env=env, pip_args=pip_args)
    scripts = _venv_scripts(venv_dir)

    suffix = ".exe" if os.name == "nt" else ""
    for name in ("metrideck", "metrideck-gui"):
        launcher = scripts / f"{name}{suffix}"
        if not launcher.is_file():
            raise AssertionError(f"Expected launcher script missing in desktop venv: {launcher}")

    # Launcher CLI help checks
    _run([str(py), "-m", "metrideck.desk", "--help"], cwd=workdir, env=env)
    _run([str(py), "-m", "metrideck", "--help"], cwd=workdir, env=env)

    # Full offscreen desktop demo + packaged Help + Copy diagnostics + Excel report check
    desktop_script = f"""
import importlib.resources, pathlib, time, zipfile
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication, QPushButton, QTextBrowser

import metrideck
from metrideck.desk import launch, window

pkg = pathlib.Path(metrideck.__file__).resolve()
repo = pathlib.Path({str(repo_root)!r}).resolve()
venv_dir = pathlib.Path({str(venv_dir)!r}).resolve()
assert venv_dir in pkg.parents, f"Expected package inside venv, got {{pkg}}"
assert repo not in pkg.parents, f"Package leaked from checkout: {{pkg}}"

# Verify packaged resources exist via importlib.resources
desk_res = importlib.resources.files("metrideck.desk")
assert desk_res.joinpath("metrideck.ico").is_file()
assert desk_res.joinpath("help.html").is_file()
assert window._help_file_path().is_file()

errors = []

def spin_until(predicate, description, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise TimeoutError("Timed out waiting for " + description)

def exercise(win):
    cfg = win.config
    try:
        # 1. Verify installed Help -> User guide works outside the checkout
        dlg = win.show_help()
        try:
            browser = dlg.findChild(QTextBrowser)
            assert browser is not None
            guide = browser.toPlainText()
            assert "metrideck --demo" in guide
            assert "WinUSB" in guide
            assert "Copy diagnostics" in guide
            assert "Rollback WinUSB driver" in guide
        finally:
            dlg.close()

        # 2. Verify status connects to isolated fake service and Copy diagnostics is sanitized
        spin_until(lambda: win.desk_status.text() == "Free", "simulator connection")
        win.copy_diagnostics()
        diag = QApplication.clipboard().text()
        assert "MetriDeck version:" in diag
        assert "Connection: available" in diag
        assert str(venv_dir) not in diag
        assert "FAKE0001" not in diag

        # 3. Verify ADR-001 eight-tab workspace split and capture simulated waveform in demo mode
        assert [win.tabs.tabText(i).replace("&&", "&") for i in range(win.tabs.count())] == [
            "Waveforms", "Meters", "Supplies & Loads", "I/O", "Log", "Analyse", "Report", "Library"
        ]
        assert set(win.instruments_page.panels) == set(["hantek"])
        assert set(["fluke123", "fluke199c", "openlcr"]) <= set(win.meters_page.panels)
        assert set(["spd3303x", "sdl1020x"]) <= set(win.supplies_page.panels)
        assert set(["fixture", "relays"]) <= set(win.io_page.panels)
        capture = win.capture_tab
        saved = []
        capture.capture_saved.connect(saved.append)
        spin_until(capture.capture_button.isEnabled, "Capture button to become enabled")
        capture.capture_button.click()
        spin_until(lambda: bool(saved), "simulated capture to finish saving")
        assert saved[0].npz.is_file()

        # 4. Open glitch sample -> Analyse -> Find pulses < 20u -> export Excel report
        sample_btn = next(b for b in win.findChildren(QPushButton) if b.text() == "Open glitch sample")
        sample_btn.click()
        spin_until(lambda: win.tabs.currentWidget() is win.analyse_tab, "Analyse tab")
        analyse = win.analyse_tab
        sample = win.current_record
        assert sample is not None and sample.name == "Demo glitch"
        spin_until(lambda: analyse.run_button.isEnabled() and analyse._rec is not None
                   and analyse._rec.npz == sample.npz and not win.lister.busy(), "glitch sample to load")
        analyse.select_tool("events")
        analyse.kind_combo.setCurrentIndex(analyse.kind_combo.findData("pulses"))
        analyse.fields["pulses"]["width_lt"].setText("20u")
        analysed = []
        analyse.analysed.connect(analysed.append)
        analyse.run_button.click()
        spin_until(lambda: bool(analysed), "glitch analysis to finish")
        result = analysed[0]
        assert not result.error, result.error
        assert result.events is not None and len(result.events) == 1, result.events
        assert abs(result.events[0].width - 10e-6) < 1e-9, result.events[0]

        report = win.report_tab
        win.tabs.setCurrentWidget(report)
        spin_until(lambda: report.capture_list.count() >= 2 and report.export_button.isEnabled(),
                   "report selection to load")
        for i in range(report.capture_list.count()):
            item = report.capture_list.item(i)
            item.setCheckState(Qt.Checked if "Demo glitch" in item.text() else Qt.Unchecked)
        report.export_button.click()
        spin_until(lambda: report._folder is not None and not report._tasks, "Excel export")
        xlsx_files = list(cfg.reports_dir.rglob("*.xlsx"))
        assert len(xlsx_files) == 1
        with zipfile.ZipFile(xlsx_files[0]) as zf:
            assert "xl/workbook.xml" in zf.namelist()
    except Exception as error:
        errors.append(error)
    finally:
        win.close()

class SmokeWindow(window.MainWindow):
    def show(self):
        super().show()
        QTimer.singleShot(0, lambda: exercise(self))

window.MainWindow = SmokeWindow
assert launch.main(["metrideck", "--demo"]) == 0
if errors:
    raise errors[0]
print("desktop demo + installed help + report export ok")
"""
    _run([str(py), "-c", desktop_script], cwd=workdir, env=env)
    print("[ok] desktop-gui: installed MetriDeck demo, Help guide, diagnostics, and Excel export passed")

    _exercise_isolated_service(scripts, workdir=workdir, env=env, label="desktop-gui")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify built wheel and sdist in clean isolated environments.")
    parser.add_argument("--dist", type=Path, default=Path("dist"), help="Directory containing built .whl and .tar.gz")
    parser.add_argument("--pip-find-links", type=Path, default=None,
                        help="Optional local wheelhouse directory passed to pip --find-links")
    parser.add_argument("--offline", action="store_true",
                        help="Pass --no-index and --no-build-isolation to pip (requires --pip-find-links)")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    dist_dir = args.dist.resolve()
    wheels = sorted(dist_dir.glob("*.whl"))
    sdists = sorted(dist_dir.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise SystemExit(f"Expected exactly 1 wheel and 1 sdist in {dist_dir}, found {len(wheels)} whl, {len(sdists)} tar.gz")
    wheel, sdist = wheels[0], sdists[0]

    pip_args: list[str] = []
    if args.pip_find_links is not None:
        pip_args.extend(["--find-links", str(args.pip_find_links.resolve())])
    if args.offline:
        pip_args.append("--no-index")

    _inspect_wheel(wheel)
    _inspect_sdist(sdist)

    with tempfile.TemporaryDirectory(prefix="metrideck-release-verify-") as td:
        temp_root = Path(td)
        rebuilt_dir = temp_root / "from_sdist"
        rebuilt_dir.mkdir()
        rebuilt = _build_wheel_from_sdist(sdist, rebuilt_dir, pip_args=pip_args, no_build_isolation=args.offline)
        with zipfile.ZipFile(wheel) as primary, zipfile.ZipFile(rebuilt) as from_source:
            if set(primary.namelist()) != set(from_source.namelist()):
                raise AssertionError("Primary and sdist-rebuilt wheels contain different files")
        _smoke_cli_only(wheel, repo_root, temp_root, pip_args=pip_args)
        _smoke_desktop_extra(wheel, repo_root, temp_root, pip_args=pip_args)

    print("ALL RELEASE ARTIFACT CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
