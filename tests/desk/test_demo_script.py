"""The supply and the load of the demo, and its script, with which waiting for a program and stopping it can be tried."""
from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from click.testing import CliRunner  # noqa: E402
from PySide6.QtWidgets import QLabel, QPushButton, QToolBar  # noqa: E402

from metrideck import cli  # noqa: E402
from metrideck.desk import demo, demo_script  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.drivers import loader  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.instruments.registry import HANTEK, InstrumentConfig  # noqa: E402
from metrideck.outputs.sim import SimInstrument  # noqa: E402
from metrideck.service import launch, server  # noqa: E402
from metrideck.service.client import RemoteTransport  # noqa: E402

from .looks import closes, fonts, press, says, seen  # noqa: E402,F401

SUPPLY, LOAD = demo.SIMULATED_SUPPLY.id, demo.SIMULATED_LOAD.id
KEYS = ("METRIDECK_INSTRUMENTS", "METRIDECK_SERVICE_DIR", "METRIDECK_PROFILES_DIR", "METRIDECK_DESK_CONFIG")


@pytest.fixture
def owner(tmp_path, monkeypatch):
    """What belongs to the person who starts the demo. `owner()`: all of it, as it is now."""
    root = tmp_path / "owner"
    for name in ("service", "profiles"):
        (root / name).mkdir(parents=True)
    (root / "instruments.json").write_text(
        '{"format": 1, "instruments": [{"id": "spd3303x", "model": "siglent-spd3303x", "address": "tcp://192.168.1.50:5025"}]}',
        encoding="utf-8")
    theirs = (Path(loader.__file__).parent / "profiles" / "siglent_spd3303x.yaml").read_text(encoding="utf-8")
    (root / "profiles" / "mine.yaml").write_text(theirs.replace("id: siglent-spd3303x", "id: my-supply"), encoding="utf-8")
    (root / "desk.json").write_text("{}", encoding="utf-8")
    for key, name in zip(KEYS, ("instruments.json", "service", "profiles", "desk.json"), strict=True):
        monkeypatch.setenv(key, str(root / name))
    monkeypatch.setenv("METRIDECK_DEMO_DIR", str(tmp_path / "demo"))
    REGISTRY.reload()
    yield lambda: {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}
    monkeypatch.undo()
    REGISTRY.reload()


@pytest.fixture
def window(owner, qtbot):
    """The demo, as it is after its start, on the tab of the supplies and loads."""
    with demo.session() as cfg:
        win = MainWindow(cfg)
        qtbot.addWidget(win, before_close_func=lambda win: closes(qtbot, win))      # (the service still runs then)
        demo.install_controls(win)
        win.resize(1280, 800)
        win.show()
        win.tabs.setCurrentWidget(win.supplies_page)
        qtbot.waitUntil(lambda: control(SUPPLY) is not None and win.desk_status.color() == "green", timeout=20000)
        yield win


def control(ident: str) -> dict | None:
    """A supply or load, as the service says it is."""
    status = launch.fetch_status(launch.find_service(), protocol=2) or {}
    return status.get("instruments", {}).get(ident, {}).get("outputs")


def is_on(ident: str, channel: str) -> bool:
    return any(o["channel"] == channel and o["state"] == "on" for o in control(ident)["outputs"])


def script_button(win) -> QPushButton:
    return next(b for b in seen(win, QPushButton) if b.text().startswith("Demo script"))


def said(win) -> list[str]:
    """What the window has told of the script."""
    return [text for _at, text in win.messages if text.startswith("Demo script")]


def runs_with_ch1_on(qtbot, win) -> None:
    script_button(win).click()
    qtbot.waitUntil(lambda: is_on(SUPPLY, "CH1"), timeout=30000)


