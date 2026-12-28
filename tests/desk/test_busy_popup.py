"""Somebody wants to change a supply or load that a script is using: wait for it, or stop it. Nothing is ever sent by itself."""
from __future__ import annotations

import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QLabel, QPushButton, QWidget  # noqa: E402

from metrideck.desk import busy_popup  # noqa: E402
from metrideck.desk.busy_popup import Busy, BusyPopup, Holder, StoppedBar, also_controlled, holder_of  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.supplies_page import SuppliesPage  # noqa: E402
from metrideck.drivers.scpi_profile import LOAD_INPUT  # noqa: E402
from metrideck.errors import DsoError, StaleDecision  # noqa: E402
from metrideck.service.bench import BenchResult  # noqa: E402
from metrideck.service.stopped import StoppedProgram, Stopping  # noqa: E402

from service.conftest import other_pid  # noqa: E402
from .looks import fonts, press, says, seen  # noqa: E402,F401
from .output_rig import LOAD, SCRIPT_PID, SUPPLY, Panel  # noqa: E402
from .test_supplies_page import bench, config, make_window  # noqa: E402,F401  (fixtures)

ME, SCRIPT, OTHER = os.getpid(), "ripple_test.py", "soak.py"
OTHER_SCRIPT_PID = other_pid(1)
RIPPLE = Holder("fixture", "fixture", "ab12-1", SCRIPT, SCRIPT_PID)
WAIT, STOP, CANCEL, CLOSE = "Wait until it is done", "Stop the script", "Cancel", "Close"


def power(ident: str, model: str = SUPPLY, by: tuple[str, str, int] | None = (f"{SCRIPT}#1", SCRIPT, SCRIPT_PID)) -> dict:
    session, name, pid = by or (None, None, 0)
    return {ident: {"id": ident, "model": model, "state": "open", "holder": None,
                    "outputs": {"controller": session, "controller_name": name, "controller_pid": pid}}}


def board(ident: str = "fixture", by: tuple[str, str, int] | None = ("ab12-1", SCRIPT, SCRIPT_PID)) -> dict:
    entry = power(ident, "bench-fixture", by)[ident]
    entry["io"] = entry.pop("outputs")
    return {ident: entry}


def status(*instruments: dict, stopped: tuple[StoppedProgram, ...] = ()) -> dict:
    return {"protocol": 2, "instruments": {ident: entry for some in instruments for ident, entry in some.items()},
            "stopped": [{"pid": p.pid, "name": p.name, "at": p.at} for p in stopped]}


# ---- the popup itself ------------------------------------------------------------------------------------------
@pytest.fixture
def popup(qtbot):
    popup = BusyPopup(RIPPLE, ["the supply spd3303x"], "dut_power")
    qtbot.addWidget(popup)
    popup.show()
    return popup


def offered(popup: BusyPopup) -> list[str]:
    return [b.text() for b in popup.buttons()]


def test_the_popup_says_who_has_it_and_what_stopping_does(popup):
    assert popup.text() == (
        "ripple_test.py is using fixture\n"
        "It also controls the supply spd3303x. Your change to dut_power was not sent.\n"
        "Stopping it switches its supplies and loads off first, then puts its boards at their safe values.\n"
        "The script ends with an error.")
    assert offered(popup) == [WAIT, STOP, CANCEL]
    assert not popup.isModal()


def test_a_script_with_one_instrument_and_one_with_three(qtbot):
    for also, line in (([], "Your change to CH1 was not sent."),
                       (["the load a", "the board b"], "It also controls the load a and the board b. Your change to CH1 was not sent."),
                       (["the load a", "the board b", "the supply c"],
                        "It also controls the load a, the board b and the supply c. Your change to CH1 was not sent.")):
        popup = BusyPopup(RIPPLE, also, "CH1")
        qtbot.addWidget(popup)
        assert popup.text().splitlines()[1] == line


def test_another_window_is_not_called_a_script(qtbot):
    popup = BusyPopup(Holder("psu", "psu", "MetriDeck#3", "MetriDeck", 777), [], "CH1")
    qtbot.addWidget(popup)
    assert popup.text().startswith("Another MetriDeck window is using psu\n") and "script" not in popup.text()
    assert "Stop the other window" in offered(popup)


def test_a_check_is_not_a_change_to_something(qtbot):
    popup = BusyPopup(RIPPLE, [], "a check")
    qtbot.addWidget(popup)
    assert popup.text().splitlines()[1] == "The check was not started."
    popup.show_results(Stopping(StoppedProgram(SCRIPT_PID, SCRIPT, 0.0), ()))
    assert popup.text().endswith("until you allow it again. The check was not started: click again.")


