"""**Check board…**: test a finished board from the window. What the check itself does is tested in `auxio/test_check.py`."""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QPushButton  # noqa: E402

from metrideck.auxio.check import CheckResult  # noqa: E402
from metrideck.auxio.types import Lock  # noqa: E402
from metrideck.desk import colours  # noqa: E402
from metrideck.desk.io_check import CheckDialog  # noqa: E402
from metrideck.desk.io_worker import Done  # noqa: E402

from auxio.rig import MODBUS, profile  # noqa: E402
from service.conftest import OTHER_PID, as_process, board_text, io, make_io  # noqa: E402,F401  (fixtures)

from .looks import buttons, closes, cut, fonts, press, says, seen  # noqa: E402,F401
from .test_io_page import connected, make_page, make_window  # noqa: E402,F401  (fixtures)
from .test_io_panel import CONFIG, answers, io_panel, make_panel, view, with_modes  # noqa: E402,F401  (fixtures)
from .test_io_worker import holds_up, sessions  # noqa: E402

PASSED = CheckResult({"dut_power": "on", "fan": 40.0}, True, [], [])
BLIND = {"outputs": {"dut_power": {"send": "K1 {value}", "reply": "OK", "values": {"off": 0, "on": 1}, "safe": "off",
                                   "readback": "none"}}, "reads": [{"send": "STATUS?", "reply": "T={t_board} LID={lid}"}]}
NOT_SEEN = CheckResult({"dut_power": "on"}, None, [], [])
FAILED = CheckResult({"dut_power": "on"}, False, [], [
    "dut_power did NOT go safe by itself: after 4 s without contact it still reads on"])


@pytest.fixture
def make_check(qtbot):
    def make(of=None) -> CheckDialog:
        dialog = CheckDialog(of or profile(), CONFIG)
        qtbot.addWidget(dialog)
        dialog.started, dialog.stopped = [], []
        dialog.start.connect(dialog.started.append)
        dialog.stop.connect(lambda: dialog.stopped.append(True))
        dialog.allow("")
        dialog.show()
        return dialog
    return make


@pytest.fixture
def check(make_check) -> CheckDialog:
    return make_check()


def button(widget, text: str) -> QPushButton:
    return next(b for b in seen(widget, QPushButton) if b.text() == text)


def tick(dialog: CheckDialog, *names: str) -> None:
    for name in names:
        dialog.ticks[name].click()


def begin(dialog: CheckDialog, *names: str) -> None:
    tick(dialog, *(names or ("dut_power",)))
    press(dialog, "Start")
    assert dialog.running


# ---- what is to be switched ------------------------------------------------------------------------------------
def test_nothing_is_ticked_and_it_says_that_it_switches(check):
    assert list(check.ticks) == ["dut_power", "fan"] and not any(t.isChecked() for t in seen(check, QCheckBox))
    assert "This switches the outputs you tick." in says(check) and "Check Bench fixture (Mega)" in says(check)
    assert "safe: off" in says(check) and "safe: 100 %" in says(check)


def test_start_needs_a_tick(check):
    assert not button(check, "Start").isEnabled()
    tick(check, "fan")
    assert button(check, "Start").isEnabled()
    tick(check, "fan")
    assert not button(check, "Start").isEnabled()


def test_of_two_values_the_one_that_is_not_safe_is_there_already(make_check):
    check = make_check(profile(**with_modes()))
    assert check.entries["dut_power"].box.currentText() == "on"
    assert check.entries["mode"].box.currentIndex() == -1 and check.entries["fan"].box.text() == ""


def test_a_value_belongs_to_a_tick(check):
    assert not check.entries["fan"].isEnabled()
    tick(check, "fan")
    assert check.entries["fan"].isEnabled() and not check.entries["dut_power"].isEnabled()


