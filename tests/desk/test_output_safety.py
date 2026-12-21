"""The supply and load panel shows what the instrument said, and the window does not close over a live output."""
from __future__ import annotations

import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytestmark = pytest.mark.skip(reason="plan step 8: the desktop moves onto the output engine and these tests are "
                                     "rewritten on the simulator (they drive the old ScpiProfileDriver fake)")

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.scpi_panel import ScpiInstrumentPanel  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.drivers.scpi_profile import ScpiProfileDriver, make_fake_profile_driver  # noqa: E402
from metrideck.errors import ControlEnded, DsoError  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402

from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_window import StubWorker  # noqa: E402


class Instrument:
    """One simulated instrument that every connection reaches. `broken`: a command with this text fails, and
    with `cut` the link is lost as well."""

    def __init__(self, monkeypatch, model: str) -> None:
        self.profile = REGISTRY.get(model).profile
        self._sim = make_fake_profile_driver(self.profile)
        self.state = self._sim._fake_state
        self.sent: list[str] = []
        self.opened = 0
        self.broken: str | None = None
        self.cut = False
        self.gate: tuple[str, threading.Event, threading.Event] | None = None
        self.ignored: str | None = None         # a command that is accepted and does nothing
        self.control_ended = False              # somebody else has switched it off
        self.released = 0
        monkeypatch.setattr(REGISTRY, "open_driver", self._open)

    def _open(self, *_a, **_k) -> ScpiProfileDriver:
        self.opened += 1
        link = make_fake_profile_driver(self.profile).transport

        def handler(cmd: str):
            if self.gate is not None and self.gate[0] in cmd:
                _text, entered, release = self.gate
                entered.set()
                assert release.wait(10)
            if self.broken is not None and self.broken in cmd:
                link.lost = self.cut
                raise DsoError("no answer")
            self.sent.append(cmd)
            return None if cmd == self.ignored else self._sim.transport._handler(cmd)

        def take_control(*, again: bool = False) -> None:
            self.control_ended = self.control_ended and not again
            if self.control_ended:
                raise ControlEnded("another program switched it off")

        def release_control() -> bool:
            self.released += 1
            return True

        link._handler, link.take_control, link.release_control = handler, take_control, release_control
        return ScpiProfileDriver(self.profile, link, sleep=lambda _s: None)

    def hold(self, text: str) -> tuple[threading.Event, threading.Event]:
        self.gate = (text, threading.Event(), threading.Event())
        return self.gate[1], self.gate[2]

    def ch(self, name: str) -> dict:
        return self.state["channels"][name]


def _settled(qtbot, panel) -> None:
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)


@pytest.fixture
def spd(monkeypatch):
    return Instrument(monkeypatch, "siglent-spd3303x")


@pytest.fixture
def panel(qtbot, spd):
    panel = ScpiInstrumentPanel(InstrumentConfig("spd1", "siglent-spd3303x", address="tcp://192.168.1.50:5025"))
    panel.heard = []
    panel.message.connect(panel.heard.append)
    qtbot.addWidget(panel)
    yield panel
    if spd.gate is not None:
        spd.gate[2].set()
    panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)


def _state(panel, ch: str = "CH1") -> str:
    return panel._psu_controls[ch]["state"].text()


def test_a_new_panel_does_not_claim_to_know_the_output(panel):
    assert _state(panel) == "UNKNOWN"
    assert panel.outputs_left_on() == []


def test_the_boxes_show_the_supplys_own_settings_until_somebody_changes_them(qtbot, spd, panel):
    spd.ch("CH1").update(v_set=3.3, i_set=0.25)
    boxes = panel._psu_controls["CH1"]
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert (boxes["v_spin"].value(), boxes["i_spin"].value()) == (3.3, 0.25)

    boxes["v_spin"].setValue(4.0)
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert boxes["v_spin"].value() == 4.0


def test_apply_before_the_settings_were_read_reads_them_instead(qtbot, spd, panel):
    spd.ch("CH1").update(v_set=3.3, i_set=0.25)
    panel._psu_controls["CH1"]["apply"].click()
    _settled(qtbot, panel)
    assert (spd.ch("CH1")["v_set"], spd.ch("CH1")["i_set"]) == (3.3, 0.25)
    assert panel._psu_controls["CH1"]["v_spin"].value() == 3.3
    assert any("Apply again" in m for m in panel.heard)