def test_what_may_still_be_on_stands_first(popup):
    popup.show_results(Stopping(StoppedProgram(SCRIPT_PID, SCRIPT, 0.0), (
        BenchResult("spd3303x", "CH1", "failed", "no answer"), BenchResult("spd3303x", "CH3", "unconfirmed"),
        BenchResult("spd3303x", "CH2", "confirmed"), BenchResult("fixture", "dut_power", "confirmed"))), {"fixture"})
    lines = popup.text().splitlines()
    colours = [label.styleSheet() for label in seen(popup._scroll.widget(), QLabel)]
    assert len(set(colours[:3])) == 3 and colours[2:] == [""] * 4, "red, amber, and the rest as any text"
    assert lines[0] == "ripple_test.py is stopped"
    assert lines[1:5] == ["spd3303x CH1: MAY STILL BE ON. no answer",
                          "spd3303x CH3: was told to go off and cannot report itself: look at it",
                          "spd3303x CH2: is off", "fixture dut_power: is at its safe value"]
    assert "goes on trying" in lines[5] and offered(popup) == [CLOSE]


def test_a_script_that_had_nothing_on(popup):
    popup.show_results(Stopping(StoppedProgram(SCRIPT_PID, SCRIPT, 0.0), ()))
    assert popup.text().splitlines()[1] == "It had switched nothing on." and "trying" not in popup.text()


def test_while_it_is_being_stopped_the_popup_says_what_happens(popup):
    popup.show_stopping()
    assert popup.text() == (
        "Stopping ripple_test.py…\n"
        "Its supplies and loads go off first, then its boards go to their safe values.\n"
        "If an instrument does not answer, this takes about half a minute.")
    assert not offered(popup)


def test_why_it_was_not_stopped_reads_as_a_sentence(popup):
    popup.show_error("the MetriDeck service is not running")
    assert popup.text() == "ripple_test.py was not stopped\nThe MetriDeck service is not running"


@pytest.mark.parametrize("count", [0, 3, 8, 60])
def test_the_popup_is_as_high_as_its_text(popup, qtbot, fonts, count):  # noqa: F811
    popup.setFont(fonts)
    popup.show_results(Stopping(StoppedProgram(SCRIPT_PID, SCRIPT, 0.0), tuple(
        BenchResult("spd3303x", f"CH{n}", "failed", "no answer from tcp://192.168.1.50:5025 within 30 s") for n in range(count))))
    qtbot.wait(10)
    lines = seen(popup._scroll.widget(), QLabel)
    blank = popup._scroll.viewport().height() - (lines[-1].geometry().bottom() + 1)
    hidden = popup._scroll.verticalScrollBar().maximum()
    if count == 60:
        assert hidden > 0 and popup.height() < 500                  # a long list is scrolled, and the buttons stay in sight
    else:
        assert hidden == 0 and 0 <= blank <= 4, (blank, popup.height())
    assert popup.buttons()[0].geometry().bottom() < popup.height()


@pytest.mark.parametrize("theme", ["apply_dark", "apply_light"])
def test_the_text_stands_on_the_colour_of_the_popup(popup, qapp, theme):
    from metrideck.service import theme as themes
    before = qapp.palette()
    try:
        getattr(themes, theme)(qapp)
        popup.setStyleSheet(themes.desk_stylesheet(theme == "apply_dark"))
        image = popup.grab().toImage()
        area = popup._scroll.geometry()
        assert image.pixelColor(area.right() - 1, area.bottom() - 1) == image.pixelColor(3, 3)
    finally:
        qapp.setPalette(before)


def test_nothing_is_pressed_by_accident(popup, qtbot):
    """Enter does not stop a script, and Escape closes the popup."""
    stop = next(b for b in popup.buttons() if b.text() == STOP)
    assert not stop.isDefault() and not stop.autoDefault()
    with qtbot.waitSignal(popup.cancelled, timeout=1000):
        qtbot.keyClick(popup, Qt.Key_Escape)
    assert not popup.isVisible()


# ---- who has it, from the service's status -----------------------------------------------------------------------
def test_who_has_it():
    now = status(power("psu"), board())
    assert holder_of(now, "psu", ME) == Holder("psu", "psu", "ripple_test.py#1", SCRIPT, SCRIPT_PID)
    assert holder_of(now, "fixture", ME) == RIPPLE


@pytest.mark.parametrize("now", [None, status(), status(power("psu", by=None)), {"instruments": {"psu": {"outputs": None}}},
                                 status(power("psu", by=("MetriDeck#1", "MetriDeck", ME)))])
