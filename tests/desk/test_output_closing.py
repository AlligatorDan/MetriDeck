"""The window does not close over a live output without asking, and the questions it asks are about what is true, and
about the program that is shown."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QMessageBox  # noqa: E402
from shiboken6 import isValid  # noqa: E402

from metrideck.config import DeskConfig  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.instruments import registry  # noqa: E402

from outputs.rig import OFF1, ON1, STATE  # noqa: E402
from .output_rig import SCRIPT_PID, SUPPLY, Panel  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_window import StubWorker  # noqa: E402

YES, NO, CANCEL = (getattr(QMessageBox.StandardButton, name) for name in ("Yes", "No", "Cancel"))


class Desk:
    """The desktop's window (`w`), and what its questions are answered with (`answers`: one after another, the last one
    from then on). `while_asked`: what happens while the next question is open."""

    def __init__(self, qtbot, tmp_path, monkeypatch) -> None:
        self.qtbot, self.asked, self.warned, self.answers = qtbot, [], [], [CANCEL]
        self.w = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker(),
                            make_fluke_worker=StubFlukeWorker)
        qtbot.addWidget(self.w, before_close_func=lambda _w: self.teardown())
        self.w.show()
        monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: self._ask(a[2])))
        monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a: self.warned.append(a[2])))
        self.while_asked = lambda: None

    def teardown(self) -> None:
        self.while_asked = lambda: None
        if self.open:
            self.closes(NO)
        if isValid(self.w):
            self.qtbot.waitUntil(lambda: self.w.io_page.shutdown() and self.w.supplies_page.shutdown(), timeout=20000)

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
        self.until(lambda: not self.open and not (isValid(self.w) and self.w._close_timer.isActive()))

    def said(self, text: str) -> bool:
        return any(text in m for _t, m in self.w.messages)


class Window(Desk):
    """... with the supply's panel (`p`)."""

    def __init__(self, qtbot, spd, tmp_path, monkeypatch) -> None:
        self.spd = spd
        registry.add_instrument(SUPPLY, address="tcp://192.168.1.50:5025")
        super().__init__(qtbot, tmp_path, monkeypatch)
        self.p = Panel(qtbot, spd, self.w.supplies_page.panels[SUPPLY])

    def teardown(self) -> None:
        self.spd.let_go()
        super().teardown()

    def show_supply(self, spd, *, published: bool = False) -> None:
        self.w.show_instrument(SUPPLY)
        if published:
            self.w._on_service_status({"instruments": {SUPPLY: spd.published()}})


@pytest.fixture
def window(qtbot, spd, tmp_path, monkeypatch):
    win = Window(qtbot, spd, tmp_path, monkeypatch)
    yield win
    win.teardown()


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
    assert f"CH2 is ON (python, PID {SCRIPT_PID})" in window.asked[0]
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


def test_after_no_it_asks_again_if_something_else_has_come_on(spd, window):
    def left_on(ch: str) -> None:
        with spd.script() as script:
            script.apply_output(ch, volts=3.0, on=True)
    left_on("CH1")
    window.p.read()
    window.while_asked = lambda: left_on("CH2")
    window.close(NO, NO)
    window.until(lambda: not window.open)
    assert len(window.asked) == 2 and "CH2" not in window.asked[0] and "CH2 is ON" in window.asked[1]
    assert spd.on("CH1") and spd.on("CH2")


# ---- taking it out of the instrument list ------------------------------------------------------------------------
@pytest.mark.parametrize("answer, removed, on", [(YES, True, False), (NO, True, True), (CANCEL, False, True)])
def test_a_supply_that_is_on_is_asked_about_before_it_is_removed(qtbot, spd, window, answer, removed, on):
    window.p.turn_on()
    window.answers, gone = [answer], []
    window.w.before_removal(SUPPLY, lambda: gone.append(spd.on()))
    window.until(lambda: len(window.asked) == 1)
    assert "CH1 is ON" in window.asked[0]
    if removed:
        window.until(lambda: bool(gone))
        assert gone == [on]
    else:
        qtbot.wait(200)
        assert not gone
    assert spd.on() is on


def test_a_supply_that_cannot_be_switched_off_is_not_removed(spd, window):
    window.p.turn_on()
    spd.fail(OFF1)
    window.answers, gone = [YES], []
    window.w.before_removal(SUPPLY, lambda: gone.append(1))
    window.until(lambda: bool(window.warned))
    assert not gone and "was not removed" in window.warned[0]


def test_the_remove_button_asks_the_window(spd, window, monkeypatch):
    asked = []
    monkeypatch.setattr(window.w, "before_removal", lambda ident, _go_on: asked.append(ident))
    window.w.instruments_page.open_add_dialog()
    dialog = window.w.instruments_page.add_dialog
    monkeypatch.setattr(dialog, "_current_configured", lambda: SUPPLY)
    dialog._on_remove()
    dialog.close()
    assert asked == [SUPPLY]


def test_what_is_off_is_removed_without_a_question(spd, window):
    gone = []
    window.w.before_removal(SUPPLY, lambda: gone.append(1))
    window.until(lambda: bool(gone))
    assert not window.asked