def test_apply_on_a_live_output_lowers_before_it_raises(qtbot, spd, panel):
    spd.ch("CH1").update(v_set=3.3, i_set=3.0, on=True)
    panel._psu_controls["CH1"]["v_spin"].setValue(12.0)
    panel._psu_controls["CH1"]["i_spin"].setValue(0.1)
    panel._psu_controls["CH1"]["apply"].click()
    _settled(qtbot, panel)
    assert [c for c in spd.sent if c.startswith(("CH1:VOLTage ", "CH1:CURRent "))] == [
        "CH1:CURRent 0.1000", "CH1:VOLTage 12.0000"]


def test_a_live_output_is_shown_on_when_its_measurement_fails(qtbot, spd, panel):
    spd.ch("CH1")["on"] = True
    spd.broken = "MEASure:VOLTage?"
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert _state(panel) == "ON"


def test_losing_the_link_shows_unknown_and_takes_the_old_readings_away(qtbot, spd, panel):
    spd.ch("CH1")["on"] = True
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert _state(panel) == "ON"
    readings = []
    panel.readings_updated.connect(readings.append)

    spd.broken, spd.cut = "", True
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)

    assert _state(panel).startswith("UNKNOWN (was ON at ")
    assert "5" not in panel._psu_controls["CH1"]["readout"].text()
    assert readings[-1]["CH1.voltage"][0] is None
    assert panel.outputs_left_on() == ["CH1 may be ON"]

    spd.broken = None
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert _state(panel) == "ON", "the next click connects again"
    assert spd.opened == 2


def test_output_off_is_one_click_while_the_state_is_unknown(qtbot, spd, panel):
    spd.ch("CH1")["on"] = True
    panel._psu_controls["CH1"]["off"].click()
    _settled(qtbot, panel)
    assert spd.ch("CH1")["on"] is False
    assert _state(panel) == "OFF"


def test_the_unmeasured_channel_shows_what_was_sent(qtbot, spd, panel):
    panel._psu_controls["CH3"]["toggle"].click()
    _settled(qtbot, panel)
    assert spd.ch("CH3")["on"] is True
    assert _state(panel, "CH3") == "ON sent"
    assert panel.outputs_left_on() == ["CH3 is ON"]
    panel._psu_controls["CH3"]["off"].click()
    _settled(qtbot, panel)
    assert _state(panel, "CH3") == "OFF sent"
    assert panel.outputs_left_on() == []


def test_safe_state_says_which_channel_may_still_be_on(qtbot, spd, panel):
    spd.ch("CH1")["on"] = spd.ch("CH2")["on"] = True
    spd.broken = "OUTPut CH1,OFF"
    panel.safe_state_button.click()
    _settled(qtbot, panel)
    assert (_state(panel, "CH1"), _state(panel, "CH2")) == ("UNKNOWN", "OFF")
    assert any("SAFE STATE FAILED" in m and "CH1" in m and "CH2:" not in m for m in panel.heard)


def test_safe_state_says_what_it_could_not_confirm(qtbot, panel):
    panel.safe_state_button.click()
    _settled(qtbot, panel)
    assert any("CH1, CH2 confirmed OFF" in m and "CH3" in m for m in panel.heard)


def test_a_clicked_output_off_still_runs_when_the_panel_is_closed(qtbot, spd, panel):
    spd.ch("CH1")["on"] = spd.ch("CH2")["on"] = True
    entered, release = spd.hold("MEASure:VOLTage? CH2")
    panel.request_psu_read("CH2")
    assert entered.wait(5)
    panel._psu_controls["CH1"]["off"].click()
    panel._psu_controls["CH2"]["toggle"].click()
    spd.ch("CH2")["on"] = False

    assert panel.shutdown() is False
    release.set()
    qtbot.waitUntil(lambda: panel.shutdown(), timeout=5000)
    assert spd.ch("CH1")["on"] is False
    assert spd.ch("CH2")["on"] is False, "the queued ON is dropped"


def test_the_load_panel_shows_what_the_load_said(qtbot, monkeypatch):
    sdl = Instrument(monkeypatch, "siglent-sdl1020x")
    sdl.state.update(load_on=True, load_mode="CR")
    panel = ScpiInstrumentPanel(InstrumentConfig("sdl1", "siglent-sdl1020x", address="tcp://192.168.1.60:5025"))
    qtbot.addWidget(panel)
    assert panel._load_state_label.text() == "INPUT UNKNOWN"
    panel.request_load_read()
    _settled(qtbot, panel)
    assert panel._load_state_label.text() == "INPUT ON"
    assert (panel._load_mode_combo.currentText(), panel._load_level_spin.value()) == ("CR", 100.0)
    assert panel.outputs_left_on() == ["the input is ON"]
    panel._load_off_btn.click()
    _settled(qtbot, panel)
    assert sdl.state["load_on"] is False
    assert panel._load_state_label.text() == "INPUT OFF"
    panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)


