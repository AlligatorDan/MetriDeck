"""The supply and load panel shows what the output engine knows, and the window does not close over a live output.

One simulated instrument behind one engine, as the service has it: every panel connection is a session of its
own, and "another program" is a session with another PID on the same engine."""
from __future__ import annotations

import contextlib
import dataclasses
import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt, QThreadPool  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402
from shiboken6 import isValid  # noqa: E402

from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.scpi_panel import ScpiInstrumentPanel, urgent_pool  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.drivers.scpi_profile import LOAD_INPUT  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.errors import ControlEnded, DsoError, ServiceGone, StaleDecision  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402
from metrideck.outputs.driver import LoadDriver, LocalBackend, SupplyDriver, _VirtualClock  # noqa: E402
from metrideck.outputs.engine import OutputEngine  # noqa: E402
from metrideck.outputs.profile import compiled  # noqa: E402
from metrideck.outputs.sim import SimInstrument  # noqa: E402
from metrideck.outputs.wire import to_wire  # noqa: E402

from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_window import StubWorker  # noqa: E402

SCRIPT_PID = 4120


class _Backend(LocalBackend):
    """A session as the desktop has it through the service: `Instrument.cut` drops the connection."""

    def __init__(self, owner: "Instrument", **kw) -> None:
        self._owner = owner
        super().__init__(owner.engine, owns_engine=False, **kw)

    def _check(self) -> None:
        if self._owner.cut:
            self.lost = True
            raise ServiceGone("lost connection to the scope service")

    def view(self):
        self._check()
        return super().view()

    def status(self, **kw):
        self._check()
        return super().status(**kw)

    def apply(self, *a, **kw):
        self._check()
        return super().apply(*a, **kw)

    def apply_load(self, *a, **kw):
        self._check()
        return super().apply_load(*a, **kw)


class Instrument:
    """One simulated supply or load behind one engine. `sent`: every command that reached it; `hold(text)`
    stops the next command containing `text` until released; `fail(cmd)`: it does not get there."""

    def __init__(self, monkeypatch, model: str) -> None:
        self.profile = REGISTRY.get(model).profile
        self.sim = SimInstrument(self.profile)
        clock = _VirtualClock()
        self.engine = OutputEngine(compiled(self.profile), self.sim.connect, instrument_id=model, clock=clock,
                                   sleep=clock.sleep)
        self.cls = SupplyDriver if self.profile.archetype == "power_stimulus" else LoadDriver
        self.sent: list[str] = []
        self.gate: tuple[str, threading.Event, threading.Event] | None = None
        self.opened = 0
        self.cut = False
        self.cannot_open: Exception | None = None
        self.sim.hook = self._heard
        monkeypatch.setattr(REGISTRY, "open_driver", self._open)

    def _heard(self, cmd: str, _conn) -> None:
        self.sent.append(cmd)
        if self.gate is not None and self.gate[0] in cmd:
            _text, entered, release = self.gate
            self.gate = None
            entered.set()
            assert release.wait(10)

    def _open(self, *_a, **_k):
        if self.cannot_open is not None:
            raise self.cannot_open
        self.opened += 1
        self.cut = False
        return self.cls(self.profile, _Backend(self, name="MetriDeck"), sim=self.sim)

    def script(self, *, keep: bool = False):
        """Another program on the same instrument."""
        return self.cls(self.profile, LocalBackend(self.engine, name="python", owns_engine=False, pid=SCRIPT_PID,
                                                   keep_outputs_on=keep), sim=self.sim)

    def hold(self, text: str) -> tuple[threading.Event, threading.Event]:
        self.gate = (text, threading.Event(), threading.Event())
        return self.gate[1], self.gate[2]

    def fail(self, cmd: str, count: int = 10) -> None:
        self.sim.fail(cmd, when="before", exc=DsoError("no answer"), count=count)

    def on(self, ch: str = "CH1") -> bool:
        return self.sim.is_on(ch)

    def settings_sent(self, ch: str = "CH1") -> list[str]:
        return [c for c in self.sent if c.startswith((f"{ch}:VOLTage ", f"{ch}:CURRent "))]


def _settled(qtbot, panel) -> None:
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)


def _panel(qtbot, model: str, ident: str):
    panel = ScpiInstrumentPanel(InstrumentConfig(ident, model, address="tcp://192.168.1.50:5025"))
    panel.heard = []
    panel.message.connect(panel.heard.append)
    qtbot.addWidget(panel)
    return panel


@pytest.fixture
def spd(monkeypatch):
    inst = Instrument(monkeypatch, "siglent-spd3303x")
    yield inst
    if inst.gate is not None:
        inst.gate[2].set()
    inst.engine.close()


@pytest.fixture
def panel(qtbot, spd):
    panel = _panel(qtbot, "siglent-spd3303x", "spd1")
    yield panel
    if spd.gate is not None:
        spd.gate[2].set()
    panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000) and urgent_pool().waitForDone(10_000)


def _state(panel, ch: str = "CH1") -> str:
    return panel._psu_controls[ch]["state"].text()


def _read(qtbot, panel, ch: str | None = None) -> None:
    panel.request_psu_read(ch)
    _settled(qtbot, panel)


def _on(qtbot, panel, ch: str = "CH1") -> None:
    _read(qtbot, panel)
    panel.request_psu_output(ch, True)
    _settled(qtbot, panel)


# ---- what is shown -----------------------------------------------------------------------------------

def test_a_new_panel_does_not_claim_to_know_the_output(panel):
    assert _state(panel) == "UNKNOWN"
    assert panel.outputs_left_on() == []


def test_the_panel_shows_what_the_engine_knows(qtbot, spd, panel):
    spd.sim.press("CH1", True)
    _read(qtbot, panel, "CH1")
    assert _state(panel) == "ON"
    assert panel.outputs_left_on() == ["CH1 is ON"]
    panel._psu_controls["CH1"]["off"].click()
    _settled(qtbot, panel)
    assert not spd.on() and _state(panel) == "OFF"


def test_output_off_is_one_click_while_the_state_is_unknown(qtbot, spd, panel):
    spd.sim.press("CH1", True)
    panel._psu_controls["CH1"]["off"].click()
    _settled(qtbot, panel)
    assert not spd.on()
    assert _state(panel) == "OFF"


def test_switching_on_needs_something_to_decide_on(qtbot, spd, panel):
    panel.request_psu_output("CH1", True)
    _settled(qtbot, panel)
    assert not spd.on() and "OUTPut CH1,ON" not in spd.sent
    assert any("reading it first" in m for m in panel.heard)
    panel.request_psu_output("CH1", True)
    _settled(qtbot, panel)
    assert spd.on()


def test_switching_on_is_shown_from_the_click(qtbot, spd, panel):
    _read(qtbot, panel)
    entered, release = spd.hold("OUTPut CH1,ON")
    panel.request_psu_output("CH1", True)
    assert _state(panel) == "SWITCHING ON…"
    assert entered.wait(5)
    assert _state(panel) == "SWITCHING ON…"
    release.set()
    _settled(qtbot, panel)
    assert _state(panel) == "ON"


def test_losing_the_connection_shows_unknown_and_the_next_click_connects_again(qtbot, spd, panel):
    _on(qtbot, panel)
    assert _state(panel) == "ON"
    readings = []
    panel.readings_updated.connect(readings.append)

    spd.cut = True
    _read(qtbot, panel, "CH1")
    assert _state(panel).startswith("UNKNOWN (was ON at ")
    assert "5" not in panel._psu_controls["CH1"]["readout"].text()
    assert readings[-1]["CH1.voltage"][0] is None
    unseen = "may be ON (it can no longer be looked at)"
    assert panel.outputs_left_on() == [f"CH1 {unseen}", f"CH2 {unseen}", f"CH3 {unseen}"]

    _read(qtbot, panel, "CH1")
    assert _state(panel) == "ON", "the next click connects again"
    assert spd.opened == 2


def test_the_channel_that_cannot_report_itself_needs_a_persons_word(qtbot, spd, panel):
    _read(qtbot, panel)
    panel._psu_controls["CH3"]["toggle"].click()
    _settled(qtbot, panel)
    assert spd.on("CH3")
    assert _state(panel, "CH3") == "UNKNOWN (ON sent)"
    assert panel.outputs_left_on() == ["CH3 is ON"]

    panel._psu_controls["CH3"]["off"].click()
    _settled(qtbot, panel)
    assert _state(panel, "CH3") == "UNKNOWN (OFF sent: look at it)"
    assert panel.outputs_left_on() == ["CH3 OFF sent, not confirmed"]
    assert panel._psu_controls["CH3"]["confirm"].isVisibleTo(panel)

    panel._psu_controls["CH3"]["confirm"].click()
    _settled(qtbot, panel)
    assert _state(panel, "CH3") == "UNKNOWN (OFF sent)"
    assert panel.outputs_left_on() == []
    assert not panel._psu_controls["CH3"]["confirm"].isVisibleTo(panel)


# ---- Safe State ----------------------------------------------------------------------------------------

def test_safe_state_says_which_channel_may_still_be_on(qtbot, spd, panel):
    _on(qtbot, panel, "CH1")
    panel.request_psu_output("CH2", True)
    _settled(qtbot, panel)
    spd.fail("OUTPut CH1,OFF")
    panel.safe_state_button.click()
    _settled(qtbot, panel)
    assert not spd.on("CH2")
    _read(qtbot, panel)         # (the engine tries again by itself, on a new link: the service tells the desktop, then)
    assert (_state(panel, "CH1"), _state(panel, "CH2")) == ("ON", "OFF"), "as the supply says"
    assert any("SAFE STATE FAILED" in m and "CH1" in m and "CH2:" not in m for m in panel.heard)
    assert "CH1 is ON" in panel.outputs_left_on()


def test_after_a_safe_state_nothing_goes_on_until_it_is_enabled_again(qtbot, spd, panel):
    _on(qtbot, panel)
    panel.safe_state_button.click()
    _settled(qtbot, panel)
    assert not spd.on()
    assert any("confirmed OFF" in m and "CH3" in m and "Enable outputs again" in m for m in panel.heard)
    assert panel.rearm_button.isVisibleTo(panel)
    assert not panel._psu_controls["CH1"]["toggle"].isEnabled()

    panel.request_psu_output("CH1", True)               # refused by the engine, whatever the button says
    _settled(qtbot, panel)
    assert not spd.on()

    panel.rearm_button.click()
    _settled(qtbot, panel)
    assert not panel.rearm_button.isVisibleTo(panel)
    panel.request_psu_output("CH1", True)               # CH3 cannot say it is off: a person must, first
    _settled(qtbot, panel)
    assert not spd.on() and any("CH3" in m and "Confirm OFF" in m for m in panel.heard)
    panel.request_confirm_off("CH3")
    _settled(qtbot, panel)
    panel.request_psu_output("CH1", True)
    _settled(qtbot, panel)
    assert spd.on()


def test_a_safe_state_by_another_program_is_shown(qtbot, spd, panel):
    _on(qtbot, panel)
    spd.script().safe_state()
    _read(qtbot, panel)
    assert _state(panel) == "OFF"
    assert panel.rearm_button.isVisibleTo(panel)
    assert "python" in panel._latch_label.text()


