"""A connection that comes back only to break again is as good as none, and so is a board that hears but cannot be heard.
What is left then is the timer of its firmware: nothing may keep it going."""
from __future__ import annotations

import contextlib
import re
from collections.abc import Callable

import pytest

from metrideck.errors import ControlEnded, DsoError, ExchangeFailed

from .rig import KEEPALIVE, MODULE, TEXT, Rig, described

BOARDS = {
    "text": (TEXT, {}),
    "text, any": (TEXT, {"keepalive": "any"}),
    "rtu": (MODULE, {}),
    "tcp": (MODULE, {"connection": "modbus-tcp"}),
}
WHO, ON, OFF = {"ID?", "01 03 00 28 00 01"}, {"K1 1", "01 05 00 00 FF 00"}, {"K1 0", "01 05 00 00 00 00"}


def make(board: str, **changes) -> Rig:
    text, its_own = BOARDS[board]
    return Rig(text, **{**its_own, **changes})


def breaks_at(rig: Rig, wanted: Callable[[str], bool]) -> None:
    """From now on it takes each new connection, and breaks it at these commands."""
    def before(_n: int, line: str) -> None:
        if wanted(line):
            for stream in rig.board._streams:
                stream.broken = True
            raise ExchangeFailed("the connection is gone", kind="lost")
    rig.board.before = before


def went_off(rig: Rig) -> float:
    return next(at for at, name, value in reversed(rig.board.history) if (name, value) == ("dut_power", "off"))


# ---- it breaks again each time -------------------------------------------------------------------------------------
@pytest.mark.parametrize("timeout", [1, 2, 5])
@pytest.mark.parametrize("board", BOARDS)
def test_a_board_that_can_only_say_who_it_is(board, timeout):
    rig = make(board, timeout_s=timeout)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(1.3)
    breaks_at(rig, lambda line: line not in WHO)
    begun = rig.clock.now
    rig.pass_time(timeout / 2)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s     # (it may come back in time)
    rig.pass_time(1.6 * timeout + 0.5)
    assert rig.board.outputs["dut_power"] == "off"
    assert went_off(rig) - begun < (1.1 if board == "text" else 2.1) * timeout
    for _ in range(20):
        view = rig.io.view()
        assert view.contact == "lost" and view.controller is None and view.output("dut_power").state == "unknown"
        assert re.search("No contact since .* should have gone safe by itself at .*, not confirmed", view.note), view.note
        rig.pass_time(1.0)
    with pytest.raises(ControlEnded, match="contact"):
        rig.io.set(s, "dut_power", "on")
    rig.board.before = None
    rig.pass_time(timeout + 2.5)
    assert {o.state for o in rig.io.view().outputs} == {"safe"} and rig.io.view().contact == "open"


@pytest.mark.parametrize("board", BOARDS)
def test_a_board_that_breaks_the_connection_at_the_safe_value(board):
    """It can be read all the time. That is no reason to keep its timer going."""
    rig = make(board)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    breaks_at(rig, lambda line: line in OFF)
    rig.io.end_session(s, clean=False)
    begun = rig.clock.now
    rig.pass_time(5.0)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 4.2


def test_no_sign_of_life_before_the_board_has_said_anything_else():
    rig = make("text")
    rig.io.set(rig.session(), "dut_power", "on")
    breaks_at(rig, lambda line: line == "STATUS?")
    rig.board.unplug(0.1)
    before = len(rig.board.received)
    rig.pass_time(10)
    assert "ALIVE 2000" not in rig.board.received[before:]


@pytest.mark.parametrize("board", BOARDS)
def test_a_connection_that_breaks_now_and_then_is_nothing(board):
    rig = make(board)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    for _ in range(10):                                         # each time it has said how it is before the next break
        breaks_at(rig, lambda line: line not in WHO)
        rig.pass_time(1.2)
        rig.board.before = None
        rig.pass_time(1.2)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s


@pytest.mark.parametrize("board", BOARDS)
def test_nor_is_one_that_breaks_while_nothing_is_on(board):
    """It is tried again soon, whatever its timer does."""
    rig = make(board)
    rig.session()
    rig.pass_time(1.0)
    breaks_at(rig, lambda line: line not in WHO)
    rig.pass_time(3.2)
    assert rig.io.view().contact == "lost"
    rig.board.before = None
    rig.pass_time(2.5)
    assert rig.io.view().contact == "open"


@pytest.mark.parametrize("board", BOARDS)
def test_without_a_timer_it_is_tried_again_soon(board):
    """Then nobody but MetriDeck can switch it off."""
    rig = make(board, keepalive=None)
    rig.io.set(rig.session(), "dut_power", "on")
    breaks_at(rig, lambda line: line not in WHO)
    rig.pass_time(20)
    assert rig.board.outputs["dut_power"] == "on" and "may still be on: dut_power" in rig.io.view().note
    rig.board.before = None
    rig.pass_time(2.5)
    assert rig.board.outputs["dut_power"] == "off"