def test_nobody_else_has_it(now):
    assert holder_of(now, "psu", ME) is None


def test_what_else_it_has():
    now = status(power("psu"), power("eload", LOAD), board(), power("free", by=None),
                 power("theirs", by=(f"{OTHER}#1", OTHER, 4121)))
    assert also_controlled(now, holder_of(now, "psu", ME)) == ["the load eload", "the board fixture"]
    assert also_controlled(now, holder_of(now, "theirs", ME)) == []


def test_two_programs_that_do_not_say_which_process_they_are_have_nothing_in_common():
    now = status(power("psu", by=("a.vi#1", "a.vi", 0)), power("eload", LOAD, by=("b.vi#1", "b.vi", 0)))
    assert holder_of(now, "eload", ME).name == "b.vi"
    assert also_controlled(now, holder_of(now, "psu", ME)) == []


# ---- when it comes up: the panel ---------------------------------------------------------------------------------
@pytest.fixture
def heard(panel):
    said: list[str] = []
    panel.w.busy.connect(said.append)
    return said


def test_on_and_apply_ask_while_a_script_controls_the_supply(spd, panel, heard):
    panel.read()
    spd.script(SCRIPT).set_output("CH2", True)
    panel.publish()
    spd.sent.clear()
    tried: list[bool] = []
    panel.w.changing.connect(lambda: tried.append(True))
    panel.click("toggle")
    assert heard == ["CH1"]
    panel.box("v").setValue(4.0)
    panel.click("apply")
    assert heard == ["CH1", "CH1"]
    panel.click("toggle", "CH3")
    assert heard[-1] == "CH3"
    assert not spd.on("CH1") and not [c for c in spd.sent if c.startswith(("OUTP", "CH1:"))], spd.sent
    assert panel.box("v").value() == 4.0, "what was typed is kept"
    assert not tried, "the service was not even asked"


def test_and_so_do_those_of_a_load(sdl, load):
    heard: list[str] = []
    load.w.busy.connect(heard.append)
    load.read()
    sdl.script(SCRIPT).apply_input(mode="CC", level=0.4, on=True)
    load.publish()
    load.click("toggle")
    load.w._load_level_spin.setValue(0.3)
    load.w._load_apply_btn.click()
    load.settle()
    assert heard == ["the input", "the input"] and sdl.sim.level("CC") == 0.4
    load.w._load_off_btn.click()
    load.settle()
    assert len(heard) == 2 and not sdl.on(LOAD_INPUT), "switching off never asks"


def test_a_script_that_takes_it_between_press_and_release(qtbot, spd, panel, heard):
    panel.read()
    panel.w.show()
    on = panel.button("toggle")
    qtbot.mousePress(on, Qt.LeftButton)
    spd.script(SCRIPT).set_output("CH2", True)
    panel.publish()
    qtbot.mouseRelease(on, Qt.LeftButton)
    panel.settle()
    assert heard == ["CH1"] and not spd.on("CH1")


@pytest.mark.parametrize("what", ["on", "apply"])
def test_the_service_says_so_before_the_status_does(spd, panel, heard, what):
    panel.read()
    if what == "apply":
        panel.box("v").setValue(4.0)
    spd.script(SCRIPT).set_output("CH2", True)
    spd.sent.clear()
    panel.click("toggle" if what == "on" else "apply")
    assert heard == ["CH1"] and not spd.on("CH1") and not spd.settings_sent()


def test_looking_and_switching_off_never_ask(qtbot, spd, panel, heard):
    script = spd.script(SCRIPT)
    script.set_output("CH1", True)
    script.set_output("CH3", True)
    panel.publish()
    qtbot.mouseClick(panel.w.read_button, Qt.LeftButton)
    panel.settle()
    panel.click("off")
    assert not spd.on("CH1")
    panel.click("off", "CH3")
    panel.click("confirm", "CH3")
    panel.safe_state()
    assert heard == []


def test_what_an_ended_script_left_on_can_be_changed_at_once(spd, panel, heard):
    with spd.script(SCRIPT, keep=True) as script:
        script.set_output("CH2", True)
    panel.read()
    panel.switch(True)
    assert heard == [] and spd.on("CH1") and spd.on("CH2")


def test_this_window_never_asks_to_stop_itself(spd, panel, heard):
    """It controls the supply with a session the panel does not know: after another window has stopped this one, say."""
    spd.script("MetriDeck", ME).set_output("CH2", True)
    panel.publish()
    panel.read()
    assert "Controlled by" not in panel.w._control_label.text()
    panel.switch(True)
    assert heard == [] and not spd.on("CH1") and panel.said("is controlled by MetriDeck")


