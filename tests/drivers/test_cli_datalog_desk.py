"""Tests for Phase 3A-1 CLI commands, Python API, Datalog integration, and Desk SCPI panels."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

import pytest
from click.testing import CliRunner

import metrideck
from metrideck.cli import main
from metrideck.datalog import CsvLogWriter, LogDefinition, LogRunner, ReadingRef, ScpiProfileSource, header_units
from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.protocols import PowerStimulus, SafeStateResult
from metrideck.drivers.scpi_profile import ScpiProfileDriver, make_fake_profile_driver
from metrideck.errors import DsoError
from metrideck.instruments.registry import InstrumentConfig
from metrideck.transport import FakeScpiTransport


# ---- Headless import purity & top-level API ------------------------------------------------------

def test_headless_core_import_never_loads_pyside6():
    code = (
        "import sys, metrideck, metrideck.drivers, metrideck.transport; "
        "assert 'PySide6' not in sys.modules, 'PySide6 leaked into core import'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_open_instrument_fake_context_manager():
    with metrideck.open_instrument("siglent-spd3303x", fake=True) as psu:
        assert isinstance(psu, PowerStimulus)
        psu.set_voltage("CH1", 5.0)
        psu.set_current("CH1", 0.4)
        psu.set_output("CH1", True)
        rd = psu.read_output("CH1")
        assert rd.output_on is True
        assert rd.voltage_v == pytest.approx(5.0, abs=0.05)


# ---- CLI commands --------------------------------------------------------------------------------

def test_cli_drivers_list_json():
    runner = CliRunner()
    res = runner.invoke(main, ["--json", "drivers", "list"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    ids = {row["id"] for row in data}
    assert {"owon-xdm1041", "siglent-sdm3045x", "siglent-spd3303x", "owon-spe6103", "siglent-sdl1020x"} <= ids
    for row in data:
        if row["id"] == "owon-xdm1041":
            assert row["tested_firmware"] is None


def test_cli_meter_read_and_watch_fake():
    runner = CliRunner()
    res = runner.invoke(main, ["--json", "meter", "read", "owon-xdm1041", "--field", "vdc", "--field", "freq", "--fake"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["readings"]["vdc"]["value"] == pytest.approx(3.301, rel=1e-4)
    assert payload["readings"]["freq"]["value"] == pytest.approx(1000.0, rel=1e-5)

    res_w = runner.invoke(
        main,
        ["--json", "meter", "watch", "owon-xdm1041", "--field", "vdc", "--count", "2", "--interval", "0", "--fake"],
    )
    assert res_w.exit_code == 0, res_w.output
    lines = [json.loads(line) for line in res_w.output.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["value"] == pytest.approx(3.301, rel=1e-4)


def test_cli_psu_set_status_off_and_dmm_guard_fake():
    runner = CliRunner()
    r_set = runner.invoke(
        main,
        ["--json", "psu", "set", "siglent-spd3303x", "--ch", "CH1", "--voltage", "5.0", "--current", "0.5", "--on", "--fake"],
    )
    assert r_set.exit_code == 0, r_set.output
    d_set = json.loads(r_set.output)
    assert d_set["output_on"] is True
    assert d_set["voltage_v"] == pytest.approx(5.0, abs=0.05)

    r_st = runner.invoke(main, ["--json", "psu", "status", "siglent-spd3303x", "--ch", "CH1", "--fake"])
    assert r_st.exit_code == 0, r_st.output

    r_off = runner.invoke(main, ["--json", "psu", "off", "siglent-spd3303x", "--fake"])
    assert r_off.exit_code == 0, r_off.output
    assert json.loads(r_off.output)["safe_state"] is True

    # L8: psu off on a DMM target must fail cleanly instead of claiming outputs turned OFF
    r_bad = runner.invoke(main, ["psu", "off", "owon-xdm1041", "--fake"])
    assert r_bad.exit_code != 0


def _sim_cli(monkeypatch, model: str, **state):
    """The CLI on one simulated instrument that keeps its state from command to command."""
    sim = make_fake_profile_driver(REGISTRY.get(model).profile)
    for ch, values in state.items():
        sim._fake_state["channels"][ch].update(values) if ch in sim._fake_state["channels"] else \
            sim._fake_state.update({ch: values})
    monkeypatch.setattr(REGISTRY, "open_driver", lambda *_a, **_k: sim)

    def run(*args: str):
        return CliRunner().invoke(main, ["--json", *args])
    return sim, run


def test_cli_psu_off_is_sent_before_a_refused_setting(monkeypatch):
    sim, run = _sim_cli(monkeypatch, "siglent-spd3303x", CH1={"on": True})
    res = run("psu", "set", "siglent-spd3303x", "--voltage", "40", "--off")
    assert res.exit_code == 2, res.output
    assert sim._fake_state["channels"]["CH1"]["on"] is False


def test_cli_psu_on_off_and_safe(monkeypatch):
    sim, run = _sim_cli(monkeypatch, "siglent-spd3303x", CH2={"on": True})
    channels = sim._fake_state["channels"]
    assert run("psu", "on", "siglent-spd3303x", "--channel", "CH1").exit_code == 0
    assert channels["CH1"]["on"] is True
    assert run("psu", "off", "siglent-spd3303x", "--ch", "CH1").exit_code == 0
    assert (channels["CH1"]["on"], channels["CH2"]["on"]) == (False, True)
    res = run("psu", "safe", "siglent-spd3303x")
    assert res.exit_code == 0, res.output
    assert channels["CH2"]["on"] is False
    assert json.loads(res.output)["outputs"] == {"CH1": "confirmed", "CH2": "confirmed", "CH3": "unconfirmed"}


def test_cli_safe_fails_when_an_output_may_still_be_on(monkeypatch):
    sim, run = _sim_cli(monkeypatch, "siglent-spd3303x", CH1={"on": True})
    inner = sim.transport._handler
    sim.transport._handler = lambda cmd: None if cmd == "OUTPut CH1,OFF" else inner(cmd)
    res = run("psu", "safe", "siglent-spd3303x")
    assert res.exit_code == 2
    assert "CH1" in res.output and "may still be ON" in res.output
    assert '"safe_state": false' in res.output


def test_cli_psu_status_shows_a_live_output_whose_measurement_fails(monkeypatch):
    sim, run = _sim_cli(monkeypatch, "siglent-spd3303x", CH1={"on": True})
    inner = sim.transport._handler

    def handler(cmd):
        if cmd == "MEASure:VOLTage? CH1":
            raise DsoError("no answer")
        return inner(cmd)

    sim.transport._handler = handler
    res = run("psu", "status", "siglent-spd3303x")
    assert res.exit_code == 2
    row = json.loads(res.output.splitlines()[0])["channels"]["CH1"]
    assert (row["output_on"], row["error"]) == (True, "no answer")


def test_cli_psu_set_switches_off_again_when_it_fails_after_switching_on(monkeypatch):
    sim, run = _sim_cli(monkeypatch, "siglent-spd3303x")
    inner = sim.transport._handler

    def handler(cmd):
        if cmd == "MEASure:VOLTage? CH1":
            raise DsoError("no answer")
        return inner(cmd)

    sim.transport._handler = handler
    assert run("psu", "set", "siglent-spd3303x", "--on").exit_code == 2
    assert "OUTPut CH1,ON" in sim.transport.commands
    assert sim._fake_state["channels"]["CH1"]["on"] is False


def test_cli_load_group(monkeypatch):
    sim, run = _sim_cli(monkeypatch, "siglent-sdl1020x")
    res = run("load", "set", "siglent-sdl1020x", "--mode", "CR", "--level", "50", "--on")
    assert res.exit_code == 0, res.output
    assert (sim._fake_state["load_mode"], sim._fake_state["load_on"]) == ("CR", True)
    status = json.loads(run("load", "status", "siglent-sdl1020x").output)
    assert (status["input_on"], status["mode"], status["level_set"]) == (True, "CR", 50.0)
    assert run("load", "off", "siglent-sdl1020x").exit_code == 0
    assert sim._fake_state["load_on"] is False
    assert run("load", "on", "siglent-sdl1020x").exit_code == 0
    assert run("load", "safe", "siglent-sdl1020x").exit_code == 0
    assert sim._fake_state["load_on"] is False


@pytest.mark.parametrize(("group", "model"), [("psu", "siglent-sdl1020x"), ("load", "siglent-spd3303x")])
def test_cli_psu_and_load_refuse_each_others_instruments(group, model):
    res = CliRunner().invoke(main, [group, "status", model, "--fake"])
    assert res.exit_code == 2
    assert "not a" in res.output


def test_cli_instruments_add_address_option_list_and_remove(tmp_path, monkeypatch):
    """L8: Supports both positional tcp:// and explicit --address / --option flags."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    runner = CliRunner()
    r_add = runner.invoke(
        main,
        ["instruments", "add", "siglent-spd3303x", "--address", "tcp://192.168.1.99:5025", "--option", "timeout_ms=2500"],
    )
    assert r_add.exit_code == 0, r_add.output
    assert "tcp://192.168.1.99:5025" in r_add.output

    r_list = runner.invoke(main, ["instruments", "list"])
    assert r_list.exit_code == 0, r_list.output
    assert "siglent-spd3303x" in r_list.output
    assert "tcp://192.168.1.99:5025" in r_list.output

    r_rm = runner.invoke(main, ["instruments", "remove", "siglent-spd3303x"])
    assert r_rm.exit_code == 0, r_rm.output