def test_what_is_ticked_is_what_is_checked(check):
    tick(check, "dut_power", "fan")
    check.entries["fan"].box.setText("40")
    press(check, "Start")
    assert check.started == [{"dut_power": "on", "fan": 40.0}]
    tick_again = check.ticks["dut_power"]
    check.show_result(PASSED)
    tick_again.click()
    press(check, "Start")
    assert check.started[1:] == [{"fan": 40.0}]


@pytest.mark.parametrize("typed", ["", "140"])
def test_a_value_that_is_not_possible_starts_nothing(check, typed):
    tick(check, "dut_power", "fan")
    check.entries["fan"].box.setText(typed)
    press(check, "Start")
    assert check.started == [] and not check.running and "fan must be 0 to 100 %" in says(check)
    check.entries["fan"].box.setText("40")
    press(check, "Start")
    assert check.running and "must be" not in says(check)


def test_it_says_beforehand_how_long_it_is_silent(make_check):
    assert "says nothing to the board for 4 s" in says(make_check())
    assert "stays on if this PC fails" in says(make_check(profile(keepalive=None)))
    assert "says nothing" not in says(make_check(profile(keepalive=None)))


def test_enter_starts_it_too(check, qtbot):
    tick(check, "fan")
    qtbot.keyClicks(check.entries["fan"].box, "40")
    qtbot.keyClick(check.entries["fan"].box, Qt.Key_Return)
    assert check.started == [{"fan": 40.0}]


def test_while_the_board_cannot_be_changed_there_is_no_check(check, qtbot):
    tick(check, "fan")
    qtbot.keyClicks(check.entries["fan"].box, "40")
    check.allow("the board is locked: enable it again first")
    qtbot.keyClick(check.entries["fan"].box, Qt.Key_Return)
    assert check.started == []
    assert not button(check, "Start").isEnabled() and "The board is locked: enable it again first." in says(check)
    check.allow("")
    assert button(check, "Start").isEnabled() and "locked" not in says(check)


def test_a_board_that_is_no_longer_connected_takes_no_result_away(check):
    begin(check)
    check.show_result(PASSED)
    check.allow("the board is not connected")
    assert "Passed: it went safe by itself." in says(check) and "The board is not connected." in says(check)
    check.allow("")
    assert "Passed: it went safe by itself." in says(check) and "not connected" not in says(check)


def test_what_happens_to_the_board_meanwhile_is_said_afterwards(check):
    begin(check)
    check.allow("the board is locked: enable it again first")
    assert "locked" not in says(check)
    check.show_error("the outputs were made safe by ripple_test.py")
    assert "made safe by ripple_test.py" in says(check) and "The board is locked" in says(check)


# ---- while it runs ---------------------------------------------------------------------------------------------
def test_each_step_is_there_as_it_happens(check):
    begin(check)
    assert buttons(check) == ["Stop"] and not any(t.isEnabled() for t in check.ticks.values())
    check.say("dut_power: set to on, reads on")
    assert "dut_power: set to on, reads on" in says(check)
    check.say("no word to the board for 4 s ...")
    assert "dut_power: set to on, reads on\nno word to the board for 4 s ..." in says(check)


def test_the_steps_of_the_last_check_go_with_the_next(check):
    begin(check)
    check.say("dut_power: set to on, reads on")
    check.show_result(PASSED)
    assert "reads on" in says(check)
    press(check, "Start")
    assert "reads on" not in says(check) and "Passed" not in says(check)


@pytest.mark.parametrize("result, word, colour", [
    (PASSED, "Passed: it went safe by itself.", "green"), (FAILED, FAILED.problems[0], "red"),
    (NOT_SEEN, "Whether it goes safe by itself was not looked at.", "amber"),
    (CheckResult({"dut_power": "on"}, True, ["dut_power"], []),
     "Passed: it went safe by itself. Look at dut_power: it cannot report itself.", "amber")])
