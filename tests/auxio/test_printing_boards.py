"""Boards that print their values by themselves, often far more than anybody asks for."""
from __future__ import annotations

import pytest

from metrideck.errors import DsoError, UncertainExecution

from .rig import Rig, described

PRINTED = [{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}]
SENSORS = """\
format: 1
id: sensors
display_name: Sensors
archetype: io
connection: serial
inputs:
  t_board: { unit: degC, min: -40, max: 150 }
reads:
  - reply: "T={t_board}"
"""


def printing(hz: float, text: str | None = None, **changes) -> Rig:
    rig = Rig(text, **changes) if text else Rig(reads=PRINTED, **changes)
    rig.board.prints_every = 1 / hz
    return rig


def reading(rig: Rig):
    return next(r for r in rig.io.view().inputs if r.channel == "t_board")


KINDS = pytest.mark.parametrize("changes", [
    {"text": SENSORS}, {"text": SENSORS, "poll_s": 30}, {}, {"timeout_s": 5}, {"timeout_s": 5, "keepalive": None},
    {"timeout_s": 5, "keepalive": "any"}, {"timeout_s": 60, "poll_s": 60},
], ids=lambda c: ", ".join(k if k == "text" else f"{k} {v}" for k, v in c.items()) or "plain")


@KINDS
@pytest.mark.parametrize("hz", [0.5, 2, 10, 50])
def test_a_value_is_never_older_than_the_last_lines(hz, changes):
    """However many of them have come since somebody looked."""
    rig = printing(hz, **changes)
    s = rig.session()
    if "text" not in changes:
        rig.io.set(s, "dut_power", "on")
    rig.pass_time(60)
    rig.board.set_input("t_board", 99)
    rig.pass_time(1 / hz + 0.6)
    assert reading(rig).value == 99.0
    rig.board.set_input("t_board", 11)
    rig.clock.sleep(1 / hz)                         # (the controller has had no turn since)
    assert rig.io.read(s, "t_board").value == 11.0
    for _ in range(20):
        rig.pass_time(1)
        assert reading(rig).value == 11.0           # nor does it look old


@pytest.mark.parametrize("hz", [2, 10])
@pytest.mark.parametrize("timeout_s", [2, 5])
@pytest.mark.parametrize("keepalive", [None, "any"])
def test_that_it_hangs_is_noticed_in_time(hz, timeout_s, keepalive):
    rig = printing(hz, timeout_s=timeout_s, keepalive=keepalive)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(120)
    assert rig.io.view().controller == s
    rig.board.silent = True
    rig.pass_time(timeout_s + 0.7)
    view = rig.io.view()
    assert view.contact == "lost" and view.controller is None and reading(rig).fault == "stale"


def test_that_a_board_with_nothing_but_sensors_hangs_is_a_fault():
    rig = printing(10, SENSORS)
    rig.session()
    rig.pass_time(120)
    rig.board.silent = True
    rig.pass_time(6)
    assert reading(rig).fault == "stale"


@pytest.mark.parametrize("hz", [2, 10])
def test_an_output_that_changes_by_itself_is_noticed_in_time(hz):
    rig = printing(hz, timeout_s=5)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(60)
    rig.board.change("dut_power", "off")
    rig.pass_time(2)
    assert rig.io.view().controller is None and "dut_power" in rig.io.view().note


@pytest.mark.parametrize("timeout_s, poll_s", [(5, 1), (2, 0.4), (2, 0.1), (10, 1)])
def test_what_it_prints_is_no_sign_of_life_from_metrideck(timeout_s, poll_s):
    """The timer of its firmware counts from the last line it has heard."""
    rig = printing(5, timeout_s=timeout_s, poll_s=poll_s, keepalive="any")
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(60)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s