def run_script(*args: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([*demo_script.command(), *args], capture_output=True, text=True, timeout=60, **kw)


# ---- the supply and the load ----------------------------------------------------------------------------------------
def test_the_demo_has_a_supply_and_a_load_at_addresses_that_belong_to_nobody(owner):
    with demo.session():
        assert registry.load_instruments() == [HANTEK, *demo.DEMO_INSTRUMENTS]
        assert demo.DEMO_INSTRUMENTS[3:5] == (
            InstrumentConfig("spd3303x", "siglent-spd3303x", address="tcp://192.0.2.10:5025"),
            InstrumentConfig("sdl1020x", "siglent-sdl1020x", address="tcp://192.0.2.11:5025"))
        assert [o["channel"] for o in control(SUPPLY)["outputs"]] == ["CH1", "CH2", "CH3"]
        assert len(control(LOAD)["outputs"]) == 1


def test_nothing_of_the_owner_is_touched(owner, qtbot):
    before = owner()
    assert REGISTRY.get("my-supply") is not None
    with demo.session():
        assert not {os.environ[key] for key in KEYS} & {str(Path(os.environ["METRIDECK_DEMO_DIR"]).parent / "owner" / name)
                                                        for name in ("instruments.json", "service", "profiles", "desk.json")}
        assert Path(os.environ["METRIDECK_PROFILES_DIR"]) == demo.demo_root() / "profiles"
        assert REGISTRY.get("my-supply") is None and REGISTRY.get("siglent-spd3303x") is not None
        assert run_script("--seconds", "0.5").returncode == 0
    assert owner() == before
    assert Path(os.environ["METRIDECK_PROFILES_DIR"]).parent.name == "owner" and REGISTRY.get("my-supply") is not None


def test_ch1_is_switched_on_by_a_click_and_read_back(qtbot, window):
    panel = window.supplies_page.panels[SUPPLY]
    qtbot.waitUntil(lambda: panel._tracker.state == "verified", timeout=10000)          # it has been read, and checked
    panel._psu_controls["CH1"]["toggle"].click()
    qtbot.waitUntil(lambda: is_on(SUPPLY, "CH1"), timeout=10000)
    assert control(SUPPLY)["controller_pid"] == os.getpid(), "through the service, not a simulator of its own"
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)
    panel._psu_controls["CH1"]["off"].click()
    qtbot.waitUntil(lambda: not is_on(SUPPLY, "CH1"), timeout=10000)


def test_a_supply_that_is_added_in_the_demo_is_simulated_too(owner):
    with demo.session():
        registry.add_instrument("owon-spe6103", id="second", port="COM7")
        with contextlib.closing(RemoteTransport.connect(launch.find_service(), kind="client", share=True, protocol=2, name="test")) as connection:
            connection.reload_instruments()
        assert [o["channel"] for o in control("second")["outputs"]] == ["CH1"]


@pytest.mark.parametrize("width", [0, 1280])
def test_the_guide_can_be_read_and_leaves_the_room_to_the_pages(fonts, qtbot, window, width):  # noqa: F811
    window.setFont(fonts)
    bar = next(bar for bar in window.findChildren(QToolBar) if bar.windowTitle() == "Demo guide")
    guide = bar.findChild(QLabel)
    guide.setFont(fonts)
    window.resize(max(width, window.minimumSizeHint().width()), 800)
    qtbot.waitUntil(lambda: guide.heightForWidth(guide.width()) <= guide.height(), timeout=2000)
    assert bar.height() <= 50 and "simulated" in guide.text() and "Supplies & Loads and I/O" in guide.text()


def test_a_supply_stays_as_it_is_while_nobody_is_connected_to_it(owner, monkeypatch):
    given = {}

    class Seen(server.ScopeService):
        def __init__(self, *args, **kw) -> None:
            given.update(kw)
            super().__init__(*args, **kw)
    monkeypatch.setattr(server, "ScopeService", Seen)
    with demo.session():
        first = given["open_fluke_link"](demo.SIMULATED_SUPPLY)
        first.write("CH2:VOLTage 3.3000")
        first.close()
        assert float(given["open_fluke_link"](demo.SIMULATED_SUPPLY).query("CH2:VOLTage?")) == 3.3


# ---- the script -----------------------------------------------------------------------------------------------------
def test_the_script_switches_ch1_on_and_everything_off_at_the_end(owner):
    assert demo_script.SECONDS == 60
    with demo.session():
        done = run_script("--seconds", "2.5")
        assert done.returncode == 0, done.stderr
        lines = done.stdout.splitlines()
        assert lines[0] == "dut_power is on, and CH1 at 5 V, 0.5 A at most"
        assert 2 <= len([line for line in lines if re.fullmatch(r"CH1: \d\.\d{3} V, \d\.\d{3} A", line)]) <= 4
        assert not any(is_on(SUPPLY, ch) for ch in ("CH1", "CH2", "CH3")) and control(SUPPLY)["controller"] is None