# ---- Datalog integration -------------------------------------------------------------------------

def test_scpi_profile_source_queries_only_requested_field_and_logs_rows(tmp_path):
    """H3: Asking ScpiProfileSource for ['primary'] sends ONLY 1 query (never cycles all 6 DMM functions)."""
    from datetime import datetime, timezone

    profile = REGISTRY.get("owon-xdm1041").profile
    assert profile is not None
    drv = make_fake_profile_driver(profile)
    try:
        src = ScpiProfileSource(drv, "dmm1")
        drv.transport.commands.clear()
        vals = src.read(["primary"])
        assert vals["primary"][0] == pytest.approx(3.301, rel=1e-4)
        assert drv.transport.commands == ["MEAS1?"], f"expected single MEAS1? query, got {drv.transport.commands}"

        defn = LogDefinition(
            name="scpi-test",
            readings=(ReadingRef("dmm1", "primary"),),
            interval_s=0.2,
            max_rows=2,
        )
        sources = {"dmm1": src}
        writer = CsvLogWriter(
            tmp_path,
            defn,
            sources,
            started=datetime.now(timezone.utc),
            units=header_units(defn, sources),
        )
        runner = LogRunner(defn, sources, writer)
        ending = runner.run()
        assert ending == "rows"
        text = writer.csv_path.read_text(encoding="utf-8")
        assert len(text.strip().splitlines()) == 3
        assert "dmm1.primary" in text
        assert "3.301" in text
    finally:
        drv.close()