@pytest.mark.parametrize("after", [0.0, 0.3, 0.6, 0.9, 1.2, 1.5])
def test_its_timer_does_not_run_out_while_its_next_line_is_awaited(after):
    """After a short break. It prints seldom, and until its next line nobody knows whether everything is as it was."""
    rig = printing(1 / 1.7, timeout_s=2)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(10 + after)
    rig.board.unplug(0.1)
    rig.pass_time(10)
    assert [value for _at, name, value in rig.board.history if name == "dut_power"] == ["on"]
    assert rig.io.view().controller == s


def test_one_that_can_be_heard_is_not_asked_all_the_time():
    rig = printing(5, timeout_s=5, keepalive=None)
    rig.session()
    rig.pass_time(5)
    asked = len(rig.board.received)
    rig.pass_time(60)
    assert len(rig.board.received) - asked <= 1


def test_the_thread_does_not_run_wild_while_a_line_is_awaited():
    """One reading may be wrong, so the next one decides; it comes when it comes."""
    rig = printing(1, timeout_s=5)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(10.3)
    rig.board.change("dut_power", "off")
    turns, due = [], rig.io.run_due
    rig.io.run_due = lambda: turns.append(due()) or turns[-1]
    rig.pass_time(3)
    assert rig.io.view().controller is None and sum(wait < 0.005 for wait in turns) < 10


@pytest.mark.parametrize("hz", [1, 10])
@pytest.mark.parametrize("outputs_say", ["printed", "nothing"])
@pytest.mark.parametrize("poll_s", [1, 60])
def test_a_board_that_is_never_asked_for_a_value(poll_s, outputs_say, hz):
    """Nothing but lines it prints, and commands without an answer. Its timer waits for a message all the same."""
    described_outputs = described()["outputs"]
    for out in described_outputs.values():
        del out["reply"]
        if outputs_say == "nothing":
            out["readback"] = "none"
    reads = PRINTED if outputs_say == "printed" else [{"reply": "T={t_board} LID={lid}"}]
    rig = Rig(reads=reads, outputs=described_outputs, keepalive="any", poll_s=poll_s, actions=None)
    rig.board.prints_every = 1 / hz
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(150)
    assert [value for _at, name, value in rig.board.history if name == "dut_power"] == ["on"]
    assert rig.io.view().controller == s


@pytest.mark.parametrize("asks", [False, True])
@pytest.mark.parametrize("poll_s", [1, 60])
def test_an_output_that_is_no_longer_printed(poll_s, asks):
    """The board goes on, and answers its sign of life. After `stale_s` that counts as `cannot be read any more`, however
    seldom everything is looked at, and whatever a program reads meanwhile."""
    rig = Rig(reads=[{"reply": "K1={dut_power} FAN={fan}"}, {"reply": "T={t_board} LID={lid}"}], poll_s=poll_s, stale_s=4)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    rig.board.prints, begun = rig.board.prints[1:], rig.clock.now
    while rig.clock.now < begun + 5.5:
        rig.pass_time(0.3)
        if asks:
            rig.io.read(rig.session("other"), "t_board")
    assert rig.board.outputs["dut_power"] == "off", rig.io.view().note
    assert "dut_power cannot be read any more" in rig.io.view().note


def test_a_board_that_has_stopped_printing_is_not_waited_for_again_and_again():
    """Somebody switches one output off, and nothing says whether it is. The others are looked after in time all the same."""
    rig = Rig(reads=PRINTED, stale_s=5)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.pass_time(3)
    rig.board.prints, begun = [], rig.clock.now
    rig.pass_time(1)
    with pytest.raises(DsoError, match="fan"):
        rig.io.set(s, "fan", 100)
    assert rig.clock.now - begun < 5.3
    rig.pass_time(1)
    assert rig.board.outputs["dut_power"] == "off", rig.io.view().note


def test_an_old_line_does_not_confirm_a_new_command():
    """It was on, and is told so once more. Whether it still is then, nothing has said since."""
    rig = Rig(reads=PRINTED, stale_s=5)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    rig.board.prints = []
    with pytest.raises(UncertainExecution, match="printed nothing about dut_power"):
        rig.io.set(s, "dut_power", "on")