def test_an_error_of_the_instrument_is_not_a_script(spd, panel, heard):
    panel.read()
    spd.fail("OUTPut CH1,ON")
    panel.switch(True)
    assert heard == [] and panel.heard


def test_nor_is_one_while_the_status_shows_a_script(spd, panel, heard):
    """The status says meanwhile that a script has it. What went wrong is still said."""
    panel.read()
    spd.sim.fail("OUTPut CH1,ON", when="after", exc=DsoError("no answer"), count=10)
    pause = spd.hold("OUTPut CH1,ON")
    panel.click("toggle", wait=False)
    assert pause.inside.wait(5)
    public = spd.published()
    public["outputs"] |= {"controller": "ripple_test.py#9", "controller_name": SCRIPT, "controller_pid": SCRIPT_PID,
                          "seq": public["outputs"]["seq"] + 100}
    panel.publish(public)
    assert "Controlled by ripple_test.py" in panel.w._control_label.text()
    pause.go.set()
    panel.settle()
    assert heard == [] and panel.said("no answer")


def test_the_card_says_what_a_click_would_do(spd, panel):
    spd.script(SCRIPT).set_output("CH2", True)
    panel.publish()
    text = panel.w._control_label.text()
    assert text.startswith(f"Controlled by ripple_test.py (PID {SCRIPT_PID})") and "wait" in text and "Override" not in text


# ---- waiting -----------------------------------------------------------------------------------------------------
class Service:
    """What the window asks of it. `answer`: what comes back, or is raised, once `go` is set."""

    def __init__(self) -> None:
        self.asked: list[tuple] = []
        self.allowed: list[int] = []
        self.answer: Stopping | Exception = Stopping(StoppedProgram(SCRIPT_PID, SCRIPT, 0.0), ())
        self.go = threading.Event()
        self.go.set()
        self.on: list[threading.Thread] = []

    def stop(self, instrument: str, controller: str, pid: int) -> Stopping:
        self.asked.append((instrument, controller, pid))
        self.on.append(threading.current_thread())
        assert self.go.wait(5)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def allow(self, pid: int) -> None:
        self.allowed.append(pid)
        if isinstance(self.answer, Exception):
            raise self.answer


class Desk:
    """`busy` as the window has it, and the person in front of it."""

    def __init__(self, qtbot, busy: Busy, service: Service) -> None:
        self.qtbot, self.busy, self.service = qtbot, busy, service
        self.messages: list[str] = []
        busy.message.connect(self.messages.append)

    def shows(self, *instruments: dict, **kw) -> None:
        self.busy.set_status(status(*instruments, **kw), ME)

    def popup(self, ident: str = "psu") -> BusyPopup | None:
        popup = self.busy.popup_of(ident)
        return popup if popup is not None and popup.isVisible() else None

    def asks(self, ident: str = "psu", what: str = "CH1") -> BusyPopup:
        self.busy.ask(ident, what)
        assert self.popup(ident) is not None
        return self.popup(ident)

    def until(self, reached) -> None:
        self.qtbot.waitUntil(reached, timeout=5000)


@pytest.fixture
def service():
    return Service()


@pytest.fixture
def desk(qtbot, monkeypatch, service):
    monkeypatch.setattr(busy_popup, "FREE_FOR_S", 0.3)
    monkeypatch.setattr(busy_popup, "LOOK_S", 0.3)
    window = QWidget()
    busy = Busy(window, stop=service.stop, allow=service.allow)

    def ends(_w) -> None:
        service.go.set()
        busy.shutdown()
    qtbot.addWidget(window, before_close_func=ends)
    window.show()
    desk = Desk(qtbot, busy, service)
    desk.shows(power("psu"), power("eload", LOAD))
    return desk


def test_free_means_for_a_second():
    assert busy_popup.FREE_FOR_S == 1.0


def test_waiting_until_it_is_free(desk):
    press(desk.asks(), WAIT)
    assert desk.popup() is None
    assert desk.busy.note_of("psu") == "Waiting for ripple_test.py" and desk.busy.waiting("psu")
    desk.shows(power("psu", by=None))
    assert desk.busy.waiting("psu"), "it may take it again at once"
    desk.until(lambda: not desk.busy.waiting("psu"))
    free = "psu is free again. Click again to change it."
    assert desk.busy.note_of("psu") == free and desk.messages == [free]
    assert desk.service.asked == []