def test_a_new_connection_does_not_forget_what_the_other_outputs_may_be_doing(qtbot, spd, panel):
    spd.ch("CH2")["on"] = True
    panel.request_psu_read("CH2")
    panel._psu_controls["CH3"]["toggle"].click()
    _settled(qtbot, panel)
    spd.broken, spd.cut = "", True
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    spd.broken = None
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert spd.opened == 2
    assert _state(panel, "CH1") == "OFF"
    assert [text.split()[0] for text in panel.outputs_left_on()] == ["CH2", "CH3"]


# ---- Apply sends what a person has chosen ---------------------------------------------------------------

def _settings_sent(spd, ch: str = "CH1") -> list[str]:
    return [c for c in spd.sent if c.startswith((f"{ch}:VOLTage ", f"{ch}:CURRent "))]


def test_apply_with_one_box_edited_reads_the_other_first(qtbot, spd, panel):
    spd.ch("CH1").update(v_set=1.2, i_set=0.04, on=True)
    boxes = panel._psu_controls["CH1"]
    boxes["i_spin"].setValue(0.03)
    boxes["apply"].click()
    _settled(qtbot, panel)
    assert _settings_sent(spd) == []
    assert (boxes["v_spin"].value(), boxes["i_spin"].value()) == (1.2, 0.03)
    boxes["apply"].click()
    _settled(qtbot, panel)
    assert _settings_sent(spd) == ["CH1:CURRent 0.0300"], "the voltage is not this person's to send"


def test_apply_does_not_undo_a_setting_changed_elsewhere_since(qtbot, spd, panel):
    boxes = panel._psu_controls["CH1"]
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    spd.ch("CH1")["v_set"] = 1.8
    boxes["i_spin"].setValue(0.1)
    boxes["apply"].click()
    _settled(qtbot, panel)
    assert (spd.ch("CH1")["v_set"], spd.ch("CH1")["i_set"]) == (1.8, 0.1)
    assert boxes["v_spin"].value() == 1.8


def test_a_value_typed_again_is_chosen_too(qtbot, spd, panel):
    boxes = panel._psu_controls["CH1"]
    for box in ("v_spin", "i_spin"):
        boxes[box].lineEdit().textEdited.emit(boxes[box].text())
    boxes["apply"].click()
    _settled(qtbot, panel)
    assert _settings_sent(spd) == ["CH1:VOLTage 5.0000", "CH1:CURRent 0.5000"]


@pytest.fixture
def load(qtbot, monkeypatch):
    sdl = Instrument(monkeypatch, "siglent-sdl1020x")
    sdl.panel = ScpiInstrumentPanel(InstrumentConfig("sdl1", "siglent-sdl1020x", address="tcp://192.168.1.60:5025"))
    sdl.panel.heard = []
    sdl.panel.message.connect(sdl.panel.heard.append)
    qtbot.addWidget(sdl.panel)
    yield sdl
    if sdl.gate is not None:
        sdl.gate[2].set()
    sdl.panel.shutdown()
    assert QThreadPool.globalInstance().waitForDone(10_000)


def test_a_new_load_mode_needs_a_level_of_its_own(qtbot, load):
    load.state.update(load_on=False, load_mode="CC")
    panel = load.panel
    panel.request_load_read()
    _settled(qtbot, panel)
    level = panel._load_level_spin.value()
    sent = len(load.sent)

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
    assert load.state["load_mode"] == "CR"


def test_a_load_level_alone_is_not_sent_for_a_mode_nobody_has_read(qtbot, load):
    load.state.update(load_on=True, load_mode="CR")
    panel = load.panel
    panel._load_level_spin.setValue(2.0)                # meant as 2 A: the box starts with CC
    panel.request_load_apply()
    _settled(qtbot, panel)
    assert load.state["load_mode"] == "CR"
    assert panel._load_mode_combo.currentText() == "CR" and panel._load_level_spin.value() == 100.0


# ---- what may be on ----------------------------------------------------------------------------------

def test_an_output_off_that_failed_means_it_may_be_on(qtbot, spd, panel):
    spd.ch("CH1")["on"] = True
    spd.broken = "OUTPut CH1,OFF"
    panel.request_psu_output("CH1", False)
    _settled(qtbot, panel)
    assert panel.outputs_left_on() == ["CH1 may be ON"]