def test_a_loose_cable_is_tried_again_at_once_while_something_may_be_on():
    """It was there for a moment. The next moment may be long enough for the safe value."""
    rig = make("text", keepalive=None)
    rig.io.set(rig.session(), "dut_power", "on")
    breaks_at(rig, lambda line: line not in WHO)
    rig.pass_time(3)
    tried = len(rig.board.received)
    rig.pass_time(5)
    assert len(rig.board.received) - tried > 30


def test_a_board_that_can_be_asked_nothing_but_its_sign_of_life():
    """Nothing it has can be read. Its answer to that line says that it is there."""
    out = {"dut_power": {**described(TEXT)["outputs"]["dut_power"], "readback": "none"}}
    rig = make("text", outputs=out, inputs=None, reads=None, actions=None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(20)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s
    rig.board.unplug(0.4)
    rig.pass_time(20)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().contact == "open"


# ---- it hears, but cannot be heard ---------------------------------------------------------------------------------
def reads(rig: Rig, s: str) -> None:
    rig.io.read(s, "t_board")


def looks(rig: Rig, s: str) -> None:
    rig.io.refresh(s)


def safe(rig: Rig, s: str) -> None:
    rig.io.safe_state("somebody")


@pytest.mark.parametrize("meanwhile", [None, reads, looks, safe])
@pytest.mark.parametrize("timeout", [2, 5])
@pytest.mark.parametrize("board", BOARDS)
def test_a_board_that_cannot_be_heard(board, timeout, meanwhile):
    """Everything that is asked arrives. Whoever asks, however often: its timer has to run out."""
    rig = make(board, timeout_s=timeout)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(1.0)
    rig.board.mute, begun = True, rig.clock.now
    while rig.clock.now < begun + 2 * timeout + 0.6:
        rig.pass_time(0.3)
        if meanwhile is not None:
            with contextlib.suppress(DsoError):
                meanwhile(rig, s)
    assert rig.board.outputs["dut_power"] == "off", rig.io.view().note
    assert went_off(rig) - begun < 2 * timeout + 0.6
    rig.pass_time(0.5)
    assert "should have gone safe by itself at" in rig.io.view().note
    rig.board.mute = False
    rig.pass_time(15)
    assert {o.state for o in rig.io.view().outputs} == {"safe"}


@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_it_says_until_when_nothing_is_sent(board):
    rig = make(board, timeout_s=5)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.mute = True
    rig.pass_time(6)
    note, asked = rig.io.view().note, len(rig.board.received)
    assert re.search(r"No contact since .*Nothing is sent to it until (\S+), so that it goes safe by itself", note), note
    assert rig.io.run_due() > 1                                 # its thread sleeps meanwhile
    rig.pass_time(3)
    assert len(rig.board.received) == asked
    with pytest.raises(DsoError, match="[Nn]othing is sent to it until"):
        rig.io.read(rig.session("other"), "t_board")
    assert len(rig.board.received) == asked
    rig.pass_time(rig.io._contact.quiet_until(True) - rig.clock.now + 0.1)
    assert len(rig.board.received) > asked                      # and then at once


@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
@pytest.mark.parametrize("mute", [True, False])
def test_after_a_restart_of_the_service(board, mute):
    """What an earlier service has left on: also the first attempts must not keep its timer going for long."""
    rig = make(board)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1)
    rig.board.mute, begun = mute, rig.clock.now
    rig = rig.restart_of_the_service()
    rig.pass_time(4.6)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < (4.6 if mute else 0.5)


@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_once_its_timer_has_run_out_a_slow_start_is_waited_for(board):
    """A board that needs longer than `timeout_s` to start each time it is connected can still be reached."""
    rig = make(board)
    rig.board.restarts_on_connect = 4.0
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.unplug(0.5)
    rig.pass_time(20)
    assert {o.state for o in rig.io.view().outputs} == {"safe"} and rig.io.view().contact == "open"


# ---- an output that cannot report itself -----------------------------------------------------------------------------
def blind(board: str, **changes) -> Rig:
    data = described(BOARDS[board][0])
    data["outputs"]["dut_power"]["readback"] = "none"
    return make(board, outputs=data["outputs"], **changes)


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("board", BOARDS)
def test_an_output_that_cannot_say_whether_it_still_is_on(board, restarts):
    """The board may have restarted meanwhile, and nobody would know."""
    rig = blind(board)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.board.unplug(0.4)
    if restarts:
        rig.board.restart(0.2)
    rig.pass_time(2)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100}
    with pytest.raises(ControlEnded, match="after an interruption nobody knows whether dut_power is still on"):
        rig.io.set(s, "fan", 40)


@pytest.mark.parametrize("board", BOARDS)
def test_one_that_was_safe_does_not_matter(board):
    rig = blind(board)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.board.unplug(0.4)
    rig.pass_time(2)
    assert rig.board.outputs["fan"] == 40 and rig.io.view().controller == s


def test_the_line_of_life_comes_back_with_the_connection():
    """A board whose timer waits for a line of its own, after a short interruption."""
    rig = make("text", keepalive=KEEPALIVE)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    for _ in range(5):
        rig.board.unplug(1.2)
        rig.pass_time(3)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s