def test_a_safe_state_while_the_panel_is_busy_does_not_wait_for_it(qtbot, spd, panel):
    _on(qtbot, panel)
    entered, release = spd.hold("MEASure:VOLTage? CH1")
    panel.request_psu_read("CH1")
    assert entered.wait(5)
    panel.request_psu_output("CH2", True)               # queued behind the read
    panel.safe_state_button.click()
    assert panel.switching_off()
    release.set()
    _settled(qtbot, panel)
    assert not spd.on("CH1") and not spd.on("CH2")
    assert "OUTPut CH2,ON" not in spd.sent


# ---- Apply sends what a person has chosen (N14) ---------------------------------------------------------

def test_the_boxes_show_the_supplys_own_settings_until_somebody_changes_them(qtbot, spd, panel):
    spd.sim.outputs["CH1"].v_set, spd.sim.outputs["CH1"].i_set = 3.3, 0.25
    boxes = panel._psu_controls["CH1"]
    _read(qtbot, panel, "CH1")
    assert (boxes["v_spin"].value(), boxes["i_spin"].value()) == (3.3, 0.25)
    boxes["v_spin"].setValue(4.0)
    _read(qtbot, panel, "CH1")
    assert boxes["v_spin"].value() == 4.0


def test_apply_with_nothing_changed_sends_nothing(qtbot, spd, panel):
    _read(qtbot, panel)
    panel._psu_controls["CH1"]["apply"].click()
    _settled(qtbot, panel)
    assert spd.settings_sent() == []
    assert any("nothing to apply" in m for m in panel.heard)


def test_apply_sends_only_the_box_that_was_changed(qtbot, spd, panel):
    spd.sim.outputs["CH1"].v_set, spd.sim.outputs["CH1"].i_set = 1.2, 0.04
    boxes = panel._psu_controls["CH1"]
    boxes["i_spin"].setValue(0.03)
    boxes["apply"].click()                              # nothing read yet: it reads first
    _settled(qtbot, panel)
    assert spd.settings_sent() == []
    boxes["apply"].click()
    _settled(qtbot, panel)
    assert spd.settings_sent() == ["CH1:CURRent 0.0300"], "the voltage is not this person's to send"
    assert spd.sim.setting("CH1") == (1.2, 0.03)


def test_apply_does_not_undo_a_setting_changed_elsewhere_since(qtbot, spd, panel):
    boxes = panel._psu_controls["CH1"]
    _read(qtbot, panel, "CH1")
    spd.sim.outputs["CH1"].v_set = 1.8
    boxes["i_spin"].setValue(0.1)
    boxes["apply"].click()
    _settled(qtbot, panel)
    assert spd.sim.setting("CH1") == (1.8, 0.1)
    assert boxes["v_spin"].value() == 1.8


def test_a_value_typed_again_is_chosen_too(qtbot, spd, panel, monkeypatch):
    _read(qtbot, panel)
    asked = []
    real = SupplyDriver.apply_output
    monkeypatch.setattr(SupplyDriver, "apply_output", lambda self, ch, **kw: (asked.append((ch, kw)),
                                                                            real(self, ch, **kw))[1])
    boxes = panel._psu_controls["CH1"]
    for box in ("v_spin", "i_spin"):
        boxes[box].lineEdit().textEdited.emit(boxes[box].text())
    boxes["apply"].click()
    _settled(qtbot, panel)
    assert [(ch, kw["volts"], kw["amps"]) for ch, kw in asked] == [("CH1", 5.0, 1.0)]
    assert spd.settings_sent() == [], "the supply has these values already: nothing is written again"


def test_apply_on_a_live_output_lowers_before_it_raises(qtbot, spd, panel):
    spd.sim.outputs["CH1"].v_set, spd.sim.outputs["CH1"].i_set = 3.3, 3.0
    _on(qtbot, panel)
    panel._psu_controls["CH1"]["v_spin"].setValue(12.0)
    panel._psu_controls["CH1"]["i_spin"].setValue(0.1)
    panel._psu_controls["CH1"]["apply"].click()
    _settled(qtbot, panel)
    assert spd.settings_sent() == ["CH1:CURRent 0.1000", "CH1:VOLTage 12.0000"]


def test_clicks_queued_behind_the_panels_own_off_still_count(qtbot, spd, panel):
    _on(qtbot, panel)
    entered, release = spd.hold("OUTPut CH1,OFF")
    panel.request_psu_output("CH1", False)
    assert entered.wait(5)
    panel.request_psu_output("CH2", True)               # decided before the panel's own OFF moved the epoch
    release.set()
    _settled(qtbot, panel)
    assert (spd.on("CH1"), spd.on("CH2")) == (False, True)


# ---- the load ------------------------------------------------------------------------------------------

@pytest.fixture
def load(qtbot, monkeypatch):
    sdl = Instrument(monkeypatch, "siglent-sdl1020x")
    sdl.panel = _panel(qtbot, "siglent-sdl1020x", "sdl1")
    yield sdl
    if sdl.gate is not None:
        sdl.gate[2].set()
    sdl.panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000) and urgent_pool().waitForDone(10_000)
    sdl.engine.close()


def _load_in(sdl, mode: str, *, on: bool) -> None:
    script = sdl.script()
    script.apply_input(mode=mode, level={"CC": 0.5, "CR": 100.0}[mode], on=on)
    script.close()


def test_the_load_panel_shows_what_the_load_said(qtbot, load):
    _load_in(load, "CR", on=True)
    panel = load.panel
    assert panel._load_state_label.text() == "INPUT UNKNOWN"
    panel.request_load_read()
    _settled(qtbot, panel)
    assert panel._load_state_label.text() == "INPUT ON"
    assert (panel._load_mode_combo.currentText(), panel._load_level_spin.value()) == ("CR", 100.0)
    assert panel.outputs_left_on() == ["the input is ON"]
    panel._load_off_btn.click()
    _settled(qtbot, panel)
    assert not load.on(LOAD_INPUT) and panel._load_state_label.text() == "INPUT OFF"


def test_a_new_load_mode_needs_a_level_of_its_own(qtbot, load):
    panel = load.panel
    panel.request_load_read()
    _settled(qtbot, panel)
    level, sent = panel._load_level_spin.value(), len(load.sent)

    panel._load_mode_combo.setCurrentText("CR")         # 2 A is not 2 ohm
    panel.request_load_apply()
    _settled(qtbot, panel)
    assert len(load.sent) == sent
    assert any("CR" in m and "level" in m for m in panel.heard)

    panel._load_mode_combo.setCurrentText("CC")
    assert panel._load_level_spin.value() == level, "back to what the load has"
    panel._load_mode_combo.setCurrentText("CR")
    panel._load_level_spin.setValue(50)
    panel.request_load_apply()
    _settled(qtbot, panel)
    assert load.sim.load_mode == "CR" and load.sim.level("CR") == 50


def test_a_load_level_alone_is_not_sent_for_a_mode_nobody_has_read(qtbot, load):
    _load_in(load, "CR", on=True)
    panel = load.panel
    panel._load_level_spin.setValue(2.0)                # meant as 2 A: the box starts with CC
    panel.request_load_apply()
    _settled(qtbot, panel)
    assert load.sim.load_mode == "CR" and load.sim.level("CR") == 100.0
    assert panel._load_mode_combo.currentText() == "CR" and panel._load_level_spin.value() == 100.0


def test_a_load_level_alone_is_meant_for_the_mode_it_was_read_in(qtbot, load):
    panel = load.panel
    panel.request_load_read()                           # CC
    _settled(qtbot, panel)
    _load_in(load, "CR", on=False)                      # changed elsewhere since
    panel._load_level_spin.setValue(2.0)                # meant as 2 A
    panel.request_load_apply()
    _settled(qtbot, panel)
    assert load.sim.load_mode == "CR" and load.sim.level("CR") == 100.0, "not 2 ohm"


# ---- what may be on ----------------------------------------------------------------------------------

def test_an_output_off_that_failed_means_it_may_be_on(qtbot, spd, panel):
    _on(qtbot, panel)
    spd.fail("OUTPut CH1,OFF")
    panel.request_psu_output("CH1", False)
    _settled(qtbot, panel)
    assert panel.outputs_left_on() == ["CH1 may be ON"]


@pytest.mark.parametrize("click", ["off", "safe state"])
def test_switching_off_without_a_connection_means_it_may_be_on(qtbot, spd, panel, click):
    spd.cannot_open = DsoError("cannot open")
    if click == "off":
        panel.request_psu_output("CH1", False)
    else:
        panel.request_safe_state()
    _settled(qtbot, panel)
    assert panel.outputs_left_on() == (["CH1 may be ON"] if click == "off"
                                       else [f"{ch} may be ON" for ch in ("CH1", "CH2", "CH3")])


def test_a_clicked_output_off_still_runs_when_the_panel_is_closed(qtbot, spd, panel):
    _on(qtbot, panel, "CH1")
    entered, release = spd.hold("MEASure:VOLTage? CH2")
    panel.request_psu_read("CH2")
    assert entered.wait(5)
    panel._psu_controls["CH1"]["off"].click()
    panel._psu_controls["CH2"]["toggle"].click()

    assert panel.shutdown() is False
    release.set()
    qtbot.waitUntil(lambda: panel.shutdown(), timeout=5000)
    assert not spd.on("CH1")
    assert not spd.on("CH2"), "the queued ON is dropped"


# ---- other programs ----------------------------------------------------------------------------------

def test_the_panel_lets_other_programs_in_after_each_change(qtbot, spd, panel):
    _read(qtbot, panel)
    panel._psu_controls["CH1"]["v_spin"].setValue(3.0)
    panel._psu_controls["CH1"]["apply"].click()
    _settled(qtbot, panel)
    assert spd.engine.view().controller is None
    script = spd.script()
    script.set_output("CH2", True)                      # nothing of the panel's is on: another program may
    assert spd.on("CH2")
    script.close()


def test_the_panel_keeps_control_while_it_has_an_output_on(qtbot, spd, panel):
    _on(qtbot, panel)
    assert spd.engine.view().controller_name == "MetriDeck"
    with pytest.raises(Exception, match="controlled by MetriDeck"):
        spd.script().set_output("CH2", True)


def test_after_somebody_else_switched_off_a_click_on_the_old_view_is_refused(qtbot, spd, panel):
    _on(qtbot, panel)
    spd.script().set_output("CH1", False)               # anybody may switch off
    panel.request_psu_output("CH2", True)               # clicked on a view from before that
    _settled(qtbot, panel)
    assert not spd.on("CH2")
    assert any("python switched CH1 off" in m and "click again" in m for m in panel.heard)
    assert _state(panel) == "OFF", "the panel shows what is true now"

    panel.request_psu_output("CH2", True)               # a new click on what is shown now
    _settled(qtbot, panel)
    assert spd.on("CH2")


def test_override_takes_it_from_the_other_program(qtbot, spd, panel):
    script = spd.script()
    script.set_output("CH2", True)
    _read(qtbot, panel)
    assert "Controlled by python (PID 4120)" in panel._control_label.text()
    panel.override()
    _settled(qtbot, panel)
    assert not spd.on("CH2")
    assert any("taken from python (PID 4120)" in m and "CH2" in m for m in panel.heard)