def test_what_came_of_it(check, result, word, colour):
    begin(check)
    check.show_result(result)
    line = next(label for label in seen(check, QLabel) if label.text() == word)
    assert colours.style(colour, check.is_dark()) in line.styleSheet()
    assert word in says(check) and buttons(check) == ["Start", "Copy result", "Close"] and not check.running


def test_a_board_without_a_timer_passes_too(make_check):
    check = make_check(profile(keepalive=None))
    begin(check)
    check.show_result(NOT_SEEN)
    assert "Passed. It has no timer of its own: what is on stays on if this PC fails." in says(check)
    assert check.result_text().endswith("| read back: dut_power on; it has no timer of its own |")


def test_what_went_wrong_stands_there_and_it_can_be_tried_again(check):
    begin(check)
    check.show_error("fan: the board said: out of range")
    assert "fan: the board said: out of range" in says(check) and buttons(check) == ["Start", "Close"]
    assert button(check, "Start").isEnabled()


# ---- stopping, and closing ---------------------------------------------------------------------------------------
def test_stop_asks_for_it_once_and_the_window_stays(check):
    begin(check)
    press(check, "Stop")
    assert check.stopped == [True] and check.isVisible() and not button(check, "Stop").isEnabled()
    check.show_error("cut short")
    assert "The check was stopped." in says(check) and "cut short" not in says(check)


def test_closing_it_stops_the_check(check):
    begin(check)
    check.close()
    assert check.stopped == [True] and not check.isVisible()
    check.close()
    assert check.stopped == [True]


def test_escape_does_the_same(check):
    begin(check)
    check.reject()
    assert check.stopped == [True] and not check.isVisible()


def test_closing_it_otherwise_stops_nothing(check):
    press(check, "Close")
    assert check.stopped == [] and not check.isVisible()


# ---- the result, for the guide's table ---------------------------------------------------------------------------
def test_copy_result_gives_the_rows_of_the_guides_table(check):
    today = time.strftime("%Y-%m-%d")
    tick(check, "dut_power", "fan")
    check.entries["fan"].box.setText("40")
    press(check, "Start")
    check.show_result(PASSED)
    press(check, "Copy result")
    assert QApplication.clipboard().text() == check.result_text() == "\n".join((
        f"| Check | Bench fixture (Mega), {today} |", "| --- | --- |", "| Connected by | serial, COM7 |",
        "| `io try`, `instruments add`, `io status` | connected and read by the window |",
        "| `io check fixture dut_power=on fan=40` | read back: dut_power on, fan 40 %; went safe by itself |"))


@pytest.mark.parametrize("changes, result, says_so", [
    ({}, FAILED, f"read back: dut_power on; FAILED: {FAILED.problems[0]}"),
    ({}, NOT_SEEN, "read back: dut_power on; not looked at whether it goes safe by itself"),
    (BLIND, CheckResult({"dut_power": "on"}, None, ["dut_power"], []),
     "told: dut_power on (it cannot report itself); not looked at whether it goes safe by itself")])
def test_the_result_says_what_was_not_so(make_check, changes, result, says_so):
    check = make_check(profile(**changes))
    begin(check)
    check.show_result(result)
    assert check.result_text().splitlines()[-1] == f"| `io check fixture dut_power=on` | {says_so} |"


def test_a_name_with_a_stroke_does_not_break_the_table(make_check):
    check = make_check(profile(display_name="Fixture | left"))
    begin(check)
    check.show_result(NOT_SEEN)
    assert check.result_text().startswith("| Check | Fixture \\| left, ")


def test_everything_in_it_can_be_read(make_check, fonts):  # noqa: F811
    check = make_check(profile(**with_modes()))
    check.setFont(fonts)
    tick(check, *check.ticks)
    check.entries["fan"].box.setText("40")
    check.entries["mode"].box.setCurrentText("heat")
    press(check, "Start")
    for step in ("dut_power: set to on, reads on", "fan: set to 40 %, reads 40 %", "no word to the board for 4 s ..."):
        check.say(step)
    check.show_result(FAILED)
    QApplication.processEvents()
    assert cut(check) == []


