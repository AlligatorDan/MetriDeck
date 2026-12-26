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


@pytest.mark.parametrize("breaks_after", [0.5, 2.0, 4.0, 4.8])
@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_asking_who_it_is_does_not_keep_an_output_on_that_nobody_has_been_sure_of(board, breaks_after):
    """The output cannot be read any more; then the connection breaks, and on the new one another board seems to answer. Each
    question starts its timer anew."""
    rig = make(board, timeout_s=5)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.3)
    begun, a_round = rig.clock.now, rig.io._a_round_s
    rig.board.before = lambda _n, line: rig.board.refuses.update({} if line in WHO | ON | OFF else {line: "1"})
    rig.pass_time(breaks_after)
    rig.board.unplug(0)
    rig.board.before = lambda _n, line: rig.board.refuses.update({line: "1"})
    rig.pass_time(20)
    assert a_round < 3.5 and rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 5 + a_round + 5 + 0.6


@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_a_new_service_finds_a_board_that_was_out_of_reach_for_a_while(board):
    """It knows that an output was left on, and has never been sure of it. That is no reason not to wait for an answer."""
    rig = make(board, timeout_s=5)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.silent = True
    rig = rig.restart_of_the_service()
    rig.pass_time(25)
    assert rig.io.view().contact == "lost" and rig.io.away()
    rig.board.silent = False
    rig.pass_time(5)
    assert not rig.io.away() and rig.board.received[-1] not in WHO      # (and then it is left in peace)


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
        rig.pass_time(1.0)
        rig.board.before = None
        rig.pass_time(1.4)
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


def test_it_is_tried_again_soon_once_somebody_wants_something_to_be_off():
    """Nothing was on, so it is tried only every 30 s. Then a program wants to switch something off. That fails, but it is not
    forgotten."""
    rig = make("text")
    s = rig.session()
    rig.board.unplug(1000)
    rig.pass_time(25)
    with pytest.raises(DsoError):
        rig.io.set(s, "dut_power", "off")
    rig.pass_time(1)
    rig.board.plug_in()
    rig.board.change("dut_power", "on")                         # (somebody was there)
    rig.pass_time(2.5)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().output("dut_power").state == "safe"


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


# ---- it is connected again, but that is no contact yet --------------------------------------------------------------
@pytest.mark.parametrize("prints", [False, True])
def test_no_sign_of_life_either_if_the_board_also_prints(prints):
    """That it prints its sensors says nothing about its outputs."""
    asked = [{"send": "OUT?", "reply": "K1={dut_power} FAN={fan}"}, {"reply": "T={t_board} LID={lid}"}]
    rig = make("text", reads=asked)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.0)
    if not prints:
        rig.board.prints = []
    breaks_at(rig, lambda line: line in {"OUT?", "K1 0"})
    begun, before = rig.clock.now, len(rig.board.received)
    rig.pass_time(5.0)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 2.6      # (it ends its own time)
    assert rig.board.received[before:].count("ALIVE 2000") <= 1


@pytest.mark.parametrize("stale_s", [3, 10])
def test_the_next_line_of_a_board_is_not_awaited_for_ever(stale_s):
    """It prints how it is, and has stopped. `stale_s` says how long the next line may take; then everything is made safe
    from here, and if that fails, its timer is left to run out."""
    rig = make("text", reads=[{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}], stale_s=stale_s)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.3)
    rig.board.prints = []
    breaks_at(rig, lambda line: line == "K1 0")
    begun = rig.clock.now
    rig.board.unplug(0.1)
    rig.pass_time(stale_s + 4)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < stale_s + 2.2


@pytest.mark.parametrize("boot", [0, 700])
@pytest.mark.parametrize("at", [0.3, 1.0, 1.6, 1.8])
@pytest.mark.parametrize("board", BOARDS)
def test_a_new_connection_does_not_start_the_time_anew(board, at, boot):
    """Shortly before `timeout_s` has passed it is connected again, says who it is, and can then not be heard any more. For
    `timeout_s` it may be asked again, and `timeout_s` after the last question its timer has run out."""
    rig = make(board, boot_delay_ms=boot)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.0)
    begun, broken = rig.io._contact.last_good, []

    def before(n: int, line: str) -> None:
        if line in WHO:
            return
        if rig.clock.now - begun > at and not broken:
            broken.append(True)
            for stream in rig.board._streams:
                stream.broken = True
            raise ExchangeFailed("the connection is gone", kind="lost")
        rig.board.faults[n] = "lost_reply"
    rig.board.before = before
    rig.pass_time(6.0)
    since = rig.io.view().lost_since
    assert broken and rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 5.9
    assert since == pytest.approx(rig.io._contact.time_of_day(begun), abs=0.3)      # (not since it could say that)