# ---- closing the window ------------------------------------------------------------------------------

@pytest.fixture
def window(qtbot, spd, tmp_path, monkeypatch):
    registry.add_instrument("siglent-spd3303x", address="tcp://192.168.1.50:5025")
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker(),
                     make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win)
    win.show()
    win.asked, win.warned, win.answer = [], [], QMessageBox.StandardButton.Cancel
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: win.asked.append(a[2]) or win.answer))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a: win.warned.append(a[2])))
    win.supply = win.meters_page.panels["siglent-spd3303x"]
    yield win
    if spd.gate is not None:
        spd.gate[2].set()
    if isValid(win) and win.isVisible():
        win.answer = QMessageBox.StandardButton.No
        win.close()
        qtbot.waitUntil(lambda: not isValid(win) or not win.isVisible(), timeout=5000)


def _close(qtbot, win, asked: int = 1) -> None:
    win.close()
    qtbot.waitUntil(lambda: len(win.asked) >= asked or not win.isVisible(), timeout=5000)


def test_cancel_keeps_the_window_open_and_the_output_on(qtbot, spd, window):
    _on(qtbot, window.supply)
    assert window.close() is False, "it looks before it asks"
    qtbot.waitUntil(lambda: len(window.asked) == 1, timeout=5000)
    assert window.isVisible() and spd.on()
    assert "CH1 is ON" in window.asked[0]
    window.supply.request_psu_output("CH2", True)       # changes go on again after Cancel
    _settled(qtbot, window.supply)
    assert spd.on("CH2")


def test_yes_switches_off_and_closes_once_that_is_confirmed(qtbot, spd, window):
    _on(qtbot, window.supply)
    window.answer = QMessageBox.StandardButton.Yes
    window.close()
    assert window.isVisible(), "not before the supply has confirmed it"
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert not spd.on()
    assert len(window.asked) == 1


def test_no_closes_and_leaves_the_output_on(qtbot, spd, window):
    _on(qtbot, window.supply)
    window.answer = QMessageBox.StandardButton.No
    window.close()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert spd.on()


def test_the_window_stays_open_and_says_so_when_switching_off_fails(qtbot, spd, window):
    _on(qtbot, window.supply)
    window.answer = QMessageBox.StandardButton.Yes
    spd.fail("OUTPut CH1,OFF")
    window.close()
    qtbot.waitUntil(lambda: bool(window.warned), timeout=5000)
    assert window.isVisible()
    assert "CH1 may be ON" in window.warned[0]


def test_closing_refuses_new_changes_until_it_is_cancelled(qtbot, spd, window):
    _read(qtbot, window.supply)
    entered, release = spd.hold("SYSTem:STATus?")       # the look before the question
    window.close()
    assert entered.wait(5)
    window.supply.request_psu_output("CH1", True)
    release.set()
    qtbot.waitUntil(lambda: not window.supply.saves_pending(), timeout=5000)
    assert not spd.on(), "nothing new is switched on while the window closes"


def test_an_on_still_on_its_way_is_waited_for_before_the_question(qtbot, spd, window):
    """N5: the question is asked about what is true once the running change has ended, not before."""
    _read(qtbot, window.supply)
    entered, release = spd.hold("OUTPut CH1,ON")
    window.supply.request_psu_output("CH1", True)
    assert entered.wait(5)
    window.close()
    qtbot.wait(200)
    assert window.isVisible() and window.asked == []
    release.set()
    qtbot.waitUntil(lambda: bool(window.asked), timeout=5000)
    assert "CH1 is ON" in window.asked[0]


def test_a_safe_state_still_running_is_waited_for_in_sight(qtbot, spd, window):
    _on(qtbot, window.supply)
    entered, release = spd.hold("OUTPut CH1,OFF")
    window.supply.safe_state_button.click()
    assert entered.wait(5)
    window.answer = QMessageBox.StandardButton.Yes
    window.close()
    qtbot.wait(200)
    assert window.isVisible() and window.asked == [], "nothing is asked before the Safe State has ended"
    release.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert not spd.on()
    assert window.asked and "CH1" not in window.asked[0], "only CH3, which a Safe State cannot confirm"
    assert "CH3 OFF sent, not confirmed" in window.asked[0]


def test_nothing_is_asked_when_the_outputs_are_off(qtbot, window):
    _read(qtbot, window.supply)
    window.close()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert window.asked == []


@pytest.mark.parametrize("ch,said", [("CH1", "CH1 is ON"), ("CH3", "CH3 may be ON")])
def test_it_asks_when_the_link_is_lost_right_after_on_was_sent(qtbot, spd, window, ch, said):
    _read(qtbot, window.supply)
    spd.sim.fail(f"OUTPut {ch},ON", when="after", exc=TimeoutError("no answer"))
    window.supply.request_psu_output(ch, True)
    _settled(qtbot, window.supply)
    _close(qtbot, window)
    assert len(window.asked) == 1 and said in window.asked[0], "CH1 is looked at again; CH3 cannot be"


def test_it_asks_after_a_safe_state_that_failed(qtbot, spd, window):
    _on(qtbot, window.supply)
    spd.fail("OUTPut CH1,OFF")
    window.supply.safe_state_button.click()
    _settled(qtbot, window.supply)
    _close(qtbot, window)
    assert "CH1 is ON" in window.asked[0]


def test_it_does_not_ask_about_an_on_that_was_never_sent(qtbot, spd, window):
    _read(qtbot, window.supply)
    decided = window.supply._decided()
    window.supply._enqueue("change", lambda drv: drv.apply_output(
        "CH1", volts=99.0, on=True, **window.supply._as_decided(drv, decided)), lambda _r, _e: None)
    _settled(qtbot, window.supply)
    assert "OUTPut CH1,ON" not in spd.sent
    window.close()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert window.asked == []


def test_it_asks_after_an_off_that_did_nothing(qtbot, spd, window):
    _on(qtbot, window.supply)
    spd.sim.ignore("OUTPut CH1,OFF", count=10)
    window.supply.request_psu_output("CH1", False)
    _settled(qtbot, window.supply)
    _close(qtbot, window)
    assert len(window.asked) == 1 and "CH1" in window.asked[0]


def test_it_asks_about_what_another_program_left_on_and_says_which(qtbot, spd, window):
    script = spd.script()
    script.set_output("CH2", True)
    _read(qtbot, window.supply)
    _close(qtbot, window)
    assert "CH2 is ON (python, PID 4120)" in window.asked[0]
    window.answer = QMessageBox.StandardButton.No
    window.close()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert spd.on("CH2"), "No leaves it to that program"


def _ch3_on(qtbot, window) -> None:
    _on(qtbot, window.supply, "CH3")
    window.answer = QMessageBox.StandardButton.Yes


def test_an_output_that_cannot_confirm_its_off_is_for_the_person_to_check(qtbot, spd, window):
    _ch3_on(qtbot, window)
    window.close()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert not spd.on("CH3")
    assert len(window.asked) == 2
    assert "CH3" in window.asked[1] and "cannot confirm" in window.asked[1]
    assert spd.engine.view().output("CH3").responsible is None, "the person's word is recorded"


def test_and_the_window_stays_open_if_they_do_not(qtbot, spd, window, monkeypatch):
    _ch3_on(qtbot, window)
    buttons = QMessageBox.StandardButton
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda *a: window.asked.append(a[2]) or (buttons.Yes if len(window.asked) == 1 else buttons.Cancel)))
    window.close()
    qtbot.waitUntil(lambda: len(window.asked) == 2, timeout=5000)
    qtbot.wait(200)
    assert window.isVisible()
    assert "CH3 OFF sent, not confirmed" in window.supply.outputs_left_on()
    _close(qtbot, window, asked=3)
    assert "CH3 OFF sent, not confirmed" in window.asked[2]


@pytest.mark.parametrize("what", ["ask_release", "override"])
def test_the_status_bars_buttons_reach_the_program_in_control(qtbot, spd, window, what):
    script = spd.script()
    script.set_output("CH2", True)
    window.tabs.setCurrentWidget(window.meters_page)
    window.meters_page.select("siglent-spd3303x")
    window._on_service_status({"instruments": {"siglent-spd3303x": {
        "id": "siglent-spd3303x", "model": "siglent-spd3303x", "port": "tcp://192.168.1.50:5025", "state": "open",
        "error": None, "identity": "x", "holder": None, "since": None, "waiting": [], "retiring": False,
        "outputs": to_wire(spd.engine.view())}}})
    assert window.desk_status.override_button.isVisibleTo(window)
    window.answer = QMessageBox.StandardButton.Yes
    (window._on_override if what == "override" else window._on_ask_release)()
    _settled(qtbot, window.supply)
    if what == "override":
        # only seen published: it looks first, and asks nothing until the person can decide on what it then shows
        assert window.asked == [] and spd.on("CH2")
        assert any("look at it first" in m for _t, m in window.messages)
        window._on_override()
        _settled(qtbot, window.supply)
        assert "python" in window.asked[0] and "4120" in window.asked[0]
        assert not spd.on("CH2")
    else:
        assert spd.on("CH2")
        assert any("python (PID 4120) controls it" in m for _t, m in window.messages)


# ---- review findings (Astra, 2026-12-20) ---------------------------------------------------------------

def test_an_off_by_another_program_inside_the_panels_own_letting_go_still_makes_its_view_stale(qtbot, spd, panel):
    """H2: only the epoch change the panel's own operation made carries its decision over."""
    _on(qtbot, panel, "CH1")
    _on(qtbot, panel, "CH2")
    decided = panel._decided()                          # the person looks: CH1 and CH2 ON
    drv, script = panel._driver, spd.script()
    own = drv.release_control

    def letting_go():                                   # another program's OFF lands while the panel lets go
        script.set_output("CH1", False)
        return own()                                    # refused: CH2 is still on, so it moves nothing itself

    drv.release_control = letting_go
    panel._let_others_in(drv)
    with pytest.raises((StaleDecision, ControlEnded)):
        drv.apply_output("CH1", on=True, **panel._as_decided(drv, decided))
    assert not spd.on("CH1"), "a click on the view from before the other program's OFF is not carried out"


def test_an_override_whose_off_is_not_confirmed_says_it_was_not_taken(qtbot, spd, panel):
    """H4: control follows only once what the other program left on is confirmed off."""
    spd.script().set_output("CH1", True)
    _read(qtbot, panel)
    spd.sim.ignore("OUTPut CH1,OFF", count=4)
    panel.override()
    _settled(qtbot, panel)
    assert spd.on("CH1")
    said = [m for m in panel.heard if "python (PID 4120)" in m]
    assert any("NOT taken from python (PID 4120)" in m and "CH1 may still be ON" in m for m in said), said
    assert not any("switched off" in m for m in said)


def _published(spd) -> dict:
    return {"id": "siglent-spd3303x", "model": "siglent-spd3303x", "port": "tcp://192.168.1.50:5025",
            "state": "open", "error": None, "identity": "x", "holder": None, "since": None, "waiting": [],
            "retiring": False, "outputs": to_wire(spd.engine.view())}