@pytest.mark.parametrize("click", ["off", "safe state"])
def test_switching_off_without_a_connection_means_it_may_be_on(qtbot, spd, panel, monkeypatch, click):
    def fail(*_a, **_k):
        raise DsoError("cannot open")

    monkeypatch.setattr(REGISTRY, "open_driver", fail)
    if click == "off":
        panel.request_psu_output("CH1", False)
    else:
        panel.request_safe_state()
    _settled(qtbot, panel)
    left = panel.outputs_left_on()
    assert left == (["CH1 may be ON"] if click == "off" else [f"{ch} may be ON" for ch in ("CH1", "CH2", "CH3")])


def test_switching_on_is_shown_from_the_click(qtbot, spd, panel):
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    entered, release = spd.hold("SYSTem:STATus?")
    panel.request_psu_output("CH1", True)
    assert _state(panel) == "SWITCHING ON…"
    assert entered.wait(5)
    assert _state(panel) == "SWITCHING ON…"
    release.set()
    _settled(qtbot, panel)
    assert _state(panel) == "ON"


def test_a_live_load_that_is_given_a_new_mode_is_not_switched_on_again_after_closing(qtbot, load):
    load.state.update(load_on=True, load_mode="CC")
    panel = load.panel
    panel._load_mode_combo.setCurrentText("CR")
    panel._load_level_spin.setValue(50)
    entered, release = load.hold("RESistance:LEVel:IMMediate?")
    panel.request_load_apply()
    assert entered.wait(5)
    assert panel.outputs_left_on() == ["the input may be ON"]
    assert panel.shutdown() is False
    release.set()
    _settled(qtbot, panel)
    assert load.state["load_on"] is False


# ---- other programs ----------------------------------------------------------------------------------

def test_the_panel_lets_other_programs_in_after_each_change(qtbot, spd, panel):
    panel.request_psu_output("CH1", True)
    _settled(qtbot, panel)
    assert spd.released == 1
    panel.request_psu_read("CH1", kind="poll")
    _settled(qtbot, panel)
    assert spd.released == 1


def test_after_somebody_else_switched_off_only_a_new_click_switches_on(qtbot, spd, panel):
    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    spd.control_ended = True
    panel.request_psu_output("CH1", True)
    panel.request_psu_output("CH2", True)               # clicked before anybody knew
    _settled(qtbot, panel)
    assert not spd.ch("CH1")["on"] and not spd.ch("CH2")["on"]
    assert any("another program switched it off" in m for m in panel.heard)

    panel.request_psu_read("CH1")
    _settled(qtbot, panel)
    assert spd.control_ended, "reading is no reason to take it back"
    panel.request_psu_output("CH1", True)
    _settled(qtbot, panel)
    assert spd.ch("CH1")["on"]


# ---- closing the window ------------------------------------------------------------------------------

@pytest.fixture
def window(qtbot, spd, tmp_path, monkeypatch):
    registry.add_instrument("siglent-spd3303x", address="tcp://192.168.1.50:5025")
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker(),
                     make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win, before_close_func=lambda w: setattr(w, "answer", QMessageBox.StandardButton.No))
    win.show()
    win.asked, win.warned, win.answer = [], [], QMessageBox.StandardButton.Cancel
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: win.asked.append(a[2]) or win.answer))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a: win.warned.append(a[2])))
    win.supply = win.meters_page.panels["siglent-spd3303x"]
    return win


def _switch_on(qtbot, win) -> None:
    win.supply.request_psu_output("CH1", True)
    _settled(qtbot, win.supply)


def test_cancel_keeps_the_window_open_and_the_output_on(qtbot, spd, window):
    _switch_on(qtbot, window)
    assert window.close() is False
    assert window.isVisible() and spd.ch("CH1")["on"]
    assert len(window.asked) == 1 and "CH1 is ON" in window.asked[0]


def test_yes_switches_off_and_closes_once_that_is_confirmed(qtbot, spd, window):
    _switch_on(qtbot, window)
    window.answer = QMessageBox.StandardButton.Yes
    window.close()
    assert window.isVisible(), "not before the supply has confirmed it"
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert spd.ch("CH1")["on"] is False
    assert len(window.asked) == 1


def test_no_closes_and_leaves_the_output_on(qtbot, spd, window):
    _switch_on(qtbot, window)
    window.answer = QMessageBox.StandardButton.No
    window.close()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert spd.ch("CH1")["on"] is True


def test_the_window_stays_open_and_says_so_when_switching_off_fails(qtbot, spd, window):
    _switch_on(qtbot, window)
    window.answer = QMessageBox.StandardButton.Yes
    spd.broken = "OUTPut CH1,OFF"
    window.close()
    qtbot.waitUntil(lambda: bool(window.warned), timeout=5000)
    assert window.isVisible()
    assert "CH1 may be ON" in window.warned[0]