# ---- Desk integration (offscreen Qt) -------------------------------------------------------------

def test_desk_scpi_panel_meter_psu_load_and_profile_limits(qtbot):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QThreadPool

    from metrideck.desk.scpi_panel import ScpiInstrumentPanel

    # 1. Scalar meter panel
    meter_cfg = InstrumentConfig("owon1", "owon-xdm1041", port="COM9")
    meter_panel = ScpiInstrumentPanel(meter_cfg, fake=True)
    qtbot.addWidget(meter_panel)
    received: list[dict] = []
    meter_panel.readings_updated.connect(received.append)
    meter_panel.read_button.click()
    qtbot.waitUntil(lambda: bool(received), timeout=5000)
    assert "primary" in received[-1]
    assert received[-1]["primary"][0] == pytest.approx(3.301, rel=1e-4)
    meter_panel._field_buttons["vdc"].click()
    meter_panel.read_button.click()
    qtbot.waitUntil(lambda: "vdc" in received[-1], timeout=5000)
    meter_panel.apply_theme(False)
    meter_panel.apply_theme(True)
    meter_panel.shutdown()

    # 2. Power supply panel + profile spinbox limits (M7) + Safe State button
    psu_cfg = InstrumentConfig("spd1", "siglent-spd3303x", port=None, address="tcp://192.168.1.50:5025")
    psu_panel = ScpiInstrumentPanel(psu_cfg, fake=True)
    qtbot.addWidget(psu_panel)
    assert psu_panel._psu_controls["CH1"]["v_spin"].maximum() == pytest.approx(32.0)
    assert psu_panel._psu_controls["CH1"]["i_spin"].maximum() == pytest.approx(3.2)

    psu_msgs: list[str] = []
    psu_panel.message.connect(psu_msgs.append)
    psu_panel.request_psu_output("CH1", True)
    qtbot.waitUntil(lambda: psu_panel._psu_controls["CH1"]["state"].text() == "ON", timeout=5000)
    assert psu_panel.safe_state_button is not None
    psu_panel.safe_state_button.click()
    qtbot.waitUntil(lambda: psu_panel._psu_controls["CH1"]["state"].text() == "OFF", timeout=5000)
    assert any("safe state" in m.lower() for m in psu_msgs)
    psu_panel.shutdown()

    # 3. Electronic load panel + dynamic mode spinbox limits (H4 & M7)
    load_cfg = InstrumentConfig("sdl1", "siglent-sdl1020x", port=None, address="tcp://192.168.1.60:5025")
    load_panel = ScpiInstrumentPanel(load_cfg, fake=True)
    qtbot.addWidget(load_panel)
    assert load_panel._load_level_spin.maximum() == pytest.approx(30.0)
    assert load_panel._load_level_spin.suffix() == " A"
    load_panel._load_mode_combo.setCurrentText("CV")
    assert load_panel._load_level_spin.maximum() == pytest.approx(150.0)
    assert load_panel._load_level_spin.suffix() == " V"
    load_panel._load_level_spin.setValue(12.0)
    load_panel.request_load_apply()
    qtbot.waitUntil(lambda: "V" in load_panel._load_readout_label.text() and "–" not in load_panel._load_readout_label.text(), timeout=5000)
    load_panel.shutdown()

    assert QThreadPool.globalInstance().waitForDone(10_000)