def test_a_program_whose_off_did_not_take_is_not_said_to_have_switched_it_on(qtbot, spd, panel):
    """The output was left on by a program that has closed; the one that answers for it now only tried to switch
    it off."""
    first = spd.script()
    first.set_output("CH1", True)
    first.close()
    other = spd.script()
    spd.sim.ignore("OUTPut CH1,OFF", 2)
    with pytest.raises(DsoError):
        other.set_output("CH1", False)
    try:
        panel.request_psu_read(None)
        _settled(qtbot, panel)
        tip = panel._outputs["CH1"].tip
        assert "Switched on by" not in tip and "python" in tip and "not confirmed" in tip, tip
    finally:
        other.close()


def test_what_another_program_switched_on_is_shown_from_what_the_service_publishes(qtbot, spd, panel):
    """H10: the panel does not keep showing OFF until its own next look."""
    _read(qtbot, panel)
    assert _state(panel) == "OFF"
    spd.script().set_output("CH1", True)
    panel.set_status(_published(spd), os.getpid())
    assert _state(panel) == "ON"


def test_an_older_published_view_does_not_replace_a_newer_one(qtbot, spd, panel):
    _read(qtbot, panel)
    old = _published(spd)
    _on(qtbot, panel)
    panel.set_status(old, os.getpid())
    assert _state(panel) == "ON"


def test_a_look_that_cannot_reach_the_service_leaves_the_outputs_may_be_on(qtbot, spd, panel, monkeypatch):
    """H10: an assessment that could not look does not leave the last view standing as if it were current."""
    _on(qtbot, panel)
    with panel._driver_lock:
        panel._close_driver_locked()
    spd.cannot_open = ServiceGone("lost connection to the scope service")
    monkeypatch.setattr(panel, "_can_look_without_starting", lambda: True)
    panel.assess()
    _settled(qtbot, panel)
    assert "CH1 may be ON (it can no longer be looked at)" in panel.outputs_left_on()


def test_safe_state_runs_on_threads_of_its_own(qtbot, spd, panel, monkeypatch):
    """H11: a Safe State does not wait behind other panels' work in the shared pool."""
    _on(qtbot, panel)
    pool, started = urgent_pool(), []
    real = pool.start
    monkeypatch.setattr(pool, "start", lambda task: (started.append(task), real(task))[1])
    panel.request_safe_state()
    qtbot.waitUntil(lambda: not spd.on("CH1"), timeout=5000)
    _settled(qtbot, panel)
    assert started


def test_an_output_whose_report_contradicted_its_on_is_confirmed_off_by_a_person(qtbot, spd, panel):
    """Second review, C6: it read OFF after ON went out, so its OFF after a Safe State is no proof."""
    _read(qtbot, panel)
    spd.sim.delay("OUTPut CH1,ON")                      # it does not go on (yet): it reads OFF
    panel.request_psu_output("CH1", True)
    _settled(qtbot, panel)
    panel.safe_state_button.click()
    _settled(qtbot, panel)
    assert not spd.on("CH1")
    assert "CH1" in panel.outputs_to_confirm()
    assert _state(panel, "CH1") == "UNKNOWN (OFF sent: look at it)"
    assert panel._psu_controls["CH1"]["confirm"].isVisibleTo(panel)
    panel._psu_controls["CH1"]["confirm"].click()
    _settled(qtbot, panel)
    assert "CH1" not in panel.outputs_to_confirm()
    assert not panel._psu_controls["CH1"]["confirm"].isVisibleTo(panel)


# ---- review 2, group 4 (H18, H10) ----------------------------------------------------------------------
def test_closing_while_a_safe_state_waits_to_go_out_keeps_the_connection_for_it(qtbot, spd, panel):
    """H18: a read that ends after the panel closed must not close the connection the Safe State still needs."""
    _on(qtbot, panel)
    drv = panel._driver
    hold_read, read_inside, hold_safe, safe_inside = (threading.Event() for _ in range(4))
    closed: list[str] = []
    real_close, real_safe, real_status = drv.close, drv.urgent_off, drv.status

    def record_close(*a, **kw):
        closed.append(threading.current_thread().name)
        return real_close(*a, **kw)

    def pause_safe():
        safe_inside.set()
        hold_safe.wait(6)
        return real_safe()

    def pause_read(*a, **kw):
        read_inside.set()
        hold_read.wait(6)
        return real_status(*a, **kw)
    drv.close, drv.urgent_off, drv.status = record_close, pause_safe, pause_read
    panel.request_psu_read("CH1")
    assert read_inside.wait(2)
    panel.request_safe_state()
    assert safe_inside.wait(2)
    panel.shutdown()
    hold_read.set()
    qtbot.wait(300)
    assert not closed, "the connection was closed while the Safe State still needed it"
    hold_safe.set()
    qtbot.waitUntil(lambda: bool(closed), timeout=5000)
    assert not spd.on() and spd.engine.view().latched
    assert "MainThread" not in closed


def test_a_safe_state_without_a_connection_goes_on_the_urgent_threads(qtbot, spd, panel, monkeypatch):
    used = []
    real = panel._start_task

    def spy(fn, on_done, finished, *, pool=None):
        used.append(pool)
        return real(fn, on_done, finished, pool=pool)
    monkeypatch.setattr(panel, "_start_task", spy)
    spd.sim.press("CH1", True)
    panel.request_safe_state()
    _settled(qtbot, panel)
    assert not spd.on() and used and used[0] is urgent_pool()


def test_an_on_published_before_the_first_look_is_asked_about_when_closing(qtbot, spd, panel):
    """H10: the first published view counts, even before the panel's own first look."""
    script = spd.script()
    try:
        script.set_output("CH1", True)
        panel.set_status(_published(spd), os.getpid())
        assert _state(panel) == "ON"
        assert panel.outputs_left_on() == [f"CH1 is ON (python, PID {SCRIPT_PID})"]
        spd.cannot_open = ServiceGone("cut")
        panel.assess()
        _settled(qtbot, panel)
        assert panel.outputs_left_on() and not panel.assessing()
    finally:
        script.close()


def test_an_output_that_could_not_be_looked_at_when_closing_is_asked_about(qtbot, spd, panel):
    """H10: a look that failed on the instrument's side is no all-clear."""
    _read(qtbot, panel)
    assert panel.outputs_left_on() == []
    spd.sim.press("CH1", True)
    spd.fail("SYSTem:STATus?")
    panel.assess()
    _settled(qtbot, panel)
    assert any(item.startswith("CH1 may be ON") for item in panel.outputs_left_on())


# ---- review 3, batch B ------------------------------------------------------------------------------------
def test_override_is_not_decided_on_a_view_the_panel_only_saw_published(qtbot, spd, panel):
    script = spd.script()
    try:
        script.set_output("CH1", True)
        panel.set_status(_published(spd), os.getpid())
        panel.override()
        _settled(qtbot, panel)
        assert spd.on("CH1")
        assert any("look at it first" in m for m in panel.heard), panel.heard
    finally:
        script.close()


def test_confirm_off_is_about_the_engine_the_panel_showed(qtbot, spd, panel, monkeypatch):
    a = spd.script()
    a.safe_state()
    panel.set_status(_published(spd), os.getpid())
    other = Instrument(monkeypatch, "siglent-spd3303x")        # the panel's next connection: another engine
    try:
        b = other.script()
        b.set_output("CH3", True)
        other.sim.ignore("OUTPut CH3,OFF", 10)
        b.safe_state()
        assert other.engine.view().output("CH3").off_generation == spd.engine.view().output("CH3").off_generation
        panel.request_confirm_off("CH3")
        _settled(qtbot, panel)
        assert other.engine.view().output("CH3").needs_off
        b.close()
    finally:
        a.close()
        other.engine.close()