def test_free_and_locked_is_not_click_again(desk):
    def psu(latched: bool) -> dict:
        entry = power("psu", by=None)
        entry["psu"]["outputs"]["latched"] = latched
        return entry
    press(desk.asks(), WAIT)
    desk.shows(psu(True))
    desk.until(lambda: not desk.busy.waiting("psu"))
    locked = "psu is free again, but locked by a Safe State: enable it again first."
    assert desk.busy.note_of("psu") == locked and desk.messages == [locked]
    told = []
    desk.busy.changed.connect(lambda: told.append(desk.busy.note_of("psu")))
    desk.shows(psu(False))
    assert told == ["psu is free again. Click again to change it."]


def test_taken_again_in_time_it_goes_on_waiting(desk):
    press(desk.asks(), WAIT)
    for _ in range(3):
        desk.shows(power("psu", by=None))
        desk.qtbot.wait(150)
        desk.shows(power("psu", by=(f"{OTHER}#1", OTHER, 4121)))
        desk.qtbot.wait(100)
    assert desk.busy.waiting("psu") and desk.busy.note_of("psu") == "Waiting for soak.py" and desk.messages == []


def test_news_that_change_nothing_do_not_put_the_second_off(desk):
    press(desk.asks(), WAIT)
    stop = threading.Event()

    def news() -> bool:
        desk.shows(power("psu", by=None))
        return not desk.busy.waiting("psu")
    desk.qtbot.waitUntil(news, timeout=2000)
    stop.set()


def test_a_service_that_has_gone_says_nothing_about_who_has_it(desk):
    press(desk.asks(), WAIT)
    desk.busy.set_status(None, ME)
    desk.qtbot.wait(400)
    assert desk.busy.waiting("psu") and desk.messages == []
    desk.shows(power("psu", by=None))
    desk.until(lambda: not desk.busy.waiting("psu"))


def test_an_instrument_that_was_removed_is_not_waited_for(desk):
    press(desk.asks(), WAIT)
    desk.shows(power("eload", LOAD))
    desk.qtbot.wait(400)
    assert not desk.busy.waiting("psu") and desk.busy.note_of("psu") == "" and desk.messages == []


def test_not_waiting_any_more(desk):
    press(desk.asks(), WAIT)
    desk.busy.do_not_wait("psu")
    desk.shows(power("psu", by=None))
    desk.qtbot.wait(400)
    assert desk.busy.note_of("psu") == "" and desk.messages == []


def test_that_it_is_free_is_said_until_somebody_has_it(desk):
    press(desk.asks(), WAIT)
    desk.shows(power("psu", by=None))
    desk.until(lambda: desk.busy.note_of("psu").endswith("Click again to change it."))
    desk.shows(power("psu", by=("MetriDeck#1", "MetriDeck", ME)))
    assert desk.busy.note_of("psu") == ""


def test_cancel_changes_nothing(desk):
    press(desk.asks(), CANCEL)
    assert desk.popup() is None and desk.busy.note_of("psu") == "" and desk.service.asked == []


def test_asked_twice_there_is_one_popup(desk):
    first = desk.asks(what="CH1")
    assert desk.asks(what="CH2") is first and "Your change to CH2" in first.text()
    assert desk.asks("eload", "the input") is not first


# ---- the status is late ------------------------------------------------------------------------------------------
def test_asked_before_the_status_shows_who_has_it(desk):
    desk.shows(power("psu", by=None))
    desk.busy.ask("psu", "CH1")
    assert desk.popup() is None
    desk.shows(power("psu"))
    assert desk.popup() is not None and "Your change to CH1 was not sent." in desk.popup().text()


def test_a_check_met_a_script_only_for_a_moment(desk):
    desk.shows(power("psu", by=None))
    desk.busy.ask("psu", "a check")
    desk.until(lambda: bool(desk.messages))
    assert desk.messages == ["psu: another program was using it just then. The check was not started. Click again."]


def test_it_was_only_for_a_moment(desk):
    desk.shows(power("psu", by=None))
    desk.busy.ask("psu", "CH1")
    desk.until(lambda: bool(desk.messages))
    assert "psu" in desk.messages[0] and "was not sent" in desk.messages[0] and "Click again" in desk.messages[0]
    desk.shows(power("psu"))
    assert desk.popup() is None, "that was another question"


# ---- stopping ----------------------------------------------------------------------------------------------------
def test_stop_says_what_became_of_each_output(desk):
    desk.service.answer = Stopping(StoppedProgram(SCRIPT_PID, SCRIPT, 0.0), (BenchResult("psu", "CH1", "confirmed"),))
    desk.service.go.clear()
    popup = desk.asks()
    press(popup, STOP)
    assert popup.text().startswith("Stopping ripple_test.py…") and offered(popup) == []
    desk.service.go.set()
    desk.until(lambda: "psu CH1: is off" in popup.text())
    assert desk.service.asked == [("psu", "ripple_test.py#1", SCRIPT_PID)]
    assert desk.service.on[0] is not threading.main_thread()
    press(popup, CLOSE)
    assert desk.popup() is None


