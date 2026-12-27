"""A line that a person types for a board: nobody knows what it does, and nothing may go unnoticed because of that."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from metrideck.auxio.contact import Contact
from metrideck.auxio.sim import FAULTS
from metrideck.auxio.typed import Typed
from metrideck.errors import (
    ControlDenied,
    DsoError,
    ExchangeFailed,
    Interrupted,
    SafeStateLatched,
    StaleDecision,
    UncertainExecution,
)

from .rig import MODBUS, Rig, Scripted, described

STATUS = "K1={dut_power} FAN={fan} T={t_board} LID={lid}"
WINDOW = {"name": "MetriDeck", "pid": 77, "window": True}


def typed(rig: Rig, session: str, text: str) -> list[str]:
    return rig.io.typed.line(session, text, decided_at=rig.clock.now)


def states(rig: Rig) -> dict[str, tuple]:
    return {o.channel: (o.state, o.value) for o in rig.io.view().outputs}


SAFE = {"dut_power": ("safe", "off"), "fan": ("safe", 100.0)}


@pytest.fixture
def window(rig) -> str:
    """The MetriDeck window, in control; everything is safe, and known to be."""
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    rig.io.run(s, "move", {"steps": 1})
    assert states(rig) == SAFE
    return s


def blind_rig() -> Rig:
    """Its relay cannot report itself."""
    outputs = described()["outputs"]
    outputs["dut_power"]["readback"] = "none"
    return Rig(outputs=outputs, reads=[{"send": "STATUS?", "reply": "FAN={fan} T={t_board} LID={lid}"}])


# ---- what it means -----------------------------------------------------------------------------------------------------
def test_a_typed_line_is_a_change_and_the_board_is_read_again():
    rig = Rig()
    s = rig.session("window")
    assert rig.io.typed.line(s, "K1 1", decided_at=rig.clock.now) == ["OK"]
    k1 = next(o for o in rig.io.view().outputs if o.channel == "dut_power")
    assert (k1.state, k1.value, k1.responsible) == ("away", "on", "window")
    assert set(rig.saved[-1][0][0]["outputs"]) >= {"dut_power"}
    rig.io.end_session(s, clean=False)                  # the window crashes
    rig.pass_time(3)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}


def test_the_answer_to_a_typed_line_is_never_taken_for_the_state():
    rig = Rig()
    s = rig.session("window")
    rig.io.all_safe(s)
    rig.board.faults["STATUS?"] = "wrong_reply"         # it answers the typed line with K1=1, although K1 is off
    before = len(rig.board.received)
    rig.io.typed.line(s, "STATUS?", decided_at=rig.clock.now)
    since = rig.board.received[before:]
    assert "ID?" in since and since.count("STATUS?") >= 3           # the typed one, and two of its own
    assert {(o.channel, o.state, o.value) for o in rig.io.view().outputs} == {
        ("dut_power", "safe", "off"), ("fan", "safe", 100.0)}


def test_a_late_answer_to_a_routine_question_is_not_taken_for_the_state_after_the_line(make_rig):
    rig = make_rig(reply_timeout_ms=100)
    s = rig.session(**WINDOW)
    rig.io.run(s, "move", {"steps": 1})
    rig.board.faults["STATUS?"], rig.board.late_by = "late_reply", 0.05
    rig.io.refresh(s)
    assert typed(rig, s, "K1 1") == ["K1=0 FAN=100 T=55 LID=0", "OK"]
    assert states(rig)["dut_power"] == ("away", "on")


def test_one_that_was_on_and_stays_on_is_as_it_was(rig, window):
    rig.io.set(window, "dut_power", "on")
    typed(rig, window, "FAN 40")
    assert states(rig) == {"dut_power": ("away", "on"), "fan": ("away", 40.0)}
    rig.pass_time(30)
    assert rig.board.outputs == {"dut_power": "on", "fan": 40.0} and rig.io.view().controller == window
    assert {o.channel: o.asked for o in rig.io.view().outputs} == {"dut_power": "on", "fan": 40.0}


def test_a_question_leaves_everything_safe_and_the_window_can_let_go(rig, window):
    before = len(rig.board.received)
    assert typed(rig, window, "VERSION?") == ["ERR what is VERSION?"]
    assert states(rig) == SAFE and not rig.io.away()
    assert rig.saved[-1][0] == []
    assert not {"K1 0", "FAN 100"} & set(rig.board.received[before:]), "it was safe, and says that it still is"
    rig.io.let_go(window)


def test_switched_off_by_hand_it_is_told_so_once_more(rig, window):
    """That it says so is not enough: the answer may be an old one. It counts once it was told so from here."""
    rig.io.set(window, "dut_power", "on")
    before = len(rig.board.received)
    typed(rig, window, "K1 0")
    assert rig.board.received[before:].count("K1 0") == 2
    assert states(rig) == SAFE and not rig.io.away()


def test_what_was_typed_on_and_off_again_is_told_so_once_more(rig, window):
    typed(rig, window, "K1 1")
    before = len(rig.board.received)
    typed(rig, window, "K1 0")
    assert rig.board.received[before:].count("K1 0") == 2 and states(rig) == SAFE


def test_what_a_program_has_set_near_the_safe_value_is_not_switched_off_by_hand(make_rig):
    """`tolerance: 1`: as far as the readings go, that is safe already."""
    rig = make_rig()
    s = rig.session(**WINDOW)
    typed(rig, s, "FAN 40")
    rig.io.set(s, "fan", 99.4)
    rig.pass_time(10)
    assert rig.board.received.count("FAN 99") == 1 and rig.board.outputs["fan"] == 99.0


def test_an_interrupted_look_is_soon_made_up_for(threaded):
    """Another program crashes just then, which comes first."""
    io, board = threaded(reply_timeout_ms=100, poll_s=60)
    s, other = io.open_session(**WINDOW), io.open_session("reader", pid=6)
    io.all_safe(s)
    board.before = lambda _n, line: line == "K1 1" and threading.Thread(
        target=io._worker.submit, args=(lambda: None,), kwargs={"urgent": True}).start()
    io.typed.line(s, "K1 1")
    until = time.perf_counter() + 5
    while io.view().output("dut_power").asked != "on":
        assert time.perf_counter() < until, io.view()
        time.sleep(0.02)
    io.end_session(other, clean=True)


def test_an_output_that_cannot_report_itself_is_unknown_until_all_safe():
    rig = blind_rig()
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    assert rig.io.view().output("dut_power").state == "sent"
    typed(rig, s, "VERSION?")
    rig.pass_time(10)
    out = rig.io.view().output("dut_power")
    assert (out.state, out.asked, out.responsible) == ("unknown", None, "MetriDeck")
    assert rig.io.what_is_away() == ["dut_power"] and rig.io.view().controller == s
    rig.io.all_safe(s)
    assert rig.io.view().output("dut_power").state == "sent" and not rig.io.away()
    typed(rig, s, "VERSION?")
    rig.io.set(s, "dut_power", "on")
    out = rig.io.view().output("dut_power")
    assert (out.state, out.asked) == ("sent", "on"), "nobody types here any more"


def test_after_an_interruption_nobody_knows_that_one_any_more():
    rig = blind_rig()
    s = rig.session(**WINDOW)
    typed(rig, s, "K1 1")
    rig.board.unplug(0.5)
    rig.pass_time(5)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().controller is None
    assert "nobody knows whether dut_power is at its safe value" in rig.io.view().note


def test_one_wrong_answer_after_the_line_is_not_taken_for_how_it_is(rig, window):
    said = []

    def lies_once(n: int, line: str) -> None:
        if line == "STATUS?" and said:
            rig.board.faults[n] = said.pop()
        elif line == "FAN 40":
            said.append("wrong_reply")
    rig.board.before = lies_once
    typed(rig, window, "FAN 40")
    assert said == [] and states(rig) == {"dut_power": ("safe", "off"), "fan": ("away", 40.0)}
    rig.pass_time(10)
    assert rig.board.outputs["fan"] == 40.0 and rig.io.view().controller == window


def the_look_is_cut_short(monkeypatch) -> None:
    def interrupted(_self) -> None:
        raise Interrupted("something more urgent came first")
    monkeypatch.setattr(Typed, "_look", interrupted)


def test_nobody_could_look_at_once(rig, window, monkeypatch):
    the_look_is_cut_short(monkeypatch)
    typed(rig, window, "VERSION?")
    out = rig.io._outs["dut_power"]
    assert not out.sure(rig.io._board.module("dut_power")), "nobody has asked the board since"
    assert rig.io.view().output("dut_power").asked is None
    before = len(rig.board.received)
    rig.pass_time(5)
    assert states(rig) == SAFE and "K1 0" not in rig.board.received[before:], "it was safe, and has never been anything else"


def test_nobody_could_look_at_once_and_it_takes_its_time(make_rig, monkeypatch):
    the_look_is_cut_short(monkeypatch)
    rig, s = a_slow_fan(make_rig, settle_ms=900, reads_as_before=0.85)
    typed(rig, s, "FAN 40")
    rig.pass_time(5)
    assert states(rig)["fan"] == ("away", 40.0) and rig.io.view().controller == s


def test_the_board_does_not_say_at_once_who_it_is(make_rig):
    rig, lost = make_rig(reply_timeout_ms=100), []
    window = rig.session(**WINDOW)

    def before(n: int, line: str) -> None:
        if line == "ID?" and lost:
            rig.board.faults[n] = lost.pop()
        elif line == "K1 1":
            lost.append("lost_reply")
    rig.board.before = before
    typed(rig, window, "K1 1")
    assert lost == [] and states(rig)["dut_power"] == ("away", "on")


def test_a_person_who_types_starts_the_count_anew(rig, window):
    """Of how often an output that does not stay safe has been told so by itself."""
    out = rig.io._outs["dut_power"]
    out.returned.extend([rig.clock.now] * 3)
    typed(rig, window, "K1 1")
    assert not out.returned


def a_slow_fan(make_rig, settle_ms: int, reads_as_before: float) -> tuple[Rig, str]:
    """Until it has settled, it reads as before."""
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"] = settle_ms
    rig = make_rig(outputs=outputs, poll_s=0.1)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    texts, until = rig.board.texts, []
    rig.board.texts = lambda: {**texts(), **({"fan": "100"} if until and rig.clock.now < until[0] else {})}
    rig.board.before = lambda _n, line: line == "FAN 40" and until.append(rig.clock.now + reads_as_before)
    return rig, s


def test_an_output_that_takes_its_time(make_rig):
    rig, s = a_slow_fan(make_rig, settle_ms=400, reads_as_before=0.85)        # (half a second for its answer)
    typed(rig, s, "FAN 40")
    assert states(rig) == {"dut_power": ("safe", "off"), "fan": ("away", 40.0)}


def test_a_line_that_makes_an_output_unreadable_starts_from_safe():
    outputs = described()["outputs"]
    outputs["fan"]["faults"] = {"broken": "BROKEN"}
    rig = Rig(outputs=outputs)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    texts = rig.board.texts
    rig.board.before = lambda _n, line: line == "BREAK" and setattr(
        rig.board, "texts", lambda: {**texts(), "fan": "BROKEN"})
    rig.io.set(s, "dut_power", "on")
    typed(rig, s, "BREAK")
    rig.pass_time(3)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().controller is None
    assert "The output fan reads fault: broken, so everything is made safe" in rig.io.view().note


def test_a_line_that_restarts_the_board(rig, window):
    """What was on has gone off: that is told to it once more, and then it is safe."""
    rig.io.set(window, "dut_power", "on")
    rig.board.before = lambda _n, line: line == "RESET" and rig.board.restart(0.3)
    assert typed(rig, window, "RESET") == []
    rig.pass_time(3)
    assert states(rig) == SAFE and not rig.io.away() and rig.io.view().contact == "open"


def test_a_board_that_does_not_come_back_is_told_nothing_more():
    rig = Rig()
    s = rig.session(**WINDOW)
    rig.io.set(s, "dut_power", "on")
    rig.board.before = lambda _n, line: line == "FAN 40" and setattr(rig.board, "mute", True)
    typed(rig, s, "FAN 40")
    rig.pass_time(6)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}, "its own timer has run out"
    assert rig.io.view().contact == "lost" and rig.io.away()


@pytest.mark.parametrize("told, left", [(True, "on"), (False, "off")])
def test_it_stays_on_after_a_proper_end_only_if_the_window_knows_of_it(rig, window, told, left):
    typed(rig, window, "K1 1")
    if told:
        rig.io.acknowledge(window, rig.io.typed.serial)
    rig.io.end_session(window, clean=True)
    rig.pass_time(5)
    assert rig.board.outputs["dut_power"] == left


def test_what_a_board_has_printed_before_is_not_how_it_is_after_the_line():
    """Its last line is still on its way when the relay goes on."""
    rig = Rig(reads=[{"reply": STATUS}])
    rig.board.prints_every = 0.4
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    rig.pass_time(2)
    for _ in range(8):                                  # (at another moment between two of its lines each time)
        rig.clock.sleep(0.05)
        typed(rig, s, "K1 1")
        assert states(rig)["dut_power"] == ("away", "on")
        typed(rig, s, "K1 0")
        assert states(rig)["dut_power"] == ("safe", "off")


@pytest.mark.parametrize("settle_ms", [0, 300, 2000])
@pytest.mark.parametrize("stale_s, every", [(1, 0.9), (1, 0.6), (0.5, 0.4)])
def test_what_is_printed_while_nobody_looks_is_not_missing(settle_ms, stale_s, every):
    """The lines that come together with the answer to the typed one are not looked at. So none is late until as long after that."""
    outputs = described()["outputs"]
    for each in outputs.values():
        each["settle_ms"] = settle_ms
    rig = Rig(reads=[{"reply": STATUS}], outputs=outputs, stale_s=stale_s, reply_timeout_ms=500 * stale_s)
    rig.board.prints_every = every
    s = rig.session(**WINDOW)
    rig.io.set(s, "dut_power", "on")
    rig.io.acknowledge(s, 1)
    for n in range(10):                                 # (at another moment between two of its lines each time)
        rig.pass_time(n * every / 10)
        typed(rig, s, "FAN 40")
        assert states(rig) == {"dut_power": ("away", "on"), "fan": ("away", 40.0)}, rig.io.view().note
        assert rig.io.view().controller == s and not rig.io.errors()


@pytest.mark.parametrize("phase", range(9))
def test_a_line_printed_before_it_has_moved_and_read_after_it_should_have(phase):
    """The first that counts says how it was, all others how it is. Until two agree, neither has been asked for by anybody."""
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"], outputs["dut_power"]["settle_ms"] = 700, 2000
    rig = Rig(reads=[{"reply": STATUS}], outputs=outputs, stale_s=1, timeout_s=2, reply_timeout_ms=20)
    rig.board.prints_every = 0.45
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    rig.pass_time(2 + 0.05 * phase)
    texts, until = rig.board.texts, []
    rig.board.texts = lambda: {**texts(), **({"fan": "100"} if until and rig.board._streams[-1].prints_at < until[0] else {})}
    rig.board.before = lambda _n, line: line == "FAN 40" and until.append(rig.clock.now + 0.67)
    typed(rig, s, "FAN 40")
    assert states(rig)["fan"] == ("away", 40.0) and rig.io.view().controller == s, rig.io.view().note
    rig.pass_time(5)
    assert states(rig)["fan"] == ("away", 40.0) and rig.io.view().controller == s, rig.io.view().note


def says_of_the_fan(rig: Rig, *values: int) -> list[int]:
    """What `STATUS?` is answered with, one after the other, once `FAN 40` has been typed. Then how it really is."""
    texts, left, begun = rig.board.texts, list(values), []
    rig.board.texts = lambda: {**texts(), **({"fan": str(left.pop(0))} if begun and left else {})}
    rig.board.before = lambda _n, line: begun.append(line) if line == "FAN 40" else begun.clear() if line == "FAN 100" else None
    return left


def test_two_values_that_are_both_not_safe_do_not_agree(rig, window):
    """(`OutputState.is_so_then` starts the count anew.)"""
    left = says_of_the_fan(rig, 40, 60)
    typed(rig, window, "FAN 40")
    rig.pass_time(3)
    assert not left and states(rig)["fan"] == ("away", 40.0) and rig.io.view().controller == window, rig.io.view().note


def test_one_that_never_says_the_same_twice_is_not_as_anybody_wants_it(rig, window):
    says_of_the_fan(rig, *[40, 50, 60] * 100)
    typed(rig, window, "FAN 40")
    rig.pass_time(3)
    assert states(rig)["fan"] == ("safe", 100.0) and rig.io.view().controller is None


def nothing_heard_after(make_rig, line: str) -> tuple[Rig, str]:
    """All that was asked at once after this line is lost."""
    rig = make_rig(timeout_s=10, reply_timeout_ms=20)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    rig.board.before = lambda n, line: line == "STATUS?" and rig.board.faults.update({n: "lost_reply"})
    typed(rig, s, line)
    assert states(rig)["fan"][0] == "unknown"
    rig.board.before = lambda n, line: None
    return rig, s


def the_next_answer_is_wrong(rig: Rig) -> None:
    left = [True]
    rig.board.before = lambda n, line: line == "STATUS?" and left and left.pop() and rig.board.faults.update({n: "wrong_reply"})


def test_if_nothing_is_heard_after_the_line_the_next_answer_alone_settles_nothing(make_rig):
    """That one is wrong, and nobody has asked for that value."""
    rig, s = nothing_heard_after(make_rig, "FAN 40")
    the_next_answer_is_wrong(rig)
    rig.pass_time(3)
    assert states(rig)["fan"] == ("away", 40.0) and rig.io.view().controller == s, rig.io.view().note


def test_interrupted_look_confirms_twice_even_with_long_poll_s(make_rig):
    """When _look() fails on a board with poll_s=60, recovery must still confirm each output twice right away."""
    rig = make_rig(timeout_s=2, reply_timeout_ms=20, poll_s=60)
    s = rig.session(**WINDOW)
    rig.io.set(s, "dut_power", "on")
    lost = [4]

    def before(n: int, line: str) -> None:
        if line == "ID?" and lost[0]:
            lost[0] -= 1
            rig.board.faults[n] = "lost_reply"
    rig.board.before = before
    typed(rig, s, "HELLO")
    rig.pass_time(3)
    assert states(rig) == {"dut_power": ("away", "on"), "fan": ("safe", 100.0)}
    assert all(not out.is_new for out in rig.io._outs.values())
    assert rig.io.view().controller == s


def test_interrupted_look_waits_for_settle_then_confirms_twice_with_long_poll_s(make_rig, monkeypatch):
    """If _look() is cut short during settle_ms on a board with poll_s=60, it still settles right after settle_ms."""
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"] = 900
    rig = make_rig(outputs=outputs, timeout_s=2, reply_timeout_ms=20, poll_s=60)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    texts, until = rig.board.texts, []
    rig.board.texts = lambda: {**texts(), **({"fan": "100"} if until and rig.clock.now < until[0] else {})}
    rig.board.before = lambda _n, line: line == "FAN 40" and until.append(rig.clock.now + 0.85)
    the_look_is_cut_short(monkeypatch)
    typed(rig, s, "FAN 40")
    rig.pass_time(3)
    assert states(rig)["fan"] == ("away", 40.0)
    assert all(not out.is_new for out in rig.io._outs.values())
    assert rig.io.view().controller == s


def test_interrupted_look_on_oscillating_output_still_goes_safe(make_rig, monkeypatch):
    """Even if _look() was cut short, an output that keeps changing must not stay is_new forever."""
    rig = make_rig(timeout_s=2, reply_timeout_ms=20, poll_s=60)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    says_of_the_fan(rig, *[40, 50, 60] * 100)
    the_look_is_cut_short(monkeypatch)
    typed(rig, s, "FAN 40")
    rig.pass_time(4)
    assert states(rig)["fan"] == ("safe", 100.0) and rig.io.view().controller is None


def test_what_is_set_after_that_is_what_somebody_has_asked_for(make_rig):
    """Also if the first answer about it is wrong. So it is noticed when it is something else later on."""
    rig, s = nothing_heard_after(make_rig, "HELLO")
    the_next_answer_is_wrong(rig)
    rig.io.set(s, "fan", 40)
    rig.board.change("fan", 70.0)
    rig.pass_time(5)
    assert states(rig)["fan"] == ("safe", 100.0) and rig.io.view().controller is None


def test_so_is_its_safe_value(make_rig):
    """What it says instead is no answer to that, however often it says so."""
    rig, s = nothing_heard_after(make_rig, "FAN 40")
    rig.board.stuck["fan"] = 40.0
    assert {r.channel: r.outcome for r in rig.io.safe_state("operator").results}["fan"] == "failed"
    assert rig.io.view().output("fan").asked == 100.0


def test_who_are_you_typed_for_a_board_that_was_asked_so_while_it_was_starting():
    """Those questions were lost, and it is asked nothing else. So no answer is missing once it has answered the typed one."""
    rig = Rig(reads=[{"reply": "T={t_board} LID={lid}"}], outputs={}, actions=None, keepalive=None, timeout_s=10)
    rig.board.prints_every = 0.4
    rig.board.restart(2.5)
    s = rig.session(**WINDOW)
    rig.pass_time(5)
    assert [m.text for m in rig.io.messages.after(0)[0]].count("ID?") == 4 and len(rig.board.received) == 4
    assert "bench-fixture" in typed(rig, s, "ID?")
    rig.pass_time(3)
    assert not rig.io.errors() and rig.io.view().contact == "open"


def test_a_board_that_is_asked_so_again_and_again_is_there():
    """With a pause between two commands that takes longer than contact lasts without an answer."""
    rig = Rig(reads=[{"reply": "T={t_board} LID={lid}"}], outputs={}, actions=None, keepalive=None, timeout_s=1, pacing_ms=250)
    rig.board.prints_every = 1000
    rig.board.restart(2.5)
    s = rig.session(**WINDOW)
    rig.pass_time(5)
    sent = len(rig.board.received)
    typed(rig, s, "HELLO")
    assert len(rig.board.received) - sent > 4 and rig.io.view().contact == "open" and rig.io.view().controller == s


def test_a_line_that_was_still_on_its_way_and_a_wrong_one(make_rig):
    """The first is there after all that was awaited, and before the answer to who it is. Else they would be two that agree."""
    rig = make_rig(reads=[{"reply": STATUS}], keepalive=None)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    stream, rig.board.late_by = rig.board._streams[-1], -0.4            # (0.1 s after the question)

    def before(n: int, line: str) -> None:
        if line == "K1 1":
            for after in (0.51, 0.65):
                stream.says(b"K1=0 FAN=100 T=55 LID=0\r\n", rig.clock.now + after)
        elif line == "ID?":
            rig.board.faults[n] = "late_reply"
    rig.board.before = before
    typed(rig, s, "K1 1")
    assert states(rig)["dut_power"] == ("away", "on") and rig.board.received.count("K1 0") == 1


def test_once_in_step_what_was_printed_before_is_forgotten(make_rig):
    rig = make_rig(reads=[{"reply": STATUS}])
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    link, stream = rig.io._link, rig.board._streams[-1]
    link._in_step = False
    stream.says(b"K1=1 FAN=0 T=55 LID=0\r\n", rig.clock.now)
    link.get_in_step()
    assert link.listen(0.0) == {}


OFF_AS_PRINTED = "K1=0 FAN=100 T=55 LID=0"


def a_trick(rig: Rig, *, id_is_lost: bool = True) -> None:
    """The line TRICK switches the relay on, and is answered with what the board says while it is off."""
    does = rig.board.language.do

    def do(board, command, *, really, wrong):
        if command != "TRICK":
            return does(board, command, really=really, wrong=wrong)
        board.change("dut_power", "on")
        return OFF_AS_PRINTED
    rig.board.language.do = do
    if id_is_lost:
        rig.board.before = lambda n, line: line == "ID?" and rig.board.faults.update({n: "lost_reply"})


def a_printing_rig(make_rig, **changes) -> tuple[Rig, str]:
    """It can be asked nothing but who it is."""
    rig = make_rig(reads=[{"reply": STATUS}], reply_timeout_ms=200, keepalive=None, **changes)
    rig.board.prints_every = 0.2
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    assert states(rig) == SAFE
    rig.board.prints_every = 1000
    return rig, s


def test_an_answer_to_the_line_that_looks_printed_is_neither_the_state_nor_a_sign_of_life(make_rig):
    rig, s = a_printing_rig(make_rig, timeout_s=4)
    a_trick(rig)
    rig.clock.sleep(0.5)
    rig.io.run_due()                                    # (it has printed one more)
    before = rig.io._contact.last_good
    rig.clock.sleep(0.2)
    assert typed(rig, s, "TRICK") == [OFF_AS_PRINTED]
    rig.io.run_due()
    assert rig.io._contact.last_good == before
    assert states(rig)["dut_power"] == ("unknown", None)
    rig.clock.sleep(0.6)
    rig.board._streams[-1].says(OFF_AS_PRINTED.encode() + b"\r\n", rig.clock.now)         # one that is wrong
    rig.io.run_due()
    rig.io.run_due()
    assert states(rig)["dut_power"][0] != "safe" and "dut_power" in rig.io.on_record()


def test_nor_once_it_says_again_who_it_is(make_rig):
    """What it has said until then is forgotten, whoever has asked."""
    rig, s = a_printing_rig(make_rig, timeout_s=4)
    a_trick(rig)
    typed(rig, s, "TRICK")
    rig.board.before = None
    rig.clock.sleep(1)
    rig.io.run(s, "move", {"steps": 1})
    assert rig.io._link.listen(0.0) == {}


def test_a_board_that_prints_but_does_not_say_who_it_is_after_the_line_is_out_of_reach(make_rig):
    """Nothing it says can be told from the answer to the line."""
    rig, s = a_printing_rig(make_rig, timeout_s=2)
    rig.board.prints_every = 0.4
    rig.board.before = lambda n, line: line == "ID?" and rig.board.faults.update({n: "lost_reply"})
    typed(rig, s, "K1 1")
    rig.pass_time(3)
    view = rig.io.view()
    assert view.contact == "lost" and view.controller is None and "dut_power" in rig.io.on_record()


class InOrder(Scripted):
    """A board that works through its commands one after the other. `slow`: seconds for the next one of a kind, once each."""

    def __init__(self, clock) -> None:
        super().__init__(clock, {"ID?": [(0.01, b"bench-fixture\r\n")]})
        self.on, self.slow, self.lies = False, {}, 0

    def write(self, data: bytes) -> None:
        line = data.decode().strip()
        self.on = {"K1 0": False, "TRICK": True, "K1 1": True}.get(line, self.on)
        says = {"ID?": "bench-fixture", "TRICK": OFF_AS_PRINTED, "INFO": f"bench-fixture\r\n{OFF_AS_PRINTED}"}.get(line, "OK")
        if line == "STATUS?":
            self.lies -= 1
            says = f"K1={int(self.on and self.lies != 0)} FAN=100 T=25 LID=0"
        first, *others = [each.encode() + b"\r\n" for each in says.split("\r\n")]
        self.board[line] = [(self.slow.pop(line, 0.01), first), *((0.01, each) for each in others)]
        super().write(data)


def in_order_rig(**changes) -> tuple[Rig, InOrder, str]:
    rig = Rig(reply_timeout_ms=200, timeout_s=4, keepalive=None, **changes)
    board = InOrder(rig.clock)
    rig.board = board
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    assert states(rig) == SAFE
    return rig, board, s


def test_that_it_said_who_it_is_before_the_line_does_not_count():
    """That answer was still on its way, and the one to the line after it. With a wrong one, that would be two."""
    rig, board, s = in_order_rig()
    board.slow = {"STATUS?": 0.25, "ID?": 0.45}
    rig.io.refresh(s)                                   # (its answer is late, and so is who it is)
    assert not rig.io._link._in_step
    board.slow, board.lies = {"TRICK": 0.25}, 1
    typed(rig, s, "TRICK")
    assert board.on and states(rig)["dut_power"] == ("away", "on") and "dut_power" in rig.io.on_record()


def test_nor_does_an_answer_to_the_line_that_says_who_it_is():
    """And something else after that, which looks like the state."""
    rig, board, s = in_order_rig()
    rig.io.set(s, "dut_power", "on")
    board.slow, board.lies = {"INFO": 0.25}, 1
    typed(rig, s, "INFO")
    assert states(rig)["dut_power"] == ("away", "on") and rig.io.view().controller == s


@pytest.mark.parametrize("asked_once_more", [False, True])
def test_nor_does_the_answer_to_a_question_that_was_given_up_before(asked_once_more):
    """It was in step again without that one, as the one before it had come. `asked_once_more`: and what came then was not
    the answer to that question, but to the one before."""
    rig, board, s = in_order_rig()
    rig.io.set(s, "dut_power", "on")
    link = rig.io._link
    board.slow, link._in_step = {"ID?": 0.35}, False
    with pytest.raises(ExchangeFailed):
        link.get_in_step()
    rig.clock.sleep(0.1)
    board.slow = {"ID?": 0.3 if asked_once_more else 0.5}
    link._write("ID?")                                  # (the second one takes longer still)
    link.get_in_step()
    if asked_once_more:
        board.slow = {"ID?": 0.3}
        link.ask_who()
    board.slow, board.lies = {"INFO": 0.25}, 1
    typed(rig, s, "INFO")
    assert states(rig)["dut_power"] == ("away", "on")


def test_a_late_answer_to_the_line_is_no_sign_of_life(make_rig):
    """It looks like the one that an earlier command is still owed."""
    rig = make_rig(reply_timeout_ms=200, timeout_s=4, keepalive=None)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    rig.board.faults["MOVE 1"] = "lost_reply"
    with pytest.raises(DsoError):
        rig.io.run(s, "move", {"steps": 1})
    does, rig.board.late_by = rig.board.language.do, 0.05
    rig.board.language.do = lambda board, command, *, really, wrong: "OK" if command == "HELLO" else does(
        board, command, really=really, wrong=wrong)
    rig.board.before = lambda n, line: line in ("ID?", "HELLO") and rig.board.faults.update(
        {n: "lost_reply" if line == "ID?" else "late_reply"})
    before = rig.io._contact.last_good
    rig.clock.sleep(0.5)
    typed(rig, s, "HELLO")
    assert rig.io._contact.last_good == before


# ---- the timer of its firmware ---------------------------------------------------------------------------------------
def without_a_timer(rig: Rig, line: str) -> None:
    """After this line the relay is on, its timer has stopped, and it takes no sign of life any more."""
    does, stopped = rig.board.language.do, []

    def do(board, command, *, really, wrong):
        if command == line:
            stopped.append(True)
            board._alive_until.clear()
            board.timer = False
        if stopped and command.startswith("ALIVE"):
            return "ERR no timer"
        return does(board, "K1 1" if command == line else command, really=really, wrong=wrong)
    rig.board.language.do = do


def test_what_was_switched_on_goes_off_if_the_line_has_stopped_its_timer(make_rig):
    """It would stay on if this PC fails, although its file says that it does not."""
    rig = make_rig(timeout_s=2)
    s = rig.session(**WINDOW)
    rig.io.all_safe(s)
    without_a_timer(rig, "STOP TIMER")
    typed(rig, s, "STOP TIMER")
    assert rig.board.outputs["dut_power"] == "on"
    rig.pass_time(3)
    view = rig.io.view()
    assert rig.board.outputs["dut_power"] == "off" and states(rig) == SAFE and view.controller is None
    assert "The board has not confirmed a sign of life for 2 s, so its timer may not run" in view.note


@pytest.mark.parametrize("fault", ["lost_reply", "refused"])
def test_also_without_a_line(make_rig, fault):
    """Whatever the reason: it answers everything but the signs of life."""
    rig = make_rig(timeout_s=2, reply_timeout_ms=100)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(5)
    assert rig.board.outputs["dut_power"] == "on"
    rig.board.timer = False
    rig.board._alive_until.clear()
    rig.board.before = lambda n, line: line.startswith("ALIVE") and rig.board.faults.update({n: fault})
    if fault == "refused":
        rig.board.before, rig.board.refuses["ALIVE 2000"] = None, "no timer"
    rig.pass_time(3)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().controller is None


@pytest.mark.parametrize("reconnect", [True, False])
def test_only_a_confirmed_timer_extends_the_deadline(reconnect):
    now = [0.0]
    contact = Contact(2.0, lambda: now[0])
    contact.opened()
    contact.answered()
    contact.is_in_order()
    contact.alive_at = 0.25
    contact.timer_started()
    for now[0] in (1.0, 1.75, 2.25):
        if reconnect:
            contact.broke(True, True)
            contact.opened()
            contact.answered()
            contact.is_in_order()
        else:
            contact.forget_its_timer()
        assert not contact.timer_runs()
    assert contact.unconfirmed_for == 2.0


def test_short_reconnections_cannot_keep_a_relay_on_without_a_timer(make_rig):
    rig = make_rig(timeout_s=2, reply_timeout_ms=100, poll_s=0.2)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.timer = False
    rig.board._alive_until.clear()
    rig.board.refuses["ALIVE 2000"] = "no timer"
    for _ in range(3):
        rig.pass_time(0.65)
        rig.board.unplug(0.05)
        rig.pass_time(0.5)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().controller is None


def test_how_long_nobody_knows_begins_with_the_connection():
    """That it was not connected for an hour is no reason to switch anything off."""
    now = [0.0]
    contact = Contact(2.0, lambda: now[0])
    now[0] = 3600.0
    contact.opened()
    now[0] += 1.5
    assert contact.unconfirmed_for == 1.5


def test_a_sign_of_life_that_is_lost_now_and_then_does_no_harm(make_rig):
    rig, n_signs = make_rig(timeout_s=2, reply_timeout_ms=100), []
    s = rig.session()
    rig.io.set(s, "dut_power", "on")

    def before(n: int, line: str) -> None:
        if line.startswith("ALIVE"):
            n_signs.append(n)
            if len(n_signs) % 3:                        # two of three
                rig.board.faults[n] = "lost_reply"
    rig.board.before = before
    rig.pass_time(20)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s


def test_a_single_late_sign_of_life_does_not_lose_control(make_rig):
    """After one late ALIVE reply, ID? waits behind it, gets back in step, and confirms the next ALIVE in time."""
    rig, once = make_rig(timeout_s=1, reply_timeout_ms=250, poll_s=0.2), [True]
    rig.board.delay, rig.board.late_by = 0.1, 0.1
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(1.0)
    rig.board.before = lambda n, line: line.startswith("ALIVE") and once and once.pop() and rig.board.faults.update(
        {n: "late_reply"})
    rig.pass_time(5.0)
    assert not once and rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s


@pytest.mark.parametrize("timeout_s, reply_ms, pacing_ms, delay", [
    (2.0, 500, 0, 0.205),
    (2.0, 500, 125, 0.205),
    (1.0, 250, 125, 0.1),
])
def test_a_late_sign_of_life_during_tight_polling_does_not_lose_control(make_rig, timeout_s, reply_ms, pacing_ms, delay):
    """Routine polls and pacing waits must not push ALIVE late or jump ahead of retrying a timed-out ALIVE."""
    reads = [{"send": "K1?", "reply": "K1={dut_power}"}, {"send": "FAN?", "reply": "FAN={fan}"},
             {"send": "T?", "reply": "T={t_board}"}, {"send": "LID?", "reply": "LID={lid}"}]
    rig, once = make_rig(timeout_s=timeout_s, reply_timeout_ms=reply_ms, pacing_ms=pacing_ms, poll_s=0.05, reads=reads), [True]
    rig.board.delay, rig.board.late_by = delay, 0.1
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(timeout_s)
    # Wait until ALIVE runs mid-round (just after a poll, with more polls still to come in the round).
    rig.board.before = lambda n, line: line.startswith("ALIVE") and rig.board.received[-2] == "FAN?" and once and once.pop() and rig.board.faults.update(
        {n: "late_reply"})
    rig.pass_time(6.0 * timeout_s)
    assert not once and rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s


def test_losing_contact_during_sign_of_life_without_identify_raises_lost(make_rig):
    """After a sign of life ends in lost contact, _between must check contact before returning."""
    rig = make_rig(outputs=None, identify=None, reads=[{"reply": "T={t_board} LID={lid}"}],
                   timeout_s=2.0, reply_timeout_ms=500)
    s = rig.session(**WINDOW)
    rig.io.refresh(s)
    rig.pass_time(1.5)
    rig.board.prints = []
    rig.board.before = lambda n, _line: (rig.io.view(), rig.board.faults.update({n: "lost_reply"}))
    with pytest.raises(DsoError, match="no contact|sign of life|timer"):
        typed(rig, s, "MOVE 5")


def test_a_timer_that_nobody_can_be_sure_of_switches_nothing_on(make_rig):
    """The last sign of life was confirmed just now. But then somebody has typed something."""
    rig = make_rig(reply_timeout_ms=100)
    s = rig.session(**WINDOW)
    rig.io.run(s, "move", {"steps": 1})
    rig.board.before = lambda n, line: line.startswith("ALIVE") and rig.board.faults.update({n: "lost_reply"})
    typed(rig, s, "TIMER OFF")
    with pytest.raises(DsoError, match="dut_power was not changed: the board does not confirm the sign of life"):
        rig.io.set(s, "dut_power", "on")


def test_its_timer_is_started_anew_at_once(make_rig):
    """The line may have stopped it, or set it to an hour."""
    rig = make_rig(reply_timeout_ms=100)
    window = rig.session(**WINDOW)
    rig.io.set(window, "dut_power", "on")
    before = len(rig.board.received)
    typed(rig, window, "ALIVE 3600000")
    since = rig.board.received[before + 1:]
    assert since.index("ALIVE 2000") < since.index("STATUS?")
    rig.board.unplug()
    rig.pass_time(3)
    assert rig.board.outputs["dut_power"] == "off"


# ---- before it is sent -----------------------------------------------------------------------------------------------
def test_that_every_output_may_be_on_is_on_disk_first(rig, window):
    noted = []
    rig.board.before = lambda _n, line: line == "VERSION?" and noted.append(rig.saved[-1][0][0]["outputs"])
    typed(rig, window, "VERSION?")
    assert noted == [["dut_power", "fan"]]


def test_nothing_is_sent_if_that_cannot_be_written(rig, window):
    rig.disk_full = True
    with pytest.raises(DsoError, match="the line was not sent: .* cannot be written to disk .no space left"):
        typed(rig, window, "K1 1")
    assert "K1 1" not in rig.board.received
    rig.disk_full = False
    assert typed(rig, window, "K1 1") == ["OK"]


def locked(rig: Rig, s: str) -> float:
    rig.io.safe_state("somebody")
    return rig.clock.now


def a_script_has_it(rig: Rig, s: str) -> float:
    rig.io.end_session(s, clean=True)
    script = rig.session("ripple_test.py", pid=5)
    rig.io.set(script, "dut_power", "on")
    return rig.clock.now


def decided_before_a_safe_state(rig: Rig, s: str) -> float:
    decided = rig.clock.now
    rig.clock.sleep(1)
    rig.io.rearm(s, rig.io.safe_state("somebody").revision)
    return decided


@pytest.mark.parametrize("happens, error", [(locked, SafeStateLatched), (a_script_has_it, ControlDenied),
                                            (decided_before_a_safe_state, StaleDecision)])
def test_it_is_refused_and_nothing_is_sent(rig, window, happens, error, caplog):
    caplog.set_level(logging.INFO)
    decided = happens(rig, window)
    s = window if happens is not a_script_has_it else rig.session(**WINDOW)
    with pytest.raises(error):
        rig.io.typed.line(s, "FAN 40", decided_at=decided)
    assert "FAN 40" not in rig.board.received and not any("typed" in m for m in caplog.messages)


def test_a_safe_state_at_the_last_moment(rig, window, monkeypatch, caplog):
    """It comes while the line waits for its turn."""
    caplog.set_level(logging.INFO)
    write = type(rig.io._link)._write

    def just_then(link, line, last_moment=None):
        if line == "FAN 40":
            rig.io._access.lock("somebody")
        write(link, line, last_moment)
    monkeypatch.setattr(type(rig.io._link), "_write", just_then)
    with pytest.raises(SafeStateLatched):
        typed(rig, window, "FAN 40")
    assert "FAN 40" not in rig.board.received and not any("typed" in m for m in caplog.messages)


def test_it_is_not_sent_unless_its_timer_runs(make_rig):
    rig = make_rig(reply_timeout_ms=100)
    window = rig.session(**WINDOW)
    rig.io.run(window, "move", {"steps": 1})
    rig.clock.sleep(1.05)
    rig.board.before = lambda n, line: line.startswith("ALIVE") and rig.board.faults.update({n: "lost_reply"})
    with pytest.raises(DsoError, match="the line was not sent: the board does not confirm the sign of life"):
        typed(rig, window, "K1 1")
    assert "K1 1" not in rig.board.received


@pytest.mark.parametrize("text, why", [
    ("", "nothing to send"), ("  \t ", "nothing to send"), ("K1 1\nFAN 40", "one line at a time"),
    ("K1 1\rFAN 40", "one line at a time"), ("x" * 1001, "1001 characters"), ("caf\ud800", "cannot be sent")])
def test_what_cannot_be_sent_as_one_line(rig, window, text, why):
    before = len(rig.board.received)
    with pytest.raises(ValueError, match=why):
        typed(rig, window, text)
    assert rig.board.received[before:] == [] and not rig.io.away()


def test_the_longest_line(rig, window):
    typed(rig, window, "x" * 1000)
    assert "x" * 1000 in rig.board.received


def test_a_module_that_speaks_modbus_has_no_lines(make_rig):
    rig = make_rig(MODBUS)
    s = rig.session(**WINDOW)
    with pytest.raises(ValueError, match="speaks Modbus: it has registers, and no lines"):
        typed(rig, s, "K1 1")
    assert rig.board.received == []


# ---- while it is under way ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("fault", FAULTS)
def test_it_is_never_sent_twice(rig, window, fault):
    rig.board.faults["K1 1"] = fault
    try:
        typed(rig, window, "K1 1")
    except DsoError as exc:
        assert isinstance(exc, UncertainExecution) and fault == "cable"
        assert "It may have been done all the same" in str(exc)
    rig.pass_time(20)
    assert rig.board.received.count("K1 1") == 1


def test_who_has_typed_it_is_in_the_log(rig, window, caplog):
    with caplog.at_level(logging.INFO):
        typed(rig, window, "K1 1")
    assert "fixture: MetriDeck typed 'K1 1'" in caplog.messages


def test_what_was_said_because_of_it_can_be_told_from_the_rest(rig, window):
    after = rig.io.messages.after(0)[0][-1].number
    typed(rig, window, "K1 1")
    typed(rig, window, "HELLO")
    messages = rig.io.messages.after(after)[0]
    assert [(m.way, m.text) for m in messages if m.cause == "typed"] == [
        (">", "K1 1"), ("<", "OK"), (">", "HELLO"), ("<", "ERR what is HELLO")]
    assert {m.text for m in messages if m.cause == "routine"} >= {"ID?", "bench-fixture", "STATUS?"}


def test_what_has_come_before_is_no_answer_to_it(rig, window):
    rig.board._streams[-1].says(b"door opened\r\n", rig.clock.now)
    assert typed(rig, window, "K1 1") == ["OK"]
    assert "door opened" in [m.text for m in rig.io.messages.after(0)[0]]


def test_asking_who_it_is_by_hand(rig, window):
    """MetriDeck does not take that answer for one to its own question, nor wait for it once more."""
    errors, begun = rig.io.view().error_count, rig.clock.now
    assert typed(rig, window, "ID?") == ["bench-fixture"]
    assert rig.io.view().error_count == errors and rig.clock.now - begun < 0.6


def test_what_fits_nothing_in_the_file_is_marked(make_rig):
    rig = make_rig(error=None)
    s = rig.session(**WINDOW)
    rig.board.language.refusal = lambda _command, _why: "no idea"
    assert typed(rig, s, "HELLO") == ["no idea"]
    assert [(m.way, m.text) for m in rig.io.messages.after(0)[0] if m.cause == "typed"][1:] == [("?", "no idea")]


def test_everything_that_comes_in_time_is_given_back(rig, window):
    """Also several lines, but not what comes later: the board has `reply_timeout_ms`."""
    stream = rig.board._streams[-1]

    def answers(_n: int, line: str) -> None:
        if line == "HELP":
            for at, text in [(0.05, b"one\r\n"), (0.1, b"\r\ntwo\r\n"), (0.505, b"three\r\n")]:
                stream.says(text, rig.clock.now + at)
    rig.board.before = answers
    assert rig.profile.settings.reply_timeout_ms == 500
    assert typed(rig, window, "HELP") == ["ERR what is HELP", "one", "two"]
    assert ("?", "three") in [(m.way, m.text) for m in rig.io.messages.after(0)[0]]
    assert states(rig) == SAFE


def test_a_board_that_never_stops_talking(rig, window):
    stream, begun = rig.board._streams[-1], rig.clock.now

    def flood(_n: int, line: str) -> None:
        if line == "LOG":
            for n in range(5000):
                stream.says(b"noise %d\r\n" % n, rig.clock.now + n * 1e-4)
    rig.board.before = flood
    said = typed(rig, window, "LOG")
    assert len(said) == 1000 and "noise 1" in said
    assert rig.clock.now - begun < 2 and states(rig) == SAFE


def test_nonsense_without_an_end(rig, window):
    """A board that has gone on at another speed."""
    stream = rig.board._streams[-1]
    rig.board.before = lambda _n, line: line == "FAST" and stream.says(b"\xf0" * 5000, rig.clock.now + 0.01)
    said = typed(rig, window, "FAST")
    assert len(said) <= 2 and rig.board.received.count("FAST") == 1


def test_signs_of_life_go_out_on_time_between_ten_lines(make_rig):
    rig = make_rig(reply_timeout_ms=500, error=None)
    s = rig.session(**WINDOW)
    rig.io.set(s, "dut_power", "on")
    signs = [rig.clock.now]
    rig.board.before = lambda _n, line: line.startswith("ALIVE") and signs.append(rig.clock.now)
    for n in range(10):
        assert typed(rig, s, f"X{n}") == []             # nothing comes: it waits for all of the 0.5 s
        rig.io.run_due()
    assert max(b - a for a, b in zip(signs, signs[1:])) < 1.0
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s


@pytest.mark.parametrize("answers", [True, False])
def test_a_safe_state_does_not_wait_for_the_answer(threaded, answers):
    io, board = threaded(reply_timeout_ms=500, error=None)
    s = io.open_session(**WINDOW)
    io.set(s, "dut_power", "on")
    came, is_sent = [], threading.Event()

    def before(_n: int, line: str) -> None:
        came.append((time.perf_counter(), line))
        if line == "HELLO":
            board.mute = not answers
            is_sent.set()
    board.before = before
    typing = threading.Thread(target=lambda: io.typed.line(s, "HELLO"))
    typing.start()
    assert is_sent.wait(5)
    time.sleep(0.1)
    pressed = time.perf_counter()
    io.safe_state("a test")
    typing.join(5)
    first = next(at for at, line in came if at > pressed)
    assert first - pressed < 0.25, "it waits for 0.5 s, and looks every 0.05 s whether something more urgent has come"
    assert not typing.is_alive() and io.view().latched
    if answers:
        assert board.outputs["dut_power"] == "off" and io.view().output("dut_power").state == "safe"