@pytest.mark.parametrize("boot", [500, 1500, 5000])
@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_the_pause_after_connecting_counts_too(board, boot):
    """Then it is asked who it is, and that would start its timer again. Later there is time for the longest pause."""
    rig = make(board, boot_delay_ms=boot)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.0)
    begun = rig.io._contact.last_good
    breaks_at(rig, lambda line: True)
    rig.pass_time(4.3)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 4.1
    rig.board.before = None
    rig.pass_time(boot / 1000 + 12)
    assert rig.io.view().contact == "open" and {o.state for o in rig.io.view().outputs} == {"safe"}


@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_a_long_pause_after_connecting_and_a_restart_of_the_service(board):
    """It is not known when the earlier service has sent something last."""
    rig = make(board, boot_delay_ms=5000)
    rig.io.set(rig.session(), "dut_power", "on")
    rig = rig.restart_of_the_service()
    rig.pass_time(8)
    assert rig.io.view().contact == "open" and {o.state for o in rig.io.view().outputs} == {"safe"}


@pytest.mark.parametrize("board", BOARDS)
def test_a_board_with_nothing_on_is_not_left_alone(board):
    """There is nothing its timer would have to switch off, so a Safe State does not wait for it."""
    rig = make(board, timeout_s=5)
    rig.io.refresh(rig.session())
    rig.io.safe_state("somebody")
    rig.board.mute = True
    rig.pass_time(5.6)
    assert rig.io.view().contact == "lost" and rig.io.away() is False
    rig.board.mute = False
    assert {r.outcome for r in rig.io.safe_state("somebody").results} == {"failed"}         # (there is no contact yet)
    rig.pass_time(2.1)
    assert rig.io.view().contact == "open" and {o.state for o in rig.io.view().outputs} == {"safe"}


# ---- an output that cannot report itself -----------------------------------------------------------------------------
@pytest.mark.parametrize("board", BOARDS)
def test_without_contact_nobody_knows_what_it_does(board):
    rig = blind(board)
    s = rig.session()
    rig.io.set(s, "dut_power", "off")
    rig.io.set(s, "dut_power", "on")
    assert rig.io.view().output("dut_power").state == "sent"
    rig.board.unplug(100)
    rig.pass_time(3)
    assert rig.io.view().output("dut_power").state == "unknown"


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


@pytest.mark.parametrize("connection", ["modbus-rtu", "modbus-tcp"])
def test_the_shortest_time_between_two_messages_counts_too(connection):
    """It is connected again in time, but may only be asked later: then that would start its timer anew."""
    rig = Rig(MODULE, connection=connection, timeout_s=5, min_poll_ms=1150)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(3)
    asked: list[tuple[float, bool]] = []

    def before(_n: int, line: str) -> None:
        asked.append((rig.clock.now, line == "01 03 00 04 00 01"))              # (dut_power says how it is, fan never)
        if asked[-1][1]:
            for stream in rig.board._streams:
                stream.broken = True
            raise ExchangeFailed("the connection is gone", kind="lost")
    rig.board.before = before
    rig.pass_time(20)
    first = [breaks for _at, breaks in asked].index(True)
    good = asked[first - 1][0]
    assert not [round(at - good, 2) for at, _breaks in asked if 5.1 <= at - good < 9]
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - good < 9


# ---- one command that it cannot take -------------------------------------------------------------------------------
@pytest.mark.parametrize("board", ["text", "rtu", "tcp"])
def test_a_safe_value_that_breaks_the_connection_does_not_hold_up_the_others(board):
    """As when a relay that switches off resets the USB of the board."""
    rig = make(board, keepalive=None, timer=False)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    breaks_at(rig, lambda line: line in OFF)
    results = {r.channel: r.outcome for r in rig.io.safe_state("somebody").results}
    assert results["dut_power"] == "failed"
    rig.pass_time(1.0)
    assert (rig.board.outputs["dut_power"], rig.board.outputs["fan"]) == ("on", 100)
    rig.board.before = None
    rig.pass_time(3.0)
    assert {o.state for o in rig.io.view().outputs} == {"safe"}


def test_nor_does_the_command_that_makes_all_safe():
    rig = make("text", keepalive=None, timer=False, safe={"send": "SAFE", "reply": "OK"})
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    breaks_at(rig, lambda line: line == "SAFE")
    rig.io.safe_state("somebody")
    rig.pass_time(1.0)
    assert (rig.board.outputs["dut_power"], rig.board.outputs["fan"]) == ("off", 100)