def test_while_it_is_being_stopped_it_is_not_stopped_again(desk):
    """Neither from the card nor by another click on what one wants to change."""
    desk.service.go.clear()
    popup = desk.asks()
    press(popup, STOP)
    popup.reject()
    desk.busy.stop("psu")
    assert popup.isVisible() and popup.text().startswith("Stopping")
    popup.reject()
    assert desk.asks().text().startswith("Stopping")
    desk.service.go.set()
    desk.until(lambda: "is stopped" in popup.text())
    assert len(desk.service.asked) == 1


def test_after_a_stop_neither_card_of_the_script_waits(desk):
    desk.shows(power("psu"), power("eload", LOAD), power("third", by=(f"{OTHER}#1", OTHER, 4121)))
    for ident in ("psu", "eload", "third"):
        press(desk.asks(ident), WAIT)
    desk.busy.stop("psu")                                       # the button on its card
    desk.until(lambda: not desk.busy.waiting("psu"))
    assert not desk.busy.waiting("eload") and desk.busy.waiting("third")
    assert desk.popup("psu").text().startswith("ripple_test.py is stopped")
    desk.shows(power("psu", by=None), power("eload", LOAD, by=None), power("third", by=(f"{OTHER}#1", OTHER, 4121)))
    desk.qtbot.wait(400)
    assert desk.busy.note_of("psu") == desk.busy.note_of("eload") == ""


def test_what_may_still_be_on_is_shown_although_the_popup_was_closed(desk):
    desk.service.answer = Stopping(StoppedProgram(SCRIPT_PID, SCRIPT, 0.0), (BenchResult("psu", "CH1", "failed", "no answer"),))
    desk.service.go.clear()
    popup = desk.asks()
    press(popup, STOP)
    popup.close()
    desk.service.go.set()
    desk.until(lambda: desk.popup() is not None)
    assert "psu CH1: MAY STILL BE ON. no answer" in desk.popup().text()


@pytest.mark.parametrize("late", [False, True])
def test_another_program_has_it_by_then(desk, late):
    """It asks again, about that one. Whether the status shows it before the answer comes, or after."""
    theirs = [power("psu", by=(f"{OTHER}#1", OTHER, 4121)), power("eload", LOAD)]
    desk.service.answer = StaleDecision("another program controls psu by now")
    desk.service.go.clear()
    popup = desk.asks()
    press(popup, STOP)
    if not late:
        desk.shows(*theirs)
    desk.service.go.set()
    if late:
        desk.until(lambda: desk.service.on and not desk.service.on[0].is_alive())
        desk.qtbot.wait(50)
        desk.shows(*theirs)
    desk.until(lambda: "soak.py is using psu" in popup.text())
    assert "ripple_test.py has let go of it. Nothing was stopped." in popup.text() and offered(popup) == [WAIT, STOP, CANCEL]
    assert "the load" not in popup.text(), "that belongs to the other one"
    desk.service.answer = Stopping(StoppedProgram(OTHER_SCRIPT_PID, OTHER, 0.0), ())
    press(popup, STOP)
    desk.until(lambda: popup.text().startswith("soak.py is stopped"))
    assert desk.service.asked[-1] == ("psu", "soak.py#1", 4121)


def test_nobody_has_it_by_then(desk):
    desk.service.answer = StaleDecision("no program controls psu by now")
    popup = desk.asks()
    desk.shows(power("psu", by=None))
    press(popup, STOP)
    desk.until(lambda: "psu is free by now" in popup.text())
    assert "Nothing was stopped" in popup.text() and offered(popup) == [CLOSE]


def test_the_service_has_gone(desk):
    desk.service.answer = DsoError("the MetriDeck service is not running")
    popup = desk.asks()
    press(popup, STOP)
    desk.until(lambda: "The MetriDeck service is not running" in popup.text())
    assert offered(popup) == [CANCEL]


def test_a_service_older_than_this_window(desk):
    now = status(power("psu"))
    del now["stopped"]
    desk.busy.set_status(now, ME)
    popup = desk.asks()
    assert "older than this window" in popup.text() and offered(popup) == [CANCEL]