def test_a_failed_look_before_closing_asks_about_every_output(qtbot, spd, panel, monkeypatch):
    _read(qtbot, panel)
    script = spd.script()
    try:
        script.set_output("CH1", True)                          # after the panel's last look
        driver = panel._driver
        monkeypatch.setattr(driver, "status", lambda **kw: (_ for _ in ()).throw(ServiceGone("no answer")))
        monkeypatch.setattr(driver, "view", lambda: (_ for _ in ()).throw(ServiceGone("no view")))
        assert _state(panel) == "OFF"
        panel.assess()
        _settled(qtbot, panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
    finally:
        script.close()


def test_the_panel_says_when_a_safe_state_could_not_be_put_on_record(qtbot, spd, panel):
    _read(qtbot, panel)

    def fail(records, latch):
        raise OSError("disk full")
    spd.engine._on_state = fail
    panel.request_safe_state()
    _settled(qtbot, panel)
    said = [m for m in panel.heard if "safe state" in m.lower()]
    assert any("disk full" in m for m in said), panel.heard


# ---- review 4, batch 3: what was shown is what is decided on -------------------------------------------------
def test_confirm_off_is_about_the_off_the_button_showed(qtbot, spd, panel, monkeypatch):
    """C9: the worker may already know of a newer OFF the person has not seen; the click is about the shown one."""
    script = spd.script()
    try:
        script.set_output("CH3", False)
        _read(qtbot, panel)
        shown = spd.engine.view().output("CH3").off_generation
        script.set_output("CH3", True)
        spd.sim.ignore("OUTPut CH3,OFF", 10)
        script.set_output("CH3", False)
        assert spd.engine.view().output("CH3").off_generation != shown
        real, inside, gate = panel._adopt, threading.Event(), threading.Event()

        def held(*args, **kwargs):
            taken = real(*args, **kwargs)
            if not inside.is_set():
                inside.set()
                gate.wait(5)
            return taken
        monkeypatch.setattr(panel, "_adopt", held)
        panel.request_psu_read(None)
        assert inside.wait(5)
        panel._psu_controls["CH3"]["confirm"].click()
        gate.set()
        _settled(qtbot, panel)
        assert spd.on("CH3")
        assert spd.engine.view().output("CH3").needs_off
    finally:
        script.close(clean=False)


def test_override_after_an_earlier_look_is_not_decided_on_a_later_publication(qtbot, spd, panel):
    """H1: the controller the panel overrides is one its own look saw."""
    _read(qtbot, panel)
    script = spd.script()
    try:
        script.set_output("CH1", True)
        panel.set_status(_published(spd), os.getpid())
        panel.override()
        _settled(qtbot, panel)
        assert spd.on("CH1")
        assert any("look at it first" in m for m in panel.heard), panel.heard
        _read(qtbot, panel)
        panel.override()
        _settled(qtbot, panel)
        assert not spd.on("CH1")
    finally:
        script.close()


def test_a_failed_safe_state_still_says_it_could_not_be_put_on_record(qtbot, spd, panel):
    """H3: both are said."""
    _read(qtbot, panel)
    script = spd.script()
    script.set_output("CH1", True)
    spd.sim.ignore("OUTPut CH1,OFF", count=10)

    def fail(records, latch):
        raise OSError("disk full")
    spd.engine._on_state = fail
    try:
        panel.request_safe_state()
        _settled(qtbot, panel)
        said = [m for m in panel.heard if "safe state" in m.lower()]
        assert any("FAILED" in m and "disk full" in m for m in said), panel.heard
    finally:
        spd.engine._on_state = None
        with contextlib.suppress(Exception):
            script.close()


def test_after_a_failed_look_before_closing_no_output_is_shown_off(qtbot, spd, panel, monkeypatch):
    """H4: what was seen before may have changed: it is shown as unknown until it is looked at again."""
    _read(qtbot, panel)
    script = spd.script()
    try:
        script.set_output("CH1", True)
        driver = panel._driver
        monkeypatch.setattr(driver, "status", lambda **kw: (_ for _ in ()).throw(ServiceGone("no answer")))
        monkeypatch.setattr(driver, "view", lambda: (_ for _ in ()).throw(ServiceGone("no view")))
        panel.assess()
        _settled(qtbot, panel)
        assert _state(panel).startswith("UNKNOWN"), _state(panel)
    finally:
        script.close()


# ---- review 5, batch 3: a click is about what the panel painted -------------------------------------------------
def _held_after_adopt(panel, monkeypatch):
    """The worker has taken a newer view (and stops there) before the panel paints it."""
    real, inside, gate = panel._adopt, threading.Event(), threading.Event()

    def held(*args, **kwargs):
        taken = real(*args, **kwargs)
        if not kwargs.get("published") and not inside.is_set():
            inside.set()
            gate.wait(5)
        return taken
    monkeypatch.setattr(panel, "_adopt", held)
    return inside, gate


def test_the_first_own_look_does_not_replace_a_newer_publication(qtbot, spd, panel, monkeypatch):
    """N6."""
    real, inside, gate = panel._adopt, threading.Event(), threading.Event()

    def held(*args, **kwargs):
        if not kwargs.get("published") and not inside.is_set():
            inside.set()
            gate.wait(5)
        return real(*args, **kwargs)
    monkeypatch.setattr(panel, "_adopt", held)
    panel.request_psu_read(None)
    script = spd.script()
    try:
        assert inside.wait(5)
        script.set_output("CH1", True)
        panel.set_status(_published(spd), os.getpid())
        assert _state(panel) == "ON"
        gate.set()
        _settled(qtbot, panel)
        assert _state(panel) == "ON", _state(panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
    finally:
        gate.set()
        script.close()


def test_confirm_off_pressed_before_a_newer_off_was_shown_does_nothing_on_release(qtbot, spd, panel):
    """N7: the click is about what was shown when the button went down."""
    from PySide6.QtCore import Qt

    script = spd.script()
    try:
        script.set_output("CH3", False)
        _read(qtbot, panel)
        button = panel._psu_controls["CH3"]["confirm"]
        qtbot.mousePress(button, Qt.LeftButton)
        script.set_output("CH3", True)
        spd.sim.ignore("OUTPut CH3,OFF", 10)
        script.set_output("CH3", False)
        panel.set_status(_published(spd), os.getpid())
        qtbot.mouseRelease(button, Qt.LeftButton)
        _settled(qtbot, panel)
        assert spd.engine.view().output("CH3").needs_off
        assert not any("confirmed off by you" in m for m in panel.heard), panel.heard
    finally:
        script.close(clean=False)


def test_the_controller_shown_is_the_newest_and_override_takes_that_one(qtbot, spd, panel):
    """N8: the label names who controls it now, and Override is about the program it names."""
    script = spd.script()
    script.set_output("CH1", True)
    panel.set_status(_published(spd), os.getpid())
    script.set_output("CH1", False)
    script.close()
    other = SupplyDriver(spd.profile, LocalBackend(spd.engine, name="other", pid=2222, owns_engine=False))
    try:
        other.set_output("CH1", True)
        _read(qtbot, panel)
        assert "2222" in panel._control_label.text(), panel._control_label.text()
        panel.override()
        _settled(qtbot, panel)
        assert not spd.on("CH1")
    finally:
        with contextlib.suppress(Exception):
            other.close()


def test_override_is_not_decided_on_a_controller_the_panel_has_not_shown(qtbot, spd, panel, monkeypatch):
    """N8: the worker already saw another program take control; the label still names the earlier one."""
    first = spd.script()
    first.set_output("CH1", True)
    _read(qtbot, panel)
    assert str(SCRIPT_PID) in panel._control_label.text()
    first.set_output("CH1", False)
    first.close()
    other = SupplyDriver(spd.profile, LocalBackend(spd.engine, name="other", pid=2222, owns_engine=False))
    inside, gate = _held_after_adopt(panel, monkeypatch)
    try:
        other.set_output("CH1", True)
        panel.request_psu_read(None)
        assert inside.wait(5)
        panel.override()
        gate.set()
        _settled(qtbot, panel)
        assert spd.on("CH1")
    finally:
        gate.set()
        with contextlib.suppress(Exception):
            other.close()


def test_enable_outputs_again_is_about_the_safe_state_shown(qtbot, spd, panel, monkeypatch):
    """N9: a second Safe State the worker saw, but the panel has not shown, is not cleared by the click."""
    script = spd.script()
    try:
        script.safe_state()
        _read(qtbot, panel)
        script.safe_state()
        inside, gate = _held_after_adopt(panel, monkeypatch)
        panel.request_psu_read(None)
        assert inside.wait(5)
        panel.rearm_button.click()
        gate.set()
        _settled(qtbot, panel)
        assert spd.engine.view().latched
    finally:
        script.close()


def test_switching_on_is_decided_on_what_was_shown(qtbot, spd, panel, monkeypatch):
    """N10: another program set 30 V since the panel showed 5 V; the worker knows, the panel has not shown it."""
    _read(qtbot, panel)
    script = spd.script()
    script.set_voltage("CH1", 30)
    script.set_output("CH1", False)
    script.close()
    inside, gate = _held_after_adopt(panel, monkeypatch)
    try:
        panel.request_psu_read(None)
        assert inside.wait(5)
        panel._psu_controls["CH1"]["toggle"].click()
        gate.set()
        _settled(qtbot, panel)
        assert not spd.on("CH1")
    finally:
        gate.set()


def test_a_safe_state_asked_for_before_connecting_says_it_could_not_be_put_on_record(qtbot, spd, panel):
    """N4."""
    script = spd.script()
    script.set_output("CH1", True)
    spd.sim.ignore("OUTPut CH1,OFF", count=10)

    def fail(records, latch):
        raise OSError("disk full")
    spd.engine._on_state = fail
    try:
        assert panel._driver is None
        panel.request_safe_state()
        _settled(qtbot, panel)
        said = [m for m in panel.heard if "safe state" in m.lower()]
        assert any("disk full" in m for m in said), panel.heard
    finally:
        spd.engine._on_state = None
        with contextlib.suppress(Exception):
            script.close()


# ---- review 6, batch 3: settings, gestures, the Override question and old engines --------------------------------
def _drag_out_and_back(qtbot, button, between) -> None:
    """Press `button`, drag off it, run `between()`, drag back onto it and release: one physical gesture."""
    from PySide6.QtCore import QPoint, Qt

    qtbot.mousePress(button, Qt.LeftButton)
    qtbot.mouseMove(button, QPoint(-10, -10))
    between()
    qtbot.mouseMove(button, button.rect().center())
    qtbot.mouseRelease(button, Qt.LeftButton)


def test_a_published_setting_is_what_the_boxes_show(qtbot, spd, panel):
    """R1: the setting another program made shows in the boxes the click is decided on."""
    _read(qtbot, panel)
    script = spd.script()
    script.set_voltage("CH1", 30)
    script.set_output("CH1", False)
    script.close()
    panel.set_status(_published(spd), os.getpid())
    assert panel._psu_controls["CH1"]["v_spin"].value() == 30.0


def test_switching_on_with_settings_the_panel_does_not_know_reads_them_first(qtbot, spd, panel):
    """R1: a view that does not say the settings (it has not read them) is no ground for ON."""
    script = spd.script()
    script.set_output("CH1", False)
    _read(qtbot, panel)
    script.set_voltage("CH1", 30)
    script.close()
    view = spd.engine.view()
    ch1 = view.output("CH1")
    blank = dataclasses.replace(ch1, v_set=None, i_set=None)
    public = _published(spd)
    public["outputs"] = to_wire(dataclasses.replace(view, outputs=tuple(blank if o.channel == "CH1" else o
                                                                       for o in view.outputs)))
    panel.set_status(public, os.getpid())
    panel._psu_controls["CH1"]["toggle"].click()
    _settled(qtbot, panel)
    assert not spd.on("CH1")
    assert any("settings" in m for m in panel.heard), panel.heard
    assert panel._psu_controls["CH1"]["v_spin"].value() == 30.0       # read: now shown, and the next click decides


def test_switching_on_with_a_value_typed_but_not_applied_is_refused(qtbot, spd, panel):
    """R1: the box shows what was typed, the output would go on at what it has: that is not what is shown."""
    _read(qtbot, panel)
    panel._psu_controls["CH1"]["v_spin"].setValue(9.0)
    panel._psu_controls["CH1"]["edited"].add("v_spin")
    panel._psu_controls["CH1"]["toggle"].click()
    _settled(qtbot, panel)
    assert not spd.on("CH1")
    assert any("Apply" in m for m in panel.heard), panel.heard


def test_an_older_read_does_not_put_its_settings_over_a_newer_publication(qtbot, spd, panel, monkeypatch):
    """R1: a read that finishes after a newer view was shown does not paint its own (older) settings."""
    _read(qtbot, panel)
    real, inside, gate = panel._adopt, threading.Event(), threading.Event()

    def held(*args, **kwargs):
        if not kwargs.get("published") and not inside.is_set():
            inside.set()
            gate.wait(5)
        return real(*args, **kwargs)
    monkeypatch.setattr(panel, "_adopt", held)
    panel.request_psu_read("CH1")
    assert inside.wait(5)
    script = spd.script()
    try:
        script.set_voltage("CH1", 30)
        panel.set_status(_published(spd), os.getpid())
        assert panel._psu_controls["CH1"]["v_spin"].value() == 30.0
        gate.set()
        _settled(qtbot, panel)
        assert panel._psu_controls["CH1"]["v_spin"].value() == 30.0
    finally:
        gate.set()
        script.close()


def test_a_load_mode_set_elsewhere_is_what_the_panel_shows(qtbot, load):
    """R1, the load: the mode another program set is shown before Input ON is decided on it."""
    sdl, panel = load, load.panel
    panel.request_load_read()
    _settled(qtbot, panel)
    script = sdl.script()
    script.apply_input(mode="CR", level=50)
    script.close()
    panel.set_status({**_published(sdl), "id": "siglent-sdl1020x", "model": "siglent-sdl1020x"}, os.getpid())
    assert panel._load_mode_combo.currentText() == "CR"


def test_confirm_off_dragged_out_and_back_is_about_the_off_shown_when_it_went_down(qtbot, spd, panel):
    """R2: re-entering while held is the same gesture: it does not take what is shown by then."""
    script = spd.script()
    try:
        script.set_output("CH3", False)
        _read(qtbot, panel)
        panel.show()
        button = panel._psu_controls["CH3"]["confirm"]

        def newer_off():
            script.set_output("CH3", True)
            spd.sim.ignore("OUTPut CH3,OFF", 10)
            script.set_output("CH3", False)
            panel.set_status(_published(spd), os.getpid())
        _drag_out_and_back(qtbot, button, newer_off)
        _settled(qtbot, panel)
        assert spd.engine.view().output("CH3").needs_off
        assert not any("confirmed off by you" in m for m in panel.heard), panel.heard
    finally:
        script.close(clean=False)


def test_enable_again_dragged_out_and_back_does_not_clear_a_newer_safe_state(qtbot, spd, panel):
    """R2 on the rearm button."""
    script = spd.script()
    try:
        script.safe_state()
        _read(qtbot, panel)
        panel.show()

        def another():
            script.safe_state()
            panel.set_status(_published(spd), os.getpid())
        _drag_out_and_back(qtbot, panel.rearm_button, another)
        _settled(qtbot, panel)
        assert spd.engine.view().latched
    finally:
        script.close()


def test_a_press_released_off_the_button_leaves_nothing_behind(qtbot, spd, panel):
    """R2: a gesture that ends without a click does not bind the next one."""
    from PySide6.QtCore import QPoint, Qt

    script = spd.script()
    try:
        script.set_output("CH3", False)
        _read(qtbot, panel)
        panel.show()
        button = panel._psu_controls["CH3"]["confirm"]
        qtbot.mousePress(button, Qt.LeftButton)
        qtbot.mouseMove(button, QPoint(-10, -10))
        qtbot.mouseRelease(button, Qt.LeftButton, pos=QPoint(-10, -10))
        qtbot.wait(20)
        assert panel._pressed == {}
        script.set_output("CH3", False)
        panel.set_status(_published(spd), os.getpid())
        panel.request_confirm_off("CH3")
        _settled(qtbot, panel)
        assert not spd.engine.view().output("CH3").needs_off
    finally:
        script.close()


def test_the_override_question_names_the_program_the_panel_overrides(qtbot, spd, window):
    """R6: the window asks about the program the panel's label names, and Yes overrides exactly that one."""
    first = spd.script()
    first.set_output("CH1", True)
    window.tabs.setCurrentWidget(window.meters_page)
    window.meters_page.select("siglent-spd3303x")
    window._on_service_status({"instruments": {"siglent-spd3303x": _published(spd)}})
    first.set_output("CH1", False)
    first.close()
    other = SupplyDriver(spd.profile, LocalBackend(spd.engine, name="other", pid=2222, owns_engine=False))
    try:
        other.set_output("CH1", True)
        _read(qtbot, window.supply)
        window.answer = QMessageBox.StandardButton.Yes
        window._on_override()
        _settled(qtbot, window.supply)
        assert window.asked and "2222" in window.asked[-1] and "4120" not in window.asked[-1], window.asked
        assert not spd.on("CH1")
    finally:
        with contextlib.suppress(Exception):
            other.close()


def test_override_answered_after_the_controller_changed_does_nothing(qtbot, spd, window, monkeypatch):
    """R6: the program in control changed while the question was open: Yes is about the one asked about."""
    first = spd.script()
    first.set_output("CH1", True)
    window.tabs.setCurrentWidget(window.meters_page)
    window.meters_page.select("siglent-spd3303x")
    _read(qtbot, window.supply)
    holder: list = []

    def asked(*a):
        window.asked.append(a[2])
        first.set_output("CH1", False)
        first.close()
        other = SupplyDriver(spd.profile, LocalBackend(spd.engine, name="other", pid=2222, owns_engine=False))
        holder.append(other)
        other.set_output("CH1", True)
        window.supply._read_everything()
        _settled(qtbot, window.supply)
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", staticmethod(asked))
    try:
        window._on_override()
        _settled(qtbot, window.supply)
        assert "4120" in window.asked[-1]
        assert spd.on("CH1"), "the program asked about is not the one in control now"
        assert any("changed" in m for _t, m in window.messages), window.messages
    finally:
        for other in holder:
            with contextlib.suppress(Exception):
                other.close()


def test_a_late_publication_from_an_engine_replaced_since_is_ignored(qtbot, spd, panel, monkeypatch):
    """R10: after the panel has looked at the new engine, the old one's publication changes nothing."""
    _read(qtbot, panel)
    old = _published(spd)
    panel._driver.transport.lost = True
    other = Instrument(monkeypatch, "siglent-spd3303x")
    script = other.script()
    try:
        script.set_output("CH1", True)
        _read(qtbot, panel)
        assert _state(panel) == "ON"
        panel.set_status(old, os.getpid())
        assert _state(panel) == "ON", _state(panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
    finally:
        script.close()
        panel.shutdown()
        other.engine.close()


def test_a_publication_from_an_engine_the_panel_has_not_looked_at_makes_it_look(qtbot, spd, panel, monkeypatch):
    """R10: an unfamiliar engine's OFF is not taken: the outputs may be ON until the panel has looked itself."""
    script = spd.script()
    script.set_output("CH1", True)
    _read(qtbot, panel)
    other = Instrument(monkeypatch, "siglent-spd3303x")
    try:
        public = _published(other)                  # everything OFF, on another engine
        panel.set_status(public, os.getpid())
        assert _state(panel) != "OFF", _state(panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
    finally:
        script.close()
        other.engine.close()


# ---- review 7, batch 2: ON goes out at the settings the panel showed, or not at all ------------------------------
def _on_as_shown(qtbot, spd, panel, ch: str = "CH1") -> None:
    """Click ON; then: either it did not go on, or it went on at what the boxes showed at the click."""
    c = panel._psu_controls[ch]
    shown = (c["v_spin"].value(), c["i_spin"].value())
    c["toggle"].click()
    _settled(qtbot, panel)
    if spd.on(ch):
        v, i = spd.sim.setting(ch)
        assert (round(v, 3), round(i, 3)) == shown, (shown, (v, i), panel.heard)


def test_on_queued_behind_an_apply_does_not_go_on_at_the_applied_value(qtbot, spd, panel):
    """S1."""
    _read(qtbot, panel)
    c = panel._psu_controls["CH1"]
    inside, gate = spd.hold("CH1:VOLTage 30")
    c["v_spin"].setValue(30)
    c["apply"].click()
    try:
        assert inside.wait(5)
        c["v_spin"].setValue(5)
        c["toggle"].click()
    finally:
        gate.set()
    _settled(qtbot, panel)
    assert not (spd.on() and spd.sim.setting("CH1")[0] == 30.0 and c["v_spin"].value() == 5.0), panel.heard
    assert not spd.on(), panel.heard


def test_on_after_an_apply_finished_behind_a_publication_is_at_what_is_shown(qtbot, spd, panel):
    """S2: the completion of an older Apply does not leave a box showing what the output does not have."""
    from PySide6.QtCore import QThreadPool

    _read(qtbot, panel)
    c = panel._psu_controls["CH1"]
    c["v_spin"].setValue(6)
    c["apply"].click()
    assert QThreadPool.globalInstance().waitForDone(5000)
    script = spd.script()
    script.set_voltage("CH1", 30)
    script.set_output("CH1", False)
    script.close()
    panel.set_status(_published(spd), os.getpid())
    _settled(qtbot, panel)
    _on_as_shown(qtbot, spd, panel)


def test_on_with_a_box_left_over_from_before_is_refused_by_the_engine(qtbot, spd, panel):
    """S1/S2/S7: whatever the panel's timing, the engine checks the settings shown right before ON."""
    _read(qtbot, panel)
    script = spd.script()
    script.set_voltage("CH1", 30)
    script.close()
    panel._paint_outputs()                  # nothing new painted: the panel still shows 5 V
    assert panel._psu_controls["CH1"]["v_spin"].value() == 5.0
    _on_as_shown(qtbot, spd, panel)
    assert not spd.on()


def test_on_while_another_setting_is_being_verified_is_not_at_an_unseen_value(qtbot, spd, panel):
    """S7: a setting on its way is not shown as the old one with a decision that works."""
    _read(qtbot, panel)
    script = spd.script()
    b = spd.engine.open_session("B")
    gate, inside = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        spd.sent.append(cmd)
        if cmd.startswith("CH1:VOLTage?") and spd.sim.setting("CH1")[0] == 30:
            inside.set()
            gate.wait(5)
    spd.sim.hook = hold
    t = threading.Thread(target=lambda: script.set_voltage("CH1", 30), daemon=True)
    t.start()
    try:
        assert inside.wait(5)
        f = spd.engine.submit_apply(b, None, "CH2", on=False)
        panel.set_status(_published(spd), os.getpid())
    finally:
        gate.set()
    t.join(5)
    f.result(5)
    spd.sim.hook = spd._heard
    _on_as_shown(qtbot, spd, panel)
    script.close()
    spd.engine.end_session(b, clean=True)


def test_input_on_after_an_apply_finished_behind_a_publication_is_in_the_mode_shown(qtbot, load):
    """S2, the load."""
    from PySide6.QtCore import QThreadPool

    p = load.panel
    _load_in(load, "CC", on=False)
    p.request_load_read()
    _settled(qtbot, p)
    p._load_mode_combo.setCurrentText("CV")
    p._load_level_spin.setValue(1)
    p.request_load_apply()
    assert QThreadPool.globalInstance().waitForDone(5000)
    script = load.script()
    script.apply_input(mode="CR", level=50, on=False)
    script.close()
    p.set_status({**_published(load), "id": "siglent-sdl1020x", "model": "siglent-sdl1020x"}, os.getpid())
    _settled(qtbot, p)
    shown = (p._load_mode_combo.currentText(), p._load_level_spin.value())
    p._load_toggle_btn.click()
    _settled(qtbot, p)
    if load.sim.load_on:
        assert shown[0] == load.sim.load_mode, (shown, load.sim.load_mode, p.heard)


# ---- review 7, batch 3: what is shown is of one moment, and a press is one input's ------------------------------
def test_a_read_delivered_late_does_not_put_old_measurements_next_to_a_newer_state(qtbot, spd, panel):
    """S9: what it measures is painted from the view painted with its state."""
    _read(qtbot, panel)
    panel.request_psu_read("CH1")
    assert QThreadPool.globalInstance().waitForDone(5000)   # read while OFF; its answer not delivered yet
    script = spd.script()
    try:
        script.set_voltage("CH1", 30)
        script.set_output("CH1", True)
        script.read_output("CH1")
        panel.set_status(_published(spd), os.getpid())
        _settled(qtbot, panel)
        assert _state(panel) == "ON"
        assert panel._psu_controls["CH1"]["readout"].text().startswith("30"), \
            panel._psu_controls["CH1"]["readout"].text()
        assert "0 V" not in panel.bench_summary().split("ON", 1)[-1].split()[0:2], panel.bench_summary()
    finally:
        script.close()


def test_measurements_are_not_shown_for_a_state_they_were_not_taken_in(qtbot, spd, panel):
    """S9, the engine: what was measured while OFF is not shown once it switched ON."""
    script = spd.script()
    try:
        script.set_voltage("CH1", 30)
        script.read_output("CH1")                            # measured while OFF
        script.set_output("CH1", True)                       # no measurement since
        view = spd.engine.view().output("CH1")
        assert view.state == "on" and view.v_meas is None, view
    finally:
        script.close()


def test_the_first_publications_from_two_engines_do_not_turn_on_into_off(qtbot, spd, panel, monkeypatch):
    """S3: before its own first look, a change of engine between publications is not taken: it looks."""
    script = spd.script()
    script.set_output("CH1", False)
    old = _published(spd)
    script.close()
    other = Instrument(monkeypatch, "siglent-spd3303x")
    s = other.script()
    try:
        s.set_output("CH1", True)
        panel.set_status(_published(other), os.getpid())
        panel.set_status(old, os.getpid())
        assert _state(panel) != "OFF", _state(panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
        _settled(qtbot, panel)
        assert other.opened and _state(panel) == "ON", (_state(panel), other.opened)
    finally:
        s.close()
        panel.shutdown()
        other.engine.close()


def test_a_failed_look_at_a_restarted_service_is_tried_again_on_its_next_publication(qtbot, spd, panel, monkeypatch):
    """S11."""
    _read(qtbot, panel)
    spd.cut = True                          # the old connection: dead, and not yet known to be
    other = Instrument(monkeypatch, "siglent-spd3303x")
    s = other.script()
    try:
        s.set_output("CH1", True)
        for _ in range(3):
            panel.set_status(_published(other), os.getpid())
            _settled(qtbot, panel)
        assert other.opened and _state(panel) == "ON", (_state(panel), other.opened, panel.heard)
    finally:
        s.close()
        panel.shutdown()
        other.engine.close()


@pytest.mark.parametrize("held", ["mouse", "space elsewhere", "rearm"])
def test_a_release_of_another_input_does_not_end_a_press(qtbot, spd, panel, held):
    """S6: a Space let go that was pressed in another box does not end the mouse's press on Confirm OFF."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QApplication

    script = spd.script()
    try:
        script.safe_state() if held == "rearm" else script.set_output("CH3", False)
        _read(qtbot, panel)
        button = panel.rearm_button if held == "rearm" else panel._psu_controls["CH3"]["confirm"]
        panel.show()
        panel.activateWindow()
        box = panel._psu_controls["CH1"]["v_spin"]
        box.setFocus()
        qtbot.wait(30)
        if held != "mouse":
            qtbot.keyPress(box, Qt.Key_Space)
        qtbot.mousePress(button, Qt.LeftButton)
        qtbot.mouseMove(button, QPoint(-10, -10))
        if held == "rearm":
            script.safe_state()
        else:
            script.set_output("CH3", True)
            spd.sim.ignore("OUTPut CH3,OFF", 10)
            script.set_output("CH3", False)
        panel.set_status(_published(spd), os.getpid())
        if held == "mouse":
            qtbot.mouseRelease(button, Qt.RightButton)
        else:
            qtbot.keyRelease(QApplication.focusWidget(), Qt.Key_Space)
        qtbot.wait(20)
        qtbot.mouseMove(button, button.rect().center())
        qtbot.mouseRelease(button, Qt.LeftButton)
        _settled(qtbot, panel)
        if held == "rearm":
            assert spd.engine.view().latched, panel.heard
        else:
            assert spd.engine.view().output("CH3").needs_off, panel.heard
            assert not any("confirmed off by you" in m for m in panel.heard), panel.heard
    finally:
        script.close(clean=False)


@pytest.mark.parametrize("how", ["focus", "disabled", "hidden"])
def test_a_press_cancelled_on_the_way_leaves_nothing_behind(qtbot, spd, panel, how):
    """S12: a press that Qt cancels (focus moves, the button is disabled or hidden) binds no later click."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    script = spd.script()
    try:
        script.set_output("CH3", False)
        _read(qtbot, panel)
        button = panel._psu_controls["CH3"]["confirm"]
        panel.show()
        panel.activateWindow()
        button.setFocus()
        qtbot.wait(30)
        if how == "focus":
            qtbot.keyPress(button, Qt.Key_Space)
            panel._psu_controls["CH1"]["v_spin"].setFocus()
            qtbot.wait(10)
            qtbot.keyRelease(QApplication.focusWidget(), Qt.Key_Space)
        else:
            qtbot.mousePress(button, Qt.LeftButton)
            button.setEnabled(False) if how == "disabled" else button.hide()
            qtbot.wait(10)
        assert panel._pressed == {}, panel._pressed
    finally:
        script.close()


# ---- review 8, batch 2: ON at exactly what is shown -----------------------------------------------------------
def test_on_queued_behind_an_apply_of_a_nearby_current_is_refused(qtbot, spd, panel):
    """T3: 0.006 A applied while 0.001 A is shown again: within the profile's tolerance, not what is shown."""
    spd.sim.outputs["CH1"].i_set = 0.001
    _read(qtbot, panel)
    c = panel._psu_controls["CH1"]
    inside, gate = spd.hold("CH1:CURRent 0.006")
    c["i_spin"].setValue(0.006)
    c["apply"].click()
    try:
        assert inside.wait(5)
        c["i_spin"].setValue(0.001)
        c["toggle"].click()
    finally:
        gate.set()
    _settled(qtbot, panel)
    assert not spd.on(), (spd.sim.setting("CH1"), panel.heard)


def test_on_held_while_two_applies_finish_goes_on_at_what_was_shown_at_the_press_or_not_at_all(qtbot, spd, panel):
    """T5: an older Apply's completion does not clear a newer edit of the same value, and what ON was pressed on
    is what it shows at the release."""
    from PySide6.QtCore import Qt

    _read(qtbot, panel)
    panel.show()
    qtbot.wait(20)
    c = panel._psu_controls["CH1"]
    panel._psu_controls["CH2"]["toggle"].click()        # the panel keeps control
    _settled(qtbot, panel)
    c["v_spin"].setValue(4)
    inside, gate = spd.hold("CH1:VOLTage?")
    c["v_spin"].setValue(5)
    c["apply"].click()
    try:
        assert inside.wait(5)
        c["v_spin"].setValue(30)
        c["apply"].click()
        c["v_spin"].setValue(5)
        shown = c["v_spin"].text()
        qtbot.mousePress(c["toggle"], Qt.LeftButton)
    finally:
        gate.set()
    _settled(qtbot, panel)
    qtbot.mouseRelease(c["toggle"], Qt.LeftButton)
    _settled(qtbot, panel)
    if spd.on():
        assert f"{spd.sim.setting('CH1')[0]:.3f}" in shown, (shown, spd.sim.setting("CH1"), panel.heard)
    assert not spd.on(), (shown, spd.sim.setting("CH1"), panel.heard)


@pytest.mark.parametrize("volts", [5.0625, 5.0004, 5.0005])
def test_on_at_a_setting_on_a_half_step_goes_out(qtbot, spd, panel, volts):
    """T11: the box and the check round alike."""
    spd.sim.outputs["CH1"].v_set = volts
    _read(qtbot, panel)
    panel._psu_controls["CH1"]["toggle"].click()
    _settled(qtbot, panel)
    assert spd.on(), panel.heard


@pytest.mark.parametrize("kind", ["supply", "load"])
def test_an_output_that_cannot_report_its_settings_says_so_and_offers_no_on(qtbot, monkeypatch, kind):
    """T13: no read can make ON checkable: it says so once, and ON is not offered (OFF still is)."""
    from dataclasses import replace

    from metrideck.outputs.profile import compiled

    model = "siglent-sdl1020x" if kind == "load" else "siglent-spd3303x"
    inst = Instrument(monkeypatch, model)
    p = _panel(qtbot, model, model)
    name = "set_level_cc" if kind == "load" else "set_voltage"
    cmds = inst.profile.commands.copy()
    cmds[name] = replace(cmds[name], query=None, readback_verify=False)
    inst.engine.profile = compiled(replace(inst.profile, commands=cmds))
    try:
        if kind == "load":
            _load_in(inst, "CC", on=False)
        p._read_everything()
        _settled(qtbot, p)
        btn = p._load_toggle_btn if kind == "load" else p._psu_controls["CH1"]["toggle"]
        off = p._load_off_btn if kind == "load" else p._psu_controls["CH1"]["off"]
        assert not btn.isEnabled() and off.isEnabled()
        assert "cannot" in btn.toolTip()
        opened = inst.opened
        p.request_load_toggle(True) if kind == "load" else p.request_psu_output("CH1", True)
        _settled(qtbot, p)
        assert not inst.on(LOAD_INPUT if kind == "load" else "CH1")
        assert any("cannot report" in m for m in p.heard), p.heard
        assert inst.opened == opened
    finally:
        p.shutdown()
        assert QThreadPool.globalInstance().waitForDone(10_000)
        inst.engine.close()


def test_input_on_queued_behind_an_apply_of_a_nearby_level_is_refused(qtbot, load):
    """T3, the load: 0.505 A applied while 0.500 A is shown again."""
    p = load.panel
    _load_in(load, "CC", on=False)
    p.request_load_read()
    _settled(qtbot, p)
    inside, gate = load.hold("IMMediate 0.5050")
    p._load_level_spin.setValue(0.505)
    p.request_load_apply()
    try:
        assert inside.wait(5)
        p._load_level_spin.setValue(0.5)
        p._load_toggle_btn.click()
    finally:
        gate.set()
    _settled(qtbot, p)
    assert not load.sim.load_on, (load.sim.level("CC"), p.heard)


# ---- review 8, batch 3: only an input that went down on a button clicks it; a conflict waits for a look -------
@pytest.mark.parametrize("button", ["confirm", "rearm"])
def test_a_key_let_go_that_went_down_elsewhere_does_not_click_a_button_held_by_the_mouse(qtbot, spd, panel, button):
    """T4: Space pressed in a box, the mouse pressed on Confirm OFF (which takes the focus), Space let go with the
    pointer still on it: no click, then or when the mouse is let go off the button."""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QApplication

    script = spd.script()
    try:
        if button == "rearm":
            script.safe_state()
        else:
            script.set_output("CH3", True)
            spd.sim.ignore("OUTPut CH3,OFF", 10)
            script.set_output("CH3", False)
        _read(qtbot, panel)
        btn = panel.rearm_button if button == "rearm" else panel._psu_controls["CH3"]["confirm"]
        panel.show()
        panel.activateWindow()
        box = panel._psu_controls["CH1"]["v_spin"]
        box.setFocus()
        qtbot.wait(30)
        qtbot.keyPress(box, Qt.Key_Space)
        qtbot.mousePress(btn, Qt.LeftButton)
        qtbot.keyRelease(QApplication.focusWidget(), Qt.Key_Space)
        qtbot.wait(20)
        _settled(qtbot, panel)
        qtbot.mouseRelease(btn, Qt.LeftButton, pos=QPoint(-4, -4))
        _settled(qtbot, panel)
        if button == "rearm":
            assert spd.engine.view().latched, panel.heard
        else:
            assert spd.engine.view().output("CH3").needs_off, panel.heard
            assert not any("confirmed off by you" in m for m in panel.heard), panel.heard
    finally:
        script.close(clean=False)


def test_a_click_inside_a_nested_release_does_not_pass_without_its_press(qtbot, spd, panel):
    """T10: the outer release's click is still a person's after a nested one: refused if its press was cancelled."""
    from PySide6.QtCore import Qt

    script = spd.script()
    try:
        script.set_output("CH3", True)
        spd.sim.ignore("OUTPut CH3,OFF", 10)
        script.set_output("CH3", False)
        _read(qtbot, panel)
        btn = panel._psu_controls["CH3"]["confirm"]
        panel.show()
        panel.activateWindow()
        qtbot.mousePress(btn, Qt.LeftButton)

        def nested():
            btn.released.disconnect(nested)
            btn.hide()                          # the press is cancelled
            btn.show()
            qtbot.keyRelease(btn, Qt.Key_Space)
            script.set_output("CH3", False)     # a newer OFF, also not proven
            panel.set_status(_published(spd), os.getpid())
        btn.released.connect(nested)
        qtbot.mouseRelease(btn, Qt.LeftButton)
        _settled(qtbot, panel)
        assert spd.engine.view().output("CH3").needs_off, panel.heard
        assert not any("confirmed off by you" in m for m in panel.heard), panel.heard
    finally:
        script.close(clean=False)


def test_a_third_publication_does_not_settle_two_engines_before_the_panel_has_looked(qtbot, spd, panel, monkeypatch):
    """T7: A, then B (the panel looks), then A again with a newer view: still "may be ON" until the look."""
    script = spd.script()
    script.set_output("CH1", False)
    old, older = _published(spd), None
    script.set_output("CH1", False)
    older, old = old, _published(spd)
    script.close()
    other = Instrument(monkeypatch, "siglent-spd3303x")
    s = other.script()
    gate = None
    try:
        s.set_output("CH1", True)
        inside, gate = other.hold("SYSTem:STATus?")
        panel.set_status(older, os.getpid())
        panel.set_status(_published(other), os.getpid())
        assert inside.wait(5)
        panel.set_status(old, os.getpid())
        assert _state(panel) != "OFF", _state(panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
        gate.set()
        _settled(qtbot, panel)
        assert _state(panel) == "ON", _state(panel)
    finally:
        if gate is not None:
            gate.set()
        s.close()
        panel.shutdown()
        other.engine.close()


def test_the_same_old_publication_again_does_not_make_the_panel_look_again(qtbot, spd, panel, monkeypatch):
    """T14: once a look has settled it, the same publication repeated is nothing new."""
    script = spd.script()
    script.set_output("CH1", False)
    old = _published(spd)
    script.close()
    other = Instrument(monkeypatch, "siglent-spd3303x")
    s = other.script()
    try:
        s.set_output("CH1", True)
        panel.set_status(old, os.getpid())
        panel.set_status(_published(other), os.getpid())
        _settled(qtbot, panel)
        panel.set_status(old, os.getpid())
        _settled(qtbot, panel)
        heard = len(other.sent)
        for _ in range(3):
            panel.set_status(old, os.getpid())
            _settled(qtbot, panel)
        assert len(other.sent) == heard, other.sent[heard:]
        assert _state(panel) == "ON"
    finally:
        s.close()
        panel.shutdown()
        other.engine.close()


# ---- round 10, step 1: ON at exactly the setting read; a refused load ON shows what the load has --------------
def test_on_is_refused_when_the_current_crossed_a_rounding_boundary_since_the_read(qtbot, spd, panel):
    """U1: read at 0.0004 A (shown 0.000 A), 0.0006 A by the click (0.001 A): not switched on."""
    spd.sim.outputs["CH1"].i_set = 0.0004
    _read(qtbot, panel)
    spd.sim.outputs["CH1"].i_set = 0.0006
    qtbot.mouseClick(panel._psu_controls["CH1"]["toggle"], Qt.LeftButton)
    _settled(qtbot, panel)
    assert not spd.on(), panel.heard


def test_input_on_is_refused_when_the_level_crossed_a_rounding_boundary_since_the_read(qtbot, load):
    """U1 on the load."""
    p = load.panel
    load.sim.levels["CC"] = 0.0004
    p.request_load_read()
    _settled(qtbot, p)
    load.sim.levels["CC"] = 0.0006
    qtbot.mouseClick(p._load_toggle_btn, Qt.LeftButton)
    _settled(qtbot, p)
    assert not load.sim.load_on, p.heard


def test_a_refused_input_on_shows_the_mode_the_load_is_in(qtbot, load):
    """U2: read in CC, in CR by the click: refused, and the unedited boxes show CR and its level."""
    p = load.panel
    _load_in(load, "CC", on=False)
    p.request_load_read()
    _settled(qtbot, p)
    load.sim.load_mode = "CR"
    p._load_toggle_btn.click()
    _settled(qtbot, p)
    assert not load.sim.load_on, p.heard
    assert p._load_mode_combo.currentText() == "CR"
    assert p._load_own == ("CR", load.sim.level("CR"))


def test_a_mode_shown_without_its_level_is_still_the_loads(qtbot, load):
    """U2: a view with the mode but no level (its level could not be read) shows that mode, not the one before
    at the old level; ON is not offered on it until the level is read."""
    from dataclasses import replace as _replace
    p = load.panel
    _load_in(load, "CC", on=False)
    p.request_load_read()
    _settled(qtbot, p)
    view = p._status
    out = view.output(LOAD_INPUT)
    p._take_published(_replace(view, seq=view.seq + 1, outputs=tuple(
        _replace(o, mode="CR", level=None) if o.channel == LOAD_INPUT else o for o in view.outputs)))
    p._paint_outputs()
    assert out.mode == "CC"
    assert p._load_mode_combo.currentText() == "CR"
    assert p._load_own is None


# ---- round 10, step 2: which engine the panel is looking at (`EngineTracker`) -----------------------------------
def test_an_old_engines_view_during_a_conflict_does_not_clear_may_be_on_after_an_earlier_look(qtbot, spd, panel,
                                                                                               monkeypatch):
    """U7: the panel looked at A; C publishes CH1 ON; while its look is held, and after that look failed, A's late
    OFF views do not make the outputs OFF again."""
    _read(qtbot, panel)
    old, old2 = _published(spd), _published(spd)
    c = Instrument(monkeypatch, "siglent-spd3303x")
    s = c.script()
    inside, gate = spd.hold("SYSTem:STATus?")
    try:
        s.set_output("CH1", True)
        panel.set_status(_published(c), os.getpid())
        assert inside.wait(5)
        spd.cut = True
        assert panel.outputs_left_on()
        panel.set_status(old, os.getpid())
        assert _state(panel) != "OFF", _state(panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
        gate.set()
        _settled(qtbot, panel)
        panel.set_status(old2, os.getpid())
        assert _state(panel) != "OFF", _state(panel)
        assert any(item.startswith("CH1") for item in panel.outputs_left_on()), panel.outputs_left_on()
    finally:
        gate.set()
        s.close()
        panel.shutdown()
        c.engine.close()


def test_an_engine_that_published_after_a_look_saw_another_is_looked_at(qtbot, spd, panel, monkeypatch):
    """U8: A and B publish; the panel's look sees B; before its end is handled, C replaces B and publishes CH1 ON.
    The panel looks at C (it connects to it) and shows ON, instead of taking C as settled."""
    from PySide6.QtCore import QThreadPool as _Pool
    d = spd.script()
    d.set_output("CH1", False)
    old = _published(spd)
    d.close()
    b = Instrument(monkeypatch, "siglent-spd3303x")
    c = None
    try:
        panel.set_status(old, os.getpid())
        panel.set_status(_published(b), os.getpid())
        assert _Pool.globalInstance().waitForDone(5000)        # the look at B is done; its end not yet handled
        b.cut = True
        c = Instrument(monkeypatch, "siglent-spd3303x")
        s = c.script()
        try:
            s.set_output("CH1", True)
            live = _published(c)
            panel.set_status(live, os.getpid())
            _settled(qtbot, panel)
            for _ in range(3):
                panel.set_status(live, os.getpid())
                _settled(qtbot, panel)
            assert c.opened, "the panel never looked at C"
            assert _state(panel) == "ON", _state(panel)
        finally:
            s.close()
    finally:
        panel.shutdown()
        b.engine.close()
        if c is not None:
            c.engine.close()


def _two_engines_published(spd, panel, monkeypatch, *, live: bool = True):
    """Before the panel has looked: a view of an engine of before, and one of the service's engine now."""
    old = _published(spd)
    now = Instrument(monkeypatch, "siglent-spd3303x")
    if live:
        now.script(keep=True).set_output("CH1", True)
    return old, now


@pytest.mark.parametrize("how", ["publications", "safe state", "off"])
def test_a_conflict_the_panel_cannot_connect_for_is_tried_once_until_there_is_news(qtbot, spd, panel, monkeypatch, how):
    """V4: not even a connection: that is a failed look too. It is not tried over and over, what is shown stays
    unknown, and the next view published looks again."""
    old, now = _two_engines_published(spd, panel, monkeypatch)
    tries, real = [], now._open

    def opening(*a, **kw):
        tries.append(1)
        return real(*a, **kw)
    monkeypatch.setattr(REGISTRY, "open_driver", opening)
    now.cannot_open = RuntimeError("service unavailable")
    try:
        panel.set_status(old, os.getpid())
        if how == "publications":
            panel.set_status(_published(now), os.getpid())
        else:
            panel._tracker.published(now.engine.incarnation, 0)     # the conflict, and a click before the panel looks
            panel.request_safe_state() if how == "safe state" else panel.request_psu_output("CH1", False)
        qtbot.waitUntil(lambda: bool(tries), timeout=2000)
        qtbot.wait(300)
        assert len(tries) == 1 and not panel._busy, (len(tries), panel.heard)
        assert not panel._tracker.looking and _state(panel) == "UNKNOWN", _state(panel)
        now.cannot_open = None
        panel.set_status(_published(now), os.getpid())
        _settled(qtbot, panel)
        assert len(tries) == 2 and _state(panel) == "ON", (len(tries), _state(panel), panel.heard)
    finally:
        panel.shutdown()
        now.engine.close()


@pytest.mark.parametrize("how", ["link lost", "cannot open", "safe state", "assess"])
def test_what_is_shown_goes_stale_in_the_order_of_the_views(qtbot, spd, panel, monkeypatch, how):
    """Marking what is shown stale replaces it, like showing a view does: both under the one lock, or a view that
    arrives in between is lost."""
    _read(qtbot, panel)
    held: list[bool] = []
    real = panel._mark_stale_locked

    def mark() -> None:
        held.append(panel._adopt_lock.locked())
        real()
    monkeypatch.setattr(panel, "_mark_stale_locked", mark)
    if how == "link lost":
        spd.cut = True
        panel.request_psu_read("CH1")
    elif how == "assess":
        spd.sim.reply("SYSTem:STATus?", "ERR -113", count=9)
        panel.assess()
    else:
        with panel._driver_lock:
            panel._close_driver_locked()
        spd.cannot_open = RuntimeError("service unavailable")
        panel.request_safe_state() if how == "safe state" else panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert held and all(held), held
