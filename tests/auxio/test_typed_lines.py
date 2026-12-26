"""A line that a person types for a board: nobody knows what it does, and nothing may go unnoticed because of that."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from metrideck.auxio.sim import FAULTS
from metrideck.auxio.typed import Typed
from metrideck.errors import ControlDenied, DsoError, Interrupted, SafeStateLatched, StaleDecision, UncertainExecution

from .rig import MODBUS, Rig, described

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