def test_desk_scpi_panel_safe_state_never_dropped_during_busy_poll_and_toggle_reverts_on_error(qtbot):
    """C1 & H5: Clicking Safe State while a poll is in flight MUST queue & run; failed toggle reverts UI."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QThreadPool

    from metrideck.desk.scpi_panel import ScpiInstrumentPanel

    profile = REGISTRY.get("siglent-spd3303x").profile
    assert profile is not None
    entered = threading.Event()
    release = threading.Event()
    fail_on = False
    state = {"CH1": True, "CH2": True}

    def gated_handler(cmd: str) -> str | None:
        if cmd == "MEASure:VOLTage? CH1":
            entered.set()
            release.wait(timeout=5.0)
            return "5.000"
        if cmd == "OUTPut CH1,ON" and fail_on:
            raise DsoError("relay refused")
        if cmd == "OUTPut CH1,OFF":
            state["CH1"] = False
            return None
        if cmd == "OUTPut CH2,OFF":
            state["CH2"] = False
            return None
        if cmd == "SYSTem:STATus?":
            reg = (0x10 if state["CH1"] else 0) | (0x20 if state["CH2"] else 0)
            return f"0x{reg:04x}"
        if cmd.endswith("?"):
            return "5.000"
        return None

    drv = ScpiProfileDriver(profile, FakeScpiTransport(gated_handler), sleep=lambda _s: None)
    cfg = InstrumentConfig("spd1", "siglent-spd3303x", port=None, address="tcp://192.168.1.50:5025")
    panel = ScpiInstrumentPanel(cfg, driver=drv)
    qtbot.addWidget(panel)

    # Trigger a slow background poll, wait until it's mid-flight, then queue Output ON AND click Safe State (B1)!
    panel.start_polling(1.0)
    panel._on_poll_tick()
    assert entered.wait(timeout=5.0), "poll never entered transport"
    panel._psu_controls["CH1"]["toggle"].setChecked(True)
    panel.request_psu_output("CH1", True)  # queued behind the in-flight poll
    panel.safe_state_button.click()        # MUST cancel the queued Output ON and turn both channels OFF
    release.set()

    # Safe state MUST execute immediately after the poll completes; CH1 must NEVER be turned back ON!
    qtbot.waitUntil(lambda: state["CH1"] is False and state["CH2"] is False, timeout=5000)
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)
    assert "OUTPut CH1,ON" not in drv.transport.commands
    assert panel._psu_controls["CH1"]["toggle"].isChecked() is False
    # Polling resumes cleanly after Safe State (Non-blocking #1)
    assert panel._poll_timer.isActive() is True
    panel.stop_polling()

    # Now test failed toggle reverts checkbox back to False (C1)
    fail_on = True
    panel._psu_controls["CH1"]["toggle"].setChecked(True)
    panel.request_psu_output("CH1", True)
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)
    assert panel._psu_controls["CH1"]["toggle"].isChecked() is False

    # Shutdown closes cleanly without leaking (H5)
    panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)
    drv.close()


class _SpdOutputs:
    """A simulated SPD3303X with every output ON, opened by the panel itself through the registry.

    `hold("read")` blocks the panel's next channel read, `hold("connect")` its next connect, so a test can
    click and close while that work is still running."""

    def __init__(self, monkeypatch) -> None:
        self.on = dict.fromkeys(("CH1", "CH2", "CH3"), True)
        self.entered, self.release = threading.Event(), threading.Event()
        self.opened: list[ScpiProfileDriver] = []
        self._hold = ""
        monkeypatch.setattr(REGISTRY, "open_driver", self._open)

    def hold(self, where: str) -> None:
        self._hold = where

    def _wait_if_held(self, where: str) -> None:
        if self._hold == where:
            self._hold = ""
            self.entered.set()
            assert self.release.wait(timeout=10.0)

    def _open(self, *_args, **_kwargs) -> ScpiProfileDriver:
        self._wait_if_held("connect")
        drv = ScpiProfileDriver(REGISTRY.get("siglent-spd3303x").profile, FakeScpiTransport(self._reply),
                                sleep=lambda _s: None)
        self.opened.append(drv)
        return drv

    def _reply(self, cmd: str) -> str | None:
        if cmd.startswith("OUTPut "):
            ch, state = cmd.removeprefix("OUTPut ").split(",")
            self.on[ch] = state == "ON"
            return None
        if cmd == "SYSTem:STATus?":
            return f"0x{(0x10 if self.on['CH1'] else 0) | (0x20 if self.on['CH2'] else 0):04x}"
        if cmd.startswith("MEASure:VOLTage?"):
            self._wait_if_held("read")
        return "5.000" if cmd.endswith("?") else None


@pytest.fixture
def spd_panel(qtbot, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QThreadPool

    from metrideck.desk.scpi_panel import ScpiInstrumentPanel

    spd = _SpdOutputs(monkeypatch)
    panel = ScpiInstrumentPanel(
        InstrumentConfig("spd1", "siglent-spd3303x", port=None, address="tcp://192.168.1.50:5025"))
    qtbot.addWidget(panel)
    yield spd, panel
    spd.release.set()
    panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)


@pytest.mark.parametrize("busy_with", ["read", "connect"])
def test_desk_scpi_panel_closed_while_busy_still_runs_a_clicked_safe_state(qtbot, spd_panel, busy_with):
    spd, panel = spd_panel
    spd.hold(busy_with)
    panel.request_psu_read("CH1")
    assert spd.entered.wait(timeout=5.0)
    panel.safe_state_button.click()

    assert panel.shutdown() is False, "the window must wait for the safe state"
    assert panel.shutdown() is False, "asked again by the window's retry timer"
    with qtbot.waitSignal(panel.saves_finished, timeout=5000):
        spd.release.set()

    assert not any(spd.on.values())
    assert panel.shutdown() is True
    assert panel._driver is None, "the connection is closed once the outputs are off"


def test_desk_scpi_panel_closed_before_a_started_safe_state_runs_still_turns_outputs_off(qtbot, spd_panel):
    spd, panel = spd_panel
    with panel._driver_lock:                     # the safe state is with the thread pool, not yet at the supply
        panel.safe_state_button.click()
        assert panel.shutdown() is False
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)

    assert not any(spd.on.values())
    assert panel._driver is None


def test_desk_scpi_panel_closed_while_busy_drops_queued_output_on(qtbot, spd_panel):
    spd, panel = spd_panel
    spd.on = dict.fromkeys(spd.on, False)
    spd.hold("read")
    panel.request_psu_read("CH1")
    assert spd.entered.wait(timeout=5.0)
    panel.safe_state_button.click()
    panel.request_psu_output("CH1", True)        # clicked after Safe State, then the panel is closed

    panel.shutdown()
    spd.release.set()
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)

    assert not any(spd.on.values())


def test_desk_scpi_panel_reports_a_safe_state_that_fails_after_closing(qtbot, spd_panel, monkeypatch):
    spd, panel = spd_panel
    messages: list[str] = []
    panel.message.connect(messages.append)

    def refuse(_self) -> None:
        raise DsoError("relay refused")

    monkeypatch.setattr(ScpiProfileDriver, "safe_state", refuse)
    with panel._driver_lock:
        panel.safe_state_button.click()
        panel.shutdown()
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)

    assert any("relay refused" in m for m in messages)


def test_desk_add_dialog_tcp_model_and_meters_page(qtbot, tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QThreadPool

    from metrideck.desk.add_instrument import AddInstrumentDialog
    from metrideck.desk.config import DeskConfig
    from metrideck.desk.library import Library
    from metrideck.desk.meters_page import MetersPage
    from metrideck.desk.scpi_panel import ScpiInstrumentPanel
    from metrideck.instruments import registry

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "svc"))

    dialog = AddInstrumentDialog(list_ports=lambda: [])
    qtbot.addWidget(dialog)
    idx = dialog.model_combo.findData("siglent-spd3303x")
    assert idx >= 0
    dialog.model_combo.setCurrentIndex(idx)
    assert dialog._port_label.text() == "Address"
    dialog.port_combo.setCurrentText("tcp://192.168.1.77:5025")
    done: list[str] = []
    dialog.change_finished.connect(done.append)
    dialog.add_button.click()
    qtbot.waitUntil(lambda: bool(done), timeout=10000)

    loaded = registry.load_instruments()
    assert any(c.model == "siglent-spd3303x" and c.address == "tcp://192.168.1.77:5025" for c in loaded)

    lib = Library(tmp_path / "lib")
    cfg = DeskConfig(path=tmp_path / "desk.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
    page = MetersPage(lib, cfg, make_fluke_worker=lambda _c: None)
    qtbot.addWidget(page)
    assert "siglent-spd3303x" in page.panels
    assert isinstance(page.panels["siglent-spd3303x"], ScpiInstrumentPanel)
    page.shutdown()

    assert QThreadPool.globalInstance().waitForDone(10_000)


@pytest.mark.parametrize("reported", [None, [], "CH1 only", "nonsense"])
def test_cli_safe_is_an_error_without_a_result_for_every_output(monkeypatch, reported):
    """A plugin driver, or an older one, may return nothing: that is no evidence that anything is off."""
    from metrideck import cli_scpi

    class Plugin:
        channels = ("CH1", "CH2")

        def safe_state(self):
            if reported == "CH1 only":
                return [SafeStateResult("CH1", "confirmed")]
            if reported == "nonsense":
                return [SafeStateResult("CH1", "confirmed"), SafeStateResult("CH2", "maybe")]
            return reported

        def close(self) -> None: ...

    monkeypatch.setattr(cli_scpi, "_open_scpi_driver", lambda *a, **k: ("acme", Plugin()))
    res = CliRunner().invoke(main, ["--json", "psu", "safe", "acme"])
    assert res.exit_code == 2
    said = json.loads(res.output.splitlines()[0])
    assert said["safe_state"] is False
    assert said["outputs"]["CH2"] == "failed"


@pytest.mark.parametrize("outcomes", [("failed", "confirmed"), ("confirmed", "failed")])
def test_cli_safe_believes_the_worse_of_two_results_for_one_output(monkeypatch, outcomes):
    from metrideck import cli_scpi
    from metrideck.errors import SafeStateError

    class Plugin:
        channels = ("CH1",)

        def safe_state(self):
            raise SafeStateError("CH1 may still be on", [SafeStateResult("CH1", o) for o in outcomes])

        def close(self) -> None: ...

    monkeypatch.setattr(cli_scpi, "_open_scpi_driver", lambda *a, **k: ("acme", Plugin()))
    res = CliRunner().invoke(main, ["--json", "psu", "safe", "acme"])
    assert res.exit_code == 2
    assert json.loads(res.output.splitlines()[0])["outputs"] == {"CH1": "failed"}