# ---- in the panel ------------------------------------------------------------------------------------------------
def test_a_board_without_outputs_has_nothing_to_check(make_panel):  # noqa: F811
    assert "Check board…" in buttons(make_panel())
    assert "Check board…" not in buttons(make_panel(outputs=None, safe=None, keepalive=None, reads=[
        {"send": "STATUS?", "reply": "T={t_board} LID={lid}"}]))


def test_the_panel_offers_it_only_while_the_board_can_be_changed(io_panel):  # noqa: F811
    assert button(io_panel, "Check board…").isEnabled()
    io_panel.show_view(view(contact="lost"))
    assert not button(io_panel, "Check board…").isEnabled()


def opened(panel) -> CheckDialog:
    press(panel, "Check board…")
    assert panel.check_window.isVisible()
    return panel.check_window


def test_while_a_check_runs_nothing_else_is_switched(io_panel, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(io_panel.worker, "ask", lambda what, fn: asked.append(what) or 7)
    check = opened(io_panel)
    begin(check)
    assert asked == ["a check"] and io_panel.why_not() == "the board is being checked"
    assert not any(button(row, b).isEnabled() for row in io_panel.outputs.values() for b in buttons(row))
    assert button(io_panel, "All safe").isEnabled() and not button(io_panel, "Check board…").isEnabled()
    io_panel.show_done(Done(7, "a check", PASSED))
    assert io_panel.why_not() == "" and button(io_panel, "Check board…").isEnabled() and "Passed" in says(check)


def test_a_lock_is_said_in_the_open_window_too(io_panel):  # noqa: F811
    check = opened(io_panel)
    tick(check, "dut_power")
    io_panel.show_view(view(latched=True, lock=Lock("ripple_test.py", 0.0)))
    assert "The board is locked" in says(check) and not button(check, "Start").isEnabled()


def test_in_another_theme_it_is_made_anew(io_panel):  # noqa: F811
    check = opened(io_panel)
    io_panel.apply_theme(True)
    assert io_panel.check_window is check and check.isVisible(), "(it was dark already)"
    io_panel.apply_theme(False)
    assert not check.isVisible() and opened(io_panel) is not check


def test_a_check_goes_on_in_another_theme(io_panel, monkeypatch):  # noqa: F811
    monkeypatch.setattr(io_panel.worker, "ask", lambda what, fn: 7)
    check = opened(io_panel)
    begin(check)
    io_panel.apply_theme(False)
    assert check.isVisible() and check.running and io_panel.worker.asked == []


def test_another_description_closes_it(io_panel):  # noqa: F811
    check = opened(io_panel)
    io_panel.set_profile(profile(display_name="Fixture, new"))
    assert not check.isVisible() and "Check Fixture, new" in says(opened(io_panel))


# ---- with a real service, and a board that is simulated -------------------------------------------------------------
@pytest.fixture
def make_checked(make_page, make_io, connected):  # noqa: F811
    """`make_checked(**changes)`: a rig whose board has half a second until it goes safe, its page, and the check's window."""
    def make(text: str | None = None, **changes):
        rig = make_io(**{"timeout_s": 0.5, **changes}) if text is None else make_io(text, **{"timeout_s": 0.5, **changes})
        page = make_page(rig)
        return rig, page, opened(connected(page))
    return make


def test_a_board_is_checked_and_let_go(make_checked, qtbot):
    rig, page, check = make_checked()
    begin(check)
    qtbot.waitUntil(lambda: "no word to the board for 1.75 s ..." in says(check), timeout=3000)
    assert "dut_power: set to on, reads on" in says(check) and check.running
    qtbot.waitUntil(lambda: not check.running, timeout=5000)
    assert "Passed: it went safe by itself." in says(check) and "everything is at its safe value again" in says(check)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}
    qtbot.waitUntil(lambda: sessions(rig) == 1, timeout=5000)
    qtbot.waitUntil(lambda: page.panels["fixture"].why_not() == "", timeout=3000)