def test_a_safe_state_still_running_is_waited_for_in_sight(qtbot, spd, window):
    entered, release = spd.hold("OUTPut CH1,OFF")
    window.supply.safe_state_button.click()
    assert entered.wait(5)
    window.close()
    assert window.isVisible()
    release.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert window.asked == []


def test_nothing_is_asked_when_the_outputs_are_off(qtbot, window):
    window.supply.request_psu_read(None)
    _settled(qtbot, window.supply)
    window.close()
    assert not window.isVisible()
    assert window.asked == []


@pytest.mark.parametrize("ch,lost_at", [("CH1", "SYSTem:STATus?"), ("CH3", "OUTPut CH3,ON")])
def test_it_asks_when_the_link_is_lost_right_after_on_was_sent(qtbot, spd, window, ch, lost_at):
    window.supply.request_psu_read(None)
    _settled(qtbot, window.supply)
    spd.broken, spd.cut = lost_at, True
    window.supply.request_psu_output(ch, True)
    _settled(qtbot, window.supply)
    assert window.close() is False
    assert len(window.asked) == 1 and f"{ch} may be ON" in window.asked[0]


def test_it_asks_after_a_safe_state_that_failed(qtbot, spd, window):
    spd.broken = ""
    window.supply.safe_state_button.click()
    _settled(qtbot, window.supply)
    assert window.close() is False
    assert "CH1 may be ON" in window.asked[0]


def test_it_does_not_ask_about_an_on_that_was_never_sent(qtbot, spd, window):
    window.supply._psu_controls["CH1"]["known"] = True
    window.supply._enqueue("user", lambda drv: drv.apply_output("CH1", volts=99.0, on=True), lambda _r, _e: None)
    _settled(qtbot, window.supply)
    window.close()
    assert window.asked == []


def test_it_asks_after_an_off_that_did_nothing(qtbot, spd, window):
    spd.ch("CH1")["on"] = True
    spd.ignored = "OUTPut CH1,OFF"
    window.supply.request_psu_output("CH1", False)
    _settled(qtbot, window.supply)
    assert window.close() is False
    assert len(window.asked) == 1 and "CH1" in window.asked[0]


def _cannot_confirm_ch3(qtbot, spd, window) -> None:
    window.supply.request_psu_output("CH3", True)
    _settled(qtbot, window.supply)
    spd.ignored = "OUTPut CH3,OFF"
    window.answer = QMessageBox.StandardButton.Yes


def test_an_output_that_cannot_confirm_its_off_is_for_the_person_to_check(qtbot, spd, window):
    _cannot_confirm_ch3(qtbot, spd, window)
    window.close()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert len(window.asked) == 2
    assert "CH3" in window.asked[1] and "cannot confirm" in window.asked[1]


def test_and_the_window_stays_open_if_they_do_not(qtbot, spd, window, monkeypatch):
    _cannot_confirm_ch3(qtbot, spd, window)
    buttons = QMessageBox.StandardButton
    monkeypatch.setattr(QMessageBox, "question", staticmethod(
        lambda *a: window.asked.append(a[2]) or (buttons.Yes if len(window.asked) == 1 else buttons.Cancel)))
    window.close()
    qtbot.waitUntil(lambda: len(window.asked) == 2, timeout=5000)
    qtbot.wait(200)
    assert window.isVisible()
    assert window.close() is False
    assert len(window.asked) == 3 and "cannot confirm" in window.asked[2]


@pytest.mark.parametrize("what", ["ask_release", "override"])
def test_the_status_bars_buttons_reach_the_program_in_control(qtbot, window, monkeypatch, what):
    script = {"name": "script", "pid": 4120, "kind": "client", "id": 3}
    called = []
    monkeypatch.setattr(ScpiInstrumentPanel, f"_{what}_now", lambda self: called.append(what) or (
        script if what == "override" else ("script", True)))
    window.tabs.setCurrentWidget(window.meters_page)
    window.meters_page.select("siglent-spd3303x")
    window._on_service_status({"instruments": {"siglent-spd3303x": {
        "id": "siglent-spd3303x", "model": "siglent-spd3303x", "port": "tcp://192.168.1.50:5025", "state": "open",
        "error": None, "identity": "x", "holder": None, "since": None, "controller": script, "waiting": [],
        "retiring": False}}})
    assert window.desk_status.override_button.isVisibleTo(window)
    window.answer = QMessageBox.StandardButton.Yes
    (window._on_override if what == "override" else window._on_ask_release)()
    _settled(qtbot, window.supply)
    assert called == [what]
    if what == "override":
        assert "script" in window.asked[0] and "4120" in window.asked[0]