@pytest.mark.parametrize("board", ["text", "rtu", "tcp"])
def test_what_is_to_be_safe_is_not_read_first(board):
    """After an interruption that came in the middle of a Safe State."""
    rig = make(board)
    rig.io.set(rig.session(), "dut_power", "on")
    breaks_at(rig, lambda line: line in OFF)
    rig.io.safe_state("somebody")
    rig.board.before = None
    begun = len(rig.board.received)
    rig.pass_time(1.0)
    lines = [line for line in rig.board.received[begun:] if line not in WHO]
    assert rig.board.outputs["dut_power"] == "off"
    assert not any(re.match(r"STATUS|01 0[1-4] ", line) for line in lines[:2]), lines[:4]


@pytest.mark.parametrize("boot", [0, 1500])
@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_no_longer_than_that_is_it_asked_who_it_is(board, boot):
    """It hears each of these questions, and answers none."""
    rig = make(board, boot_delay_ms=boot)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.0)
    begun = rig.io._contact.last_good
    rig.board.unplug(0.05)
    rig.board.mute = True
    rig.pass_time(6)
    assert rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 4.3


@pytest.mark.parametrize("board", ["text, any", "rtu", "tcp"])
def test_it_says_who_it_is_too_late(board):
    """That answer comes when the time is over. So the next thing it hears is nothing, for long enough."""
    rig = make(board)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.0)
    begun, slow = rig.io._contact.last_good, []
    rig.board.unplug(0.05)

    def before(n: int, line: str) -> None:
        if line not in WHO or slow:
            rig.board.faults[n] = "lost_reply"
        elif rig.clock.now - begun > 1.6:
            slow.append(rig.clock.now)
            rig.board.delay = 0.45
        else:
            rig.board.faults[n] = "lost_reply"
    rig.board.before = before
    rig.pass_time(7)
    assert slow and rig.board.outputs["dut_power"] == "off" and went_off(rig) - begun < 4.3


@pytest.mark.parametrize("keepalive", [None, "any"])
def test_a_slow_module_has_the_time_it_needs_after_a_short_break(keepalive):
    """To read every output again takes longer than `timeout_s`. Each of them that says how it is counts."""
    relays = {f"r{n}": {"coil": 3 * n, "safe": "off"} for n in range(6)}
    rig = Rig(MODULE, outputs=relays, inputs=None, actions=None, keepalive=keepalive, timer=False, min_poll_ms=500)
    s = rig.session()
    for name in relays:
        rig.io.set(s, name, "on")
    rig.pass_time(3)
    rig.board.unplug(0.1)
    rig.pass_time(8)
    assert rig.io.view().controller == s and set(rig.board.outputs.values()) == {"on"}, rig.io.view().note


@pytest.mark.parametrize("why", ["a Safe State was cut short", "one of them cannot say what it is"])
def test_a_slow_module_has_the_time_it_needs_to_be_made_safe(why):
    """That takes longer than `timeout_s`, too, and each command that it confirms counts."""
    relays = {f"r{n}": {"coil": 3 * n, "safe": "off"} for n in range(7)}
    if why.startswith("one"):
        relays["r6"]["readback"] = "none"
    rig = Rig(MODULE, outputs=relays, inputs=None, actions=None, min_poll_ms=500)
    s = rig.session()
    for name in relays:
        rig.io.set(s, name, "on")
        rig.io.run_due()
    if why.startswith("a"):
        breaks_at(rig, lambda line: line.startswith("01 05"))
        rig.io.safe_state("somebody")
        rig.board.before = None
    else:
        rig.board.unplug(0.1)
    begun, lost = rig.clock.now, []
    while rig.clock.now - begun < 12:
        rig.pass_time(0.1)
        lost.append(rig.io.view().contact == "lost")
    assert not any(lost) and {o.state for o in rig.io.view().outputs} <= {"safe", "sent"}


@pytest.mark.parametrize("board", BOARDS)
def test_since_when_there_was_no_contact(board):
    """Since the last answer of the connection before, not since it could say who it is once more."""
    rig = make(board, timeout_s=5)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.pass_time(1.0)
    last = rig.io._contact.last_good
    breaks_at(rig, lambda line: line not in WHO)
    rig.pass_time(7)
    view = rig.io.view()
    assert view.contact == "lost" and view.lost_since == pytest.approx(rig.io._contact.time_of_day(last), abs=0.3)