def test_one_whose_timer_does_not_work_fails(make_checked, qtbot):
    rig, _page, check = make_checked(timer=False)
    begin(check)
    qtbot.waitUntil(lambda: not check.running, timeout=6000)
    assert "dut_power did NOT go safe by itself" in says(check) and rig.board.outputs["dut_power"] == "off"


@pytest.mark.parametrize("how", ["close", "Stop"])
def test_stopped_in_the_silence_everything_is_safe_at_once(make_checked, qtbot, how):
    rig, _page, check = make_checked(timer=False, timeout_s=20)
    begin(check)
    qtbot.waitUntil(lambda: "no word to the board" in says(check), timeout=3000)
    began = time.monotonic()
    check.close() if how == "close" else press(check, how)
    qtbot.waitUntil(lambda: rig.board.outputs["dut_power"] == "off", timeout=3000)
    qtbot.waitUntil(lambda: not check.running, timeout=3000)
    assert time.monotonic() - began < 3
    assert how == "close" or "The check was stopped." in says(check)


def test_stopped_between_two_steps_it_goes_no_further(make_checked, qtbot):
    rig, _page, check = make_checked()
    tick(check, "dut_power", "fan")
    check.entries["fan"].box.setText("40")
    pause = holds_up(rig, "K1 1")
    press(check, "Start")
    assert pause.inside.wait(3)
    check.close()
    pause.go.set()
    qtbot.waitUntil(lambda: not check.running, timeout=5000)
    assert "FAN 40" not in rig.board.received and rig.board.outputs == {"dut_power": "off", "fan": 100.0}


def test_a_script_has_the_board(make_checked, as_process, qtbot):  # noqa: F811
    from .test_io_page import tell
    rig, page, check = make_checked()
    with as_process(OTHER_PID):
        script = rig.client("ripple_test.py")
        script.set("fan", 40)
    tell(page, rig)
    begin(check)
    qtbot.waitUntil(lambda: page.programs.popup_of("fixture") is not None, timeout=3000)
    popup = page.programs.popup_of("fixture")
    assert "ripple_test.py is using fixture" in says(popup) and "The check was not started." in says(popup)
    assert "ripple_test.py" not in says(check), "(the popup says it)"
    assert not check.running and "K1 1" not in rig.board.received and buttons(check) == ["Start", "Close"]


def test_the_window_is_closed_in_the_middle_of_a_check(make_window, connected, make_io, qtbot):  # noqa: F811
    rig = make_io(timer=False, timeout_s=20)
    win = make_window()
    win.tabs.setCurrentWidget(win.io_page)
    check = opened(connected(win.io_page))
    begin(check)
    qtbot.waitUntil(lambda: "no word to the board" in says(check), timeout=3000)
    began = time.monotonic()
    closes(qtbot, win)
    assert time.monotonic() - began < 6 and rig.board.outputs["dut_power"] == "off" and not check.isVisible()


def test_the_board_is_taken_off_the_list_in_the_middle_of_a_check(make_checked, qtbot):
    rig, page, check = make_checked(timer=False, timeout_s=20)
    begin(check)
    qtbot.waitUntil(lambda: "no word to the board" in says(check), timeout=3000)
    page.set_instruments([])
    qtbot.waitUntil(lambda: rig.board.outputs["dut_power"] == "off", timeout=3000)


def test_a_module_too(make_checked, qtbot):
    rig, _page, check = make_checked(MODBUS)
    begin(check)
    qtbot.waitUntil(lambda: not check.running, timeout=6000)
    assert "stays on if this PC fails" in says(check) and rig.board.outputs["dut_power"] == "off"
