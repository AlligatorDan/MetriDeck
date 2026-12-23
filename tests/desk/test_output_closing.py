"""The window does not close over a live output without asking, and the questions it asks are about what is true, and
about the program that is shown."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QMessageBox  # noqa: E402
from shiboken6 import isValid  # noqa: E402

from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.instruments import registry  # noqa: E402

from outputs.rig import OFF1, ON1, STATE  # noqa: E402
from .output_rig import SUPPLY, Panel  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_window import StubWorker  # noqa: E402

YES, NO, CANCEL = (getattr(QMessageBox.StandardButton, name) for name in ("Yes", "No", "Cancel"))


class Window:
    """The desktop's window (`w`) with the supply's panel (`p`), and what its questions are answered with (`answers`:
    one after another, the last one from then on). `while_asked`: what happens while the next question is open."""

    def __init__(self, qtbot, spd, tmp_path, monkeypatch) -> None:
        registry.add_instrument(SUPPLY, address="tcp://192.168.1.50:5025")
        self.qtbot, self.asked, self.warned, self.answers = qtbot, [], [], [CANCEL]
        self.w = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker(),
                            make_fluke_worker=StubFlukeWorker)
        qtbot.addWidget(self.w)
        self.w.show()
        monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: self._ask(a[2])))
        monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a: self.warned.append(a[2])))
        self.p = Panel(qtbot, spd, self.w.meters_page.panels[SUPPLY])
        self.while_asked = lambda: None

    def _ask(self, question: str):
        self.asked.append(question)
        happens, self.while_asked = self.while_asked, lambda: None      # once: closing at the end may ask as well
        happens()
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    @property
    def open(self) -> bool:
        return isValid(self.w) and self.w.isVisible()

    def until(self, done) -> None:
        self.qtbot.waitUntil(done, timeout=5000)

    def close(self, *answers) -> None:
        """Until it has closed, or asked once more."""
        self.answers, asked = list(answers or self.answers), len(self.asked)
        self.w.close()
        self.until(lambda: not self.open or len(self.asked) > asked)

    def closes(self, *answers) -> None:
        self.close(*answers)
        self.until(lambda: not self.open)

    def show_supply(self, spd, *, published: bool = False) -> None:
        self.w.tabs.setCurrentWidget(self.w.meters_page)
        self.w.meters_page.select(SUPPLY)
        if published:
            self.w._on_service_status({"instruments": {SUPPLY: spd.published()}})

    def override(self) -> None:
        self.w._on_override()
        self.p.settle()

    def said(self, text: str) -> bool:
        return any(text in m for _t, m in self.w.messages)


@pytest.fixture
def window(qtbot, spd, tmp_path, monkeypatch):
    win = Window(qtbot, spd, tmp_path, monkeypatch)
    yield win
    spd.let_go()
    if win.open:
        win.answers = [NO]
        win.w.close()
        win.until(lambda: not win.open)


# ---- the answers -----------------------------------------------------------------------------------------
def test_cancel_keeps_the_window_open_and_the_output_on(spd, window):
    window.p.turn_on()
    assert window.w.close() is False, "it looks before it asks"
    window.until(lambda: len(window.asked) == 1)
    assert window.open and spd.on() and "CH1 is ON" in window.asked[0]
    window.p.switch(True, "CH2")                        # changes go on again after Cancel
    assert spd.on("CH2")


def test_yes_switches_off_and_closes_once_that_is_confirmed(spd, window):
    window.p.turn_on()
    window.answers = [YES]
    window.w.close()
    assert window.open, "not before the supply has confirmed it"
    window.until(lambda: not window.open)
    assert not spd.on() and len(window.asked) == 1


def test_no_closes_and_leaves_the_output_on(spd, window):
    window.p.turn_on()
    window.closes(NO)
    assert spd.on()


def test_the_window_stays_open_and_says_so_when_switching_off_fails(spd, window):
    window.p.turn_on()
    spd.fail(OFF1)
    window.close(YES)
    window.until(lambda: bool(window.warned))
    assert window.open and "CH1 may be ON" in window.warned[0]


def test_an_output_that_cannot_confirm_its_off_is_for_the_person_to_check(spd, window):
    window.p.turn_on("CH3")
    window.closes(YES)
    assert not spd.on("CH3") and len(window.asked) == 2
    assert "CH3" in window.asked[1] and "cannot confirm" in window.asked[1]
    assert spd.output("CH3").responsible is None, "the person's word is recorded"


def test_and_the_window_stays_open_if_they_do_not(qtbot, spd, window):
    window.p.turn_on("CH3")
    window.close(YES, CANCEL)
    window.until(lambda: len(window.asked) == 2)
    qtbot.wait(200)
    assert window.open and "CH3 OFF sent, not confirmed" in window.p.left_on
    window.close()
    assert len(window.asked) == 3 and "CH3 OFF sent, not confirmed" in window.asked[2]


# ---- what it asks about ----------------------------------------------------------------------------------
def test_nothing_is_asked_when_the_outputs_are_off(window):
    window.p.read()
    window.closes()
    assert window.asked == []


def test_it_does_not_ask_about_an_on_that_was_never_sent(spd, window):
    window.p.read()
    w = window.p.w
    decided = w._decided()
    w._enqueue("change", lambda drv: drv.apply_output("CH1", volts=99.0, on=True, **w._as_decided(drv, decided)),
               lambda _r, _e: None)
    window.p.settle()
    assert ON1 not in spd.sent
    window.closes()
    assert window.asked == []


@pytest.mark.parametrize("ch,said", [("CH1", "CH1 is ON"), ("CH3", "CH3 may be ON")])
def test_it_asks_when_the_link_is_lost_right_after_on_was_sent(spd, window, ch, said):
    window.p.read()
    spd.sim.fail(f"OUTPut {ch},ON", when="after", exc=TimeoutError("no answer"))
    window.p.switch(True, ch)
    window.close()
    assert len(window.asked) == 1 and said in window.asked[0], "CH1 is looked at again; CH3 cannot be"


def test_it_asks_after_a_safe_state_that_failed(spd, window):
    window.p.turn_on()
    spd.fail(OFF1)
    window.p.click("safe_state")
    window.close()
    assert "CH1 is ON" in window.asked[0]


def test_it_asks_after_an_off_that_did_nothing(spd, window):
    window.p.turn_on()
    spd.sim.ignore(OFF1, count=10)
    window.p.switch(False)
    window.close()
    assert len(window.asked) == 1 and "CH1" in window.asked[0]


def test_it_asks_about_what_another_program_left_on_and_says_which(spd, window):
    spd.script().set_output("CH2", True)
    window.p.read()
    window.close()
    assert "CH2 is ON (python, PID 4120)" in window.asked[0]
    window.closes(NO)
    assert spd.on("CH2"), "No leaves it to that program"


# ---- ... and when ----------------------------------------------------------------------------------------
def test_closing_refuses_new_changes_until_it_is_cancelled(spd, window):
    window.p.read()
    look = spd.hold(STATE)                              # the look before the question
    window.w.close()
    assert look.inside.wait(5)
    window.p.w.request_psu_output("CH1", True)
    look.go.set()
    window.p.settle()
    assert not spd.on(), "nothing new is switched on while the window closes"


def test_an_on_still_on_its_way_is_waited_for_before_the_question(qtbot, spd, window):
    """The question is asked about what is true once the running change has ended, not before."""
    window.p.read()
    on = spd.hold(ON1)
    window.p.w.request_psu_output("CH1", True)
    assert on.inside.wait(5)
    window.w.close()
    qtbot.wait(200)
    assert window.open and window.asked == []
    on.go.set()
    window.until(lambda: bool(window.asked))
    assert "CH1 is ON" in window.asked[0]


def test_a_safe_state_still_running_is_waited_for_in_sight(qtbot, spd, window):
    window.p.turn_on()
    off = spd.hold(OFF1)
    window.p.click("safe_state", wait=False)
    assert off.inside.wait(5)
    window.answers = [YES]
    window.w.close()
    qtbot.wait(200)
    assert window.open and window.asked == [], "nothing is asked before the Safe State has ended"
    off.go.set()
    window.until(lambda: not window.open)
    assert not spd.on()
    assert window.asked and "CH1" not in window.asked[0], "only CH3, which a Safe State cannot confirm"
    assert "CH3 OFF sent, not confirmed" in window.asked[0]


# ---- the status bar's buttons ----------------------------------------------------------------------------
def test_ask_release_reaches_the_program_in_control(spd, window):
    spd.script().set_output("CH2", True)
    window.show_supply(spd, published=True)
    window.w._on_ask_release()
    window.p.settle()
    assert spd.on("CH2") and window.said("python (PID 4120) controls it")


def test_override_reaches_the_program_in_control(spd, window):
    spd.script().set_output("CH2", True)
    window.show_supply(spd, published=True)
    assert window.w.desk_status.override_button.isVisibleTo(window.w)
    window.answers = [YES]
    window.override()
    # only seen published: it looks first, and asks nothing until the person can decide on what it then shows
    assert window.asked == [] and spd.on("CH2") and window.said("look at it first")
    window.override()
    assert "python" in window.asked[0] and "4120" in window.asked[0] and not spd.on("CH2")


def _another_takes_over(spd, script) -> None:
    script.set_output("CH1", False)
    script.close()
    spd.script("other", 2222).set_output("CH1", True)


def test_the_override_question_names_the_program_the_panel_overrides(spd, window):
    """The window asks about the program the panel's label names, and Yes overrides exactly that one."""
    script = spd.script()
    script.set_output("CH1", True)
    window.show_supply(spd, published=True)
    _another_takes_over(spd, script)
    window.p.read()
    window.answers = [YES]
    window.override()
    assert window.asked and "2222" in window.asked[-1] and "4120" not in window.asked[-1], window.asked
    assert not spd.on("CH1")


def test_override_answered_after_the_controller_changed_does_nothing(spd, window):
    """The program in control changed while the question was open: Yes is about the one asked about."""
    script = spd.script()
    script.set_output("CH1", True)
    window.show_supply(spd)
    window.p.read()

    def changes() -> None:
        _another_takes_over(spd, script)
        window.p.read()
    window.while_asked, window.answers = changes, [YES]
    window.override()
    assert "4120" in window.asked[-1]
    assert spd.on("CH1"), "the program asked about is not the one in control now"
    assert window.said("changed"), window.w.messages