def test_the_button_starts_it_as_a_program_of_its_own(qtbot, window):
    assert script_button(window).text() == "Demo script" and script_button(window).isEnabled()
    runs_with_ch1_on(qtbot, window)
    now = control(SUPPLY)
    ch1 = next(o for o in now["outputs"] if o["channel"] == "CH1")
    assert now["controller_name"] == "demo_script.py" and now["controller_pid"] not in (0, os.getpid())
    assert (ch1["v_set"], ch1["i_set"]) == (5.0, 0.5)
    assert script_button(window).text() == "Demo script is running" and not script_button(window).isEnabled()


def test_it_is_waited_for_or_stopped_with_the_popup(qtbot, window):
    runs_with_ch1_on(qtbot, window)
    panel = window.supplies_page.panels[SUPPLY]
    qtbot.waitUntil(lambda: "demo_script.py" in says(panel), timeout=10000)
    panel._psu_controls["CH2"]["toggle"].click()
    qtbot.waitUntil(lambda: window.busy.popup_of(SUPPLY) is not None, timeout=5000)
    popup = window.busy.popup_of(SUPPLY)
    assert "demo_script.py" in popup.text()
    press(popup, "Stop the script")
    qtbot.waitUntil(lambda: not is_on(SUPPLY, "CH1"), timeout=20000)
    qtbot.waitUntil(lambda: "CH1: is off" in popup.text(), timeout=20000)
    qtbot.waitUntil(lambda: script_button(window).text() == "Demo script", timeout=20000)


def test_leaving_the_demo_ends_it_and_asks_nothing(qtbot, window):
    runs_with_ch1_on(qtbot, window)
    pid = control(SUPPLY)["controller_pid"]
    closes(qtbot, window)
    qtbot.waitUntil(lambda: not launch.process_alive(pid), timeout=5000)
    assert not is_on(SUPPLY, "CH1") and not said(window), "that it was ended is no error"


@pytest.mark.parametrize(("code", "shown"), [
    ("import sys; print('Traceback', file=sys.stderr); sys.exit('it is raining')", ["Demo script: it is raining"]),
    ("import sys; sys.exit(3)", ["Demo script: it ended with code 3"]),
    ("import sys; print('by the way', file=sys.stderr)", []),
])
def test_what_went_wrong_with_it_is_shown(qtbot, window, monkeypatch, code, shown):
    monkeypatch.setattr(demo_script, "command", lambda: [sys.executable, "-c", code])
    script_button(window).click()
    assert not script_button(window).isEnabled()
    qtbot.waitUntil(lambda: script_button(window).isEnabled(), timeout=20000)
    assert script_button(window).text() == "Demo script" and said(window) == shown


def test_that_it_cannot_be_started_is_shown(qtbot, window, monkeypatch):
    monkeypatch.setattr(demo_script, "command", lambda: ["no-such-program"])
    script_button(window).click()
    qtbot.waitUntil(lambda: script_button(window).isEnabled(), timeout=5000)
    assert script_button(window).text() == "Demo script" and len(said(window)) == 1


# ---- it is for the demo only ----------------------------------------------------------------------------------------
def test_it_switches_nothing_on_that_is_not_the_demos(owner, make_service):
    """Somebody starts it by hand, with a real supply of the same name in the list."""
    sim = SimInstrument(REGISTRY.get("siglent-spd3303x").profile)
    make_service(None, instruments=registry.load_instruments(), open_fluke_link=lambda _config: sim.connect(),
                 endpoint_dir=Path(os.environ["METRIDECK_SERVICE_DIR"]))
    assert control(SUPPLY) is not None
    done = run_script("--seconds", "1")
    assert done.returncode != 0 and "only for the demo" in done.stderr
    assert not any(e.kind == "exec" and "ON" in e.detail for e in sim.trace) and not is_on(SUPPLY, "CH1")


def test_it_starts_no_service(owner):
    done = run_script("--seconds", "1")
    assert done.returncode != 0 and "only for the demo" in done.stderr
    assert launch.find_service() is None


def test_the_packaged_program_has_it_as_a_command_that_nobody_is_told_of(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "C:/Apps/MetriDeck/MetriDeck.exe")
    assert demo_script.command() == ["C:/Apps/MetriDeck/MetriDeck.exe", "demo-script"]
    came = []
    monkeypatch.setattr(demo_script, "main", lambda args=(): came.append(list(args)) or 3)
    assert CliRunner().invoke(cli.main, ["demo-script", "--seconds", "2"]).exit_code == 3 and came == [["--seconds", "2"]]
    assert "demo-script" not in CliRunner().invoke(cli.main, ["--help"]).output