# ---- stopped programs --------------------------------------------------------------------------------------------
def test_a_stopped_script_is_named_until_it_is_allowed_again(desk, qtbot):
    bar = StoppedBar(desk.busy)
    qtbot.addWidget(bar)
    assert not seen(bar, QLabel) and bar.isHidden()
    one, two = StoppedProgram(SCRIPT_PID, SCRIPT, 1.0), StoppedProgram(OTHER_SCRIPT_PID, OTHER, 2.0)
    desk.shows(power("psu"), stopped=(one, two))
    assert not bar.isHidden() and says(bar) == "ripple_test.py is stopped | soak.py is stopped"
    press(bar, "Allow again")
    desk.until(lambda: desk.service.allowed == [SCRIPT_PID])
    assert SCRIPT in says(bar), "the service has not said so yet"
    desk.shows(power("psu"), stopped=(two,))
    assert says(bar) == "soak.py is stopped"
    desk.busy.set_status(None, ME)
    assert bar.isHidden()


def test_allowing_it_again_fails(desk):
    desk.service.answer = DsoError("no answer")
    desk.busy.allow(SCRIPT_PID)
    desk.until(lambda: bool(desk.messages))
    assert "no answer" in desk.messages[0]


def test_a_stop_that_ends_after_the_window(qtbot, service):
    window = QWidget()
    busy = Busy(window, stop=service.stop, allow=service.allow)
    busy.set_status(status(power("psu")), ME)
    busy.ask("psu", "CH1")
    service.go.clear()
    service.answer = DsoError("it could not be stopped")
    popup = busy.popup_of("psu")
    press(popup, STOP)
    qtbot.waitUntil(lambda: bool(service.on), timeout=2000)
    assert not service.on[0].daemon, "MetriDeck does not end before the script is stopped"
    busy.shutdown()
    service.go.set()
    service.on[0].join(5)
    qtbot.wait(20)
    assert not popup.isVisible(), "a popup without a window would keep MetriDeck running unseen"
    window.deleteLater()


def test_a_stop_that_ends_when_there_is_no_window_any_more(qtbot, service):
    window = QWidget()
    busy = Busy(window, stop=service.stop, allow=service.allow)
    busy.set_status(status(power("psu")), ME)
    busy.ask("psu", "CH1")
    service.go.clear()
    press(busy.popup_of("psu"), STOP)
    qtbot.waitUntil(lambda: bool(service.on), timeout=2000)
    busy.shutdown()
    window.deleteLater()
    qtbot.wait(20)
    service.go.set()
    service.on[0].join(5)
    qtbot.wait(20)                                              # its answer comes to nobody


# ---- on the page and in the window ---------------------------------------------------------------------------------
@pytest.fixture
def page(qtbot, tmp_path, bench, service):  # noqa: F811
    """The tab, with a supply and a load that `ripple_test.py` controls."""
    busy = Busy(stop=service.stop, allow=service.allow)
    page = SuppliesPage(DeskConfig(path=tmp_path / "cfg.json"), busy)
    qtbot.addWidget(page, before_close_func=lambda w: (busy.shutdown(), qtbot.waitUntil(w.shutdown, timeout=5000)))
    page.set_instruments([config(SUPPLY), config(LOAD, LOAD)])
    page.show()
    return page


def published(*instruments, stopped=()) -> dict:
    return {"protocol": 2, "instruments": {i.model: i.published() for i in instruments},
            "stopped": [{"pid": p.pid, "name": p.name, "at": p.at} for p in stopped]}


def tell(page: SuppliesPage, now: dict) -> None:
    """As the window does."""
    page.programs.set_status(now, ME)
    page.set_status(now, ME)


def test_the_card_waits(qtbot, monkeypatch, page, bench, service):  # noqa: F811
    monkeypatch.setattr(busy_popup, "FREE_FOR_S", 0.2)
    supply, load = bench
    panel, heard = Panel(qtbot, supply, page.panels[SUPPLY]), []
    page.busy.connect(lambda ident, what: heard.append((ident, what)))
    script = supply.script(SCRIPT)
    script.set_output("CH1", True)
    tell(page, published(supply, load))
    panel.click("toggle", "CH2")
    assert heard == [(SUPPLY, "CH2")]
    popup = page.programs.popup_of(SUPPLY)
    assert popup.text().startswith(f"ripple_test.py is using {SUPPLY}\n")
    press(popup, WAIT)
    card = panel.w
    assert "Waiting for ripple_test.py" in says(card)
    assert {"Stop the script", "Do not wait"} <= {b.text() for b in seen(card, QPushButton)}
    assert "Waiting" not in says(page.panels[LOAD])
    script.set_output("CH1", False)
    script.close()
    tell(page, published(supply, load))
    qtbot.waitUntil(lambda: f"{SUPPLY} is free again. Click again to change it." in says(card), timeout=3000)
    assert "Do not wait" not in {b.text() for b in seen(card, QPushButton)}
    assert not supply.on("CH2"), "the first click is not sent"
    panel.read()
    panel.click("toggle", "CH2")
    assert supply.on("CH2") and "is free again" not in says(card)


