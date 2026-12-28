"""The I/O tab while a script controls the board: every change asks, nothing is sent by itself, and what makes safe never
asks. Against a real service with a simulated board."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402

from metrideck.desk import busy_popup  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402

from service.conftest import OTHER_PID, as_process, board_text, io, make_io, wait_until  # noqa: E402,F401  (fixtures)

from .looks import press, says  # noqa: E402
from .test_io_page import connected, make_page, page, tell  # noqa: E402,F401  (fixtures)

SCRIPT, PID = "ripple_test.py", OTHER_PID


@pytest.fixture
def script(as_process, io):  # noqa: F811
    """`script(fan=40)`: it opens the board and sets that, so it is in control."""
    def make(**wanted):
        with as_process(PID):
            client = io.client(SCRIPT)
            for name, value in wanted.items():
                client.set(name, value)
        return client
    return make


def set_fan(panel, percent: str) -> None:
    panel.outputs["fan"].field.setText(percent)
    press(panel.outputs["fan"], "Set")


def move(panel) -> None:
    panel.commands["move"].fields["steps"].setText("10")
    press(panel.commands["move"], "Run")


def check(panel) -> None:
    press(panel, "Check board…")
    panel.check_window.ticks["dut_power"].setChecked(True)
    press(panel.check_window, "Start")


def popup_of(page, qtbot):  # noqa: F811
    qtbot.waitUntil(lambda: page.programs.popup_of("fixture") is not None and page.programs.popup_of("fixture").isVisible(),
                    timeout=5000)
    return page.programs.popup_of("fixture")


# ---- what asks, and what does not ----------------------------------------------------------------------------------
@pytest.mark.parametrize(("click", "said", "sent"), [
    (lambda p: press(p.outputs["dut_power"], "on"), "Your change to dut_power was not sent.", "K1 1"),
    (lambda p: press(p.outputs["dut_power"], "off"), "Your change to dut_power was not sent.", "K1 0"),
    (lambda p: set_fan(p, "55"), "Your change to fan was not sent.", "FAN 55"),
    (move, "The command move was not sent.", "MOVE 10"),
    (check, "The check was not started.", "K1 1"),
], ids=["on", "its safe value", "a number", "a command", "a check"])
def test_a_change_asks_and_is_not_sent(page, io, script, qtbot, click, said, sent):  # noqa: F811
    script(fan=40)
    tell(page, io)
    io.board.received.clear()
    click(page.panels["fixture"])
    popup = popup_of(page, qtbot)
    assert f"{SCRIPT} is using fixture" in says(popup) and said in says(popup)
    qtbot.wait(300)
    assert sent not in io.board.received and io.board.outputs == {"dut_power": "off", "fan": 40.0}
    assert says(page.panels["fixture"].outputs["dut_power"]).count("controlled by") == 0, "the popup says it, not the row, too"


def test_all_safe_never_asks_and_locks_the_board(page, io, script, qtbot):  # noqa: F811
    """Otherwise it would be a way to take the board from the script unseen."""
    client = script(fan=40, dut_power="on")
    tell(page, io)
    panel = page.panels["fixture"]
    press(panel, "All safe")
    qtbot.waitUntil(lambda: io.board.outputs == {"dut_power": "off", "fan": 100.0}, timeout=5000)
    qtbot.waitUntil(lambda: "locked by the Safe State of MetriDeck" in panel.state()[1], timeout=3000)
    assert page.programs.popup_of("fixture") is None
    with pytest.raises(DsoError, match="Safe State"):
        client.set("fan", 50)
    assert io.board.outputs["fan"] == 100.0


def test_reading_goes_on(page, io, script, qtbot):  # noqa: F811
    client, panel = script(fan=40), page.panels["fixture"]
    qtbot.waitUntil(lambda: panel.outputs["fan"].reading.text() == "40 %", timeout=3000)
    client.set("fan", 60)
    io.board.set_input("lid", "open")
    qtbot.waitUntil(lambda: (panel.outputs["fan"].reading.text(), panel.inputs["lid"].reading.text()) == ("60 %", "open"),
                    timeout=3000)
    assert page.programs.popup_of("fixture") is None


# ---- between press and release ---------------------------------------------------------------------------------------
def test_a_script_that_takes_it_between_press_and_release(page, io, script, qtbot):  # noqa: F811
    on = page.panels["fixture"].outputs["dut_power"].sides["on"]
    qtbot.mousePress(on, Qt.LeftButton)
    script(fan=40)
    tell(page, io)
    qtbot.mouseRelease(on, Qt.LeftButton)
    assert f"{SCRIPT} is using fixture" in says(popup_of(page, qtbot))
    assert "K1 1" not in io.board.received


@pytest.mark.parametrize("what", ["a value", "a number", "a command"])
def test_a_safe_state_between_press_and_release(page, io, qtbot, what):  # noqa: F811
    """The button goes grey under the finger, so the click is none: that is said where somebody looks."""
    panel = page.panels["fixture"]
    panel.outputs["fan"].field.setText("55")
    panel.commands["move"].fields["steps"].setText("10")
    row = panel.commands["move"] if what == "a command" else panel.outputs["dut_power" if what == "a value" else "fan"]
    button = row.sides["on"] if what == "a value" else row.senders[0]
    others = [r for r in (*panel.outputs.values(), *panel.commands.values()) if r is not row]
    qtbot.mousePress(button, Qt.LeftButton)
    io.client("safe").safe_state()
    qtbot.waitUntil(lambda: not button.isEnabled(), timeout=3000)
    qtbot.mouseRelease(button, Qt.LeftButton)
    assert "not sent: the board is locked: enable it again first" in says(row)
    assert not any("not sent" in says(other) for other in others), "nobody was about to click those"
    qtbot.wait(300)
    assert not {"K1 1", "FAN 55", "MOVE 10"} & set(io.board.received)


# ---- wait, or stop -------------------------------------------------------------------------------------------------
def test_wait_until_it_is_done(page, io, script, qtbot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(busy_popup, "FREE_FOR_S", 0.2)
    client, panel = script(fan=40), page.panels["fixture"]
    tell(page, io)
    press(panel.outputs["dut_power"], "on")
    press(popup_of(page, qtbot), "Wait until it is done")
    client.set("fan", 100)
    client.close()
    wait_until(lambda: io.io.view().controller is None, timeout=5)
    tell(page, io)
    qtbot.waitUntil(lambda: "fixture is free again. Click again to change it." in says(panel.note), timeout=3000)
    assert io.board.outputs["dut_power"] == "off", "the first click is not sent later by itself"
    press(panel.outputs["dut_power"], "on")
    assert not panel.note.isVisible()
    qtbot.waitUntil(lambda: io.board.outputs["dut_power"] == "on", timeout=3000)


def test_stop_it_and_allow_it_again(page, io, script, as_process, qtbot):  # noqa: F811
    client, panel = script(dut_power="on"), page.panels["fixture"]
    tell(page, io)
    set_fan(panel, "55")
    popup = popup_of(page, qtbot)
    press(popup, "Stop the script")
    qtbot.waitUntil(lambda: f"{SCRIPT} is stopped" in says(popup), timeout=10000)
    assert "fixture dut_power: is at its safe value" in says(popup) and io.board.outputs["dut_power"] == "off"
    assert "Your change to fan was not sent: click again." in says(popup) and "FAN 55" not in io.board.received
    with pytest.raises(DsoError, match="stopped from the MetriDeck window"):
        client.set("fan", 50)
    set_fan(panel, "55")
    qtbot.waitUntil(lambda: io.board.outputs["fan"] == 55.0, timeout=3000)
    set_fan(panel, "100")
    wait_until(lambda: io.io.view().controller is None, timeout=5)
    tell(page, io)
    press(page, "Allow again")
    qtbot.waitUntil(lambda: (tell(page, io), "is stopped" not in says(page))[1], timeout=5000)
    with as_process(PID):
        again = io.client(SCRIPT)
        again.set("fan", 50)
    assert io.board.outputs["fan"] == 50.0
