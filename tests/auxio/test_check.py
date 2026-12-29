"""Testing a finished board: `check_board`, which `metrideck io check` and the window both use."""
from __future__ import annotations

import pytest

from metrideck.auxio.check import CheckResult, check_board
from metrideck.auxio.driver import open_io_driver
from metrideck.auxio.types import Reading
from metrideck.errors import ControlDenied, DsoError

from .rig import MODBUS, profile


@pytest.fixture
def make_board():
    made = []

    def make(text: str | None = None, **changes):
        made.append(open_io_driver(profile(**changes) if text is None else profile(text, **changes), fake=True))
        return made[-1]
    yield make
    for drv in made:
        drv.close()


def checked(drv, **wanted) -> tuple[CheckResult, list[str]]:
    said: list[str] = []
    return check_board(drv, {name: drv.profile.outputs[name].wanted(v) for name, v in wanted.items()}, said.append), said


def test_a_board_that_goes_safe_by_itself(make_board):
    drv = make_board()
    result, said = checked(drv, dut_power="on", fan=40)
    assert result == CheckResult({"dut_power": "on", "fan": 40.0}, True, [], [])
    assert said == ["dut_power: set to on, reads on", "fan: set to 40 %, reads 40 %", "no word to the board for 4 s ...",
                    "went safe by itself: dut_power, fan, within 4 s without contact (by its file: after 2 s)",
                    "everything is at its safe value again"]
    assert drv.sim.outputs == {"dut_power": "off", "fan": 100.0}


def test_one_whose_timer_does_not_work(make_board):
    drv = make_board()
    drv.sim.timer = False
    result, said = checked(drv, dut_power="on")
    assert result.goes_safe_by_itself is False
    assert result.problems == ["dut_power did NOT go safe by itself: after 4 s without contact it still reads on"]
    assert said[-1] == "everything is at its safe value again" and drv.sim.outputs["dut_power"] == "off"


def test_one_that_goes_to_another_value_than_its_file_says(make_board):
    drv = make_board()
    drv.sim.firmware_safe["fan"] = 0.0
    result, _said = checked(drv, fan=40)
    assert result.goes_safe_by_itself is False and result.problems == ["fan: the board set it to 0 %, the file says 100 %"]


def test_an_output_that_says_nothing_after_the_silence_has_not_gone_safe(make_board):
    drv = make_board()
    drv.check_timer = lambda _s: {"dut_power": Reading("dut_power", None, "", "invalid"), "fan": Reading("fan", 100.0, "%")}
    result, _said = checked(drv, dut_power="on")
    assert result.goes_safe_by_itself is False and result.problems[0].startswith("dut_power: no value after the silence")


def test_one_without_a_timer(make_board):
    result, said = checked(make_board(MODBUS), dut_power="on")
    assert result == CheckResult({"dut_power": "on"}, None, [], [])
    assert "no `keepalive` in its file: what is on stays on if this PC fails" in said


def test_nothing_that_leaves_its_safe_value(make_board):
    result, said = checked(make_board(), dut_power="off")
    assert result.goes_safe_by_itself is None and any("was not looked at" in line for line in said)


def test_an_output_that_cannot_report_itself(make_board):
    drv = make_board(outputs={"dut_power": {"send": "K1 {value}", "reply": "OK", "values": {"off": 0, "on": 1}, "safe": "off",
                                            "readback": "none"}},
                     reads=[{"send": "STATUS?", "reply": "T={t_board} LID={lid}"}])
    result, said = checked(drv, dut_power="on")
    assert result == CheckResult({"dut_power": "on"}, None, ["dut_power"], [])      # (what it was told)
    assert "dut_power: set to on, it cannot report itself: look at it" in said
    assert said[-1] == "dut_power was told its safe value and cannot report itself: look at it"


def test_a_board_that_does_not_do_it_is_made_safe_all_the_same(make_board):
    drv = make_board()
    drv.sim.stuck["fan"] = 100.0
    with pytest.raises(DsoError, match="fan"):
        checked(drv, dut_power="on", fan=40)
    assert drv.sim.outputs["dut_power"] == "off"


def test_a_board_that_somebody_else_has_by_now_is_left_alone(make_board):
    """All safe would be a Safe State of that board, and stop the other program."""
    drv, asked = make_board(), []
    set_it, drv.all_safe = drv.set, lambda: asked.append("all safe")

    def refuses_the_fan(name, value):
        if name == "fan":
            raise ControlDenied("fixture is controlled by ripple_test.py")
        return set_it(name, value)
    drv.set = refuses_the_fan
    with pytest.raises(ControlDenied):
        checked(drv, dut_power="on", fan=40)
    assert asked == []


def test_so_it_is_if_nobody_can_be_told_any_more(make_board):
    """The window has gone, for example."""
    drv = make_board()

    def say(_text: str) -> None:
        raise RuntimeError("Internal C++ object already deleted")
    with pytest.raises(RuntimeError):
        check_board(drv, {"dut_power": "on"}, say)
    assert drv.sim.outputs["dut_power"] == "off"


def test_stop_at_the_very_end_does_not_hide_what_was_found(make_board):
    class Stopped(Exception):
        pass

    def say(text):
        if "everything is at its safe value" in text:
            raise Stopped
    drv = make_board()
    drv.sim.timer = False
    assert check_board(drv, {"dut_power": "on"}, say).problems