def test_the_buttons_on_the_card(qtbot, page, bench, service):  # noqa: F811
    supply, load = bench
    supply.script(SCRIPT).set_output("CH1", True)
    tell(page, published(supply, load))
    for _ in range(2):
        page.programs.ask(SUPPLY, "CH1")
        press(page.programs.popup_of(SUPPLY), WAIT)
        press(page.panels[SUPPLY], "Do not wait")
        assert "Waiting" not in says(page.panels[SUPPLY])
    page.programs.ask(SUPPLY, "CH1")
    press(page.programs.popup_of(SUPPLY), WAIT)
    press(page.panels[SUPPLY], "Stop the script")
    qtbot.waitUntil(lambda: len(service.asked) == 1, timeout=2000)
    assert service.asked[0][0] == SUPPLY and service.asked[0][2] == SCRIPT_PID


def test_a_card_that_goes_is_not_waited_for(page, bench):  # noqa: F811
    supply, load = bench
    supply.script(SCRIPT).set_output("CH1", True)
    tell(page, published(supply, load))
    page.programs.ask(SUPPLY, "CH1")
    press(page.programs.popup_of(SUPPLY), WAIT)
    page.programs.ask(SUPPLY, "CH1")
    page.set_instruments([config(LOAD, LOAD)])
    popup = page.programs.popup_of(SUPPLY)
    assert not page.programs.waiting(SUPPLY) and (popup is None or not popup.isVisible())


def test_the_page_names_a_stopped_script(page, bench):  # noqa: F811
    tell(page, published(*bench, stopped=(StoppedProgram(SCRIPT_PID, SCRIPT, 1.0),)))
    assert "ripple_test.py is stopped" in says(page)
    tell(page, published(*bench))
    assert "is stopped" not in says(page)


def test_the_name_of_a_supply_is_on_its_card(page):
    """The popup calls it by that name, and two of one model look the same otherwise."""
    assert SUPPLY in says(page.panels[SUPPLY]) and "192.168.1.50" in says(page.panels[SUPPLY])


def test_a_supply_has_no_override_in_the_status_bar(qtbot, make_window, bench):  # noqa: F811
    supply, load = bench
    win = make_window(config(SUPPLY), config(LOAD, LOAD))
    supply.script(SCRIPT).set_output("CH1", True)
    win.tabs.setCurrentWidget(win.supplies_page)
    win._on_service_status(published(supply, load))
    bar = win.desk_status
    assert "ripple_test.py" in bar.text()
    assert not bar.ask_button.isVisible() and not bar.override_button.isVisible()
    Panel(qtbot, supply, win.supplies_page.panels[SUPPLY]).click("toggle", "CH2")
    assert win.busy.popup_of(SUPPLY).isVisible() and win.busy.popup_of(SUPPLY).parent() is win


def test_a_window_that_closes_asks_and_waits_no_more(qtbot, make_window, bench):  # noqa: F811
    supply, load = bench
    win = make_window(config(SUPPLY), config(LOAD, LOAD))
    script = supply.script(SCRIPT)
    script.set_output("CH1", True)
    script.set_output("CH1", False)             # (nothing is on, so closing has no question about that)
    win._on_service_status(published(supply, load))
    win.busy.ask(SUPPLY, "CH1")
    press(win.busy.popup_of(SUPPLY), WAIT)
    win.busy.ask(SUPPLY, "CH1")
    popup = win.busy.popup_of(SUPPLY)
    assert popup.isVisible() and win.busy.waiting(SUPPLY)
    win.close()
    qtbot.waitUntil(lambda: win._close_asked, timeout=5000)
    assert not popup.isVisible() and not win.busy.waiting(SUPPLY)


def test_the_window_says_that_it_is_free_again(qtbot, monkeypatch, make_window, bench):  # noqa: F811
    monkeypatch.setattr(busy_popup, "FREE_FOR_S", 0.1)
    supply, load = bench
    win = make_window(config(SUPPLY), config(LOAD, LOAD))
    script = supply.script(SCRIPT)
    script.set_output("CH1", True)
    win._on_service_status(published(supply, load))
    win.busy.ask(SUPPLY, "CH1")
    press(win.busy.popup_of(SUPPLY), WAIT)
    script.set_output("CH1", False)
    script.close()
    win._on_service_status(published(supply, load))
    qtbot.waitUntil(lambda: any(f"{SUPPLY} is free again" in m for _at, m in win.messages), timeout=3000)
