"""The controller of an I/O board when something goes wrong again and again, slowly, or without any error."""
from __future__ import annotations

import re
import threading
import time

import pytest

from metrideck.auxio.sim import SimStream
from metrideck.errors import ControlEnded, DsoError, Interrupted

from .rig import KEEPALIVE, described

PRINTS = [{"reply": "K1={dut_power} FAN={fan} T={t_board} LID={lid}"}]


# ---- again and again --------------------------------------------------------------------------------------------
def test_a_loose_cable_never_uses_up_the_safe_values(make_rig):
    rig = make_rig(keepalive=None, timer=False)
    for n in range(8):
        s = rig.session()
        rig.io.set(s, "dut_power", "on")
        rig.board.unplug()
        rig.pass_time(2.5)
        rig.board.plug_in()
        rig.pass_time(1.5)
        assert rig.board.outputs["dut_power"] == "off", f"after loss {n + 1}"
        rig.io.end_session(s, clean=False)


def test_a_safe_value_that_never_arrived_does_not_count(make_rig):
    rig = make_rig(keepalive=None, timer=False)
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.unplug()
    rig.pass_time(3)
    rig.board.plug_in()
    breaks = []

    def before(n: int, line: str) -> None:
        if line == "K1 0" and len(breaks) < 6:
            breaks.append(n)
            rig.board.faults[n] = "cable"
    rig.board.before = before
    rig.pass_time(3)
    assert len(breaks) == 6 and rig.board.outputs["dut_power"] == "off"


def test_an_output_that_was_found_safe_is_no_longer_said_to_have_its_old_value(rig):
    """Contact is lost while something else is made safe. The fan goes safe by its own timer."""
    s = rig.session()
    rig.io.acknowledge(s, rig.io.set(s, "fan", 40).serial)      # (stays when the program ends)

    def before(n: int, line: str) -> None:
        if line == "K1 1":
            rig.board.faults.update(dict.fromkeys(range(n + 1, n + 7), "lost_command"))
    rig.board.before = before
    with pytest.raises(DsoError):
        rig.io.set(s, "dut_power", "on")
    rig.io.end_session(s, clean=True)
    rig.pass_time(6)
    fan = next(o for o in rig.io.view().outputs if o.channel == "fan")
    assert not rig.io.away()
    assert (fan.state, fan.value, fan.asked) == ("safe", 100.0, 100.0)


@pytest.mark.parametrize("away", [True, False])
def test_how_soon_a_cable_that_was_out_for_long_is_noticed(make_rig, away):
    """While an output may still be on, at most 2 s after it is plugged in again; if not, there is no hurry."""
    rig = make_rig(keepalive=None, timer=False)
    s = rig.session()
    rig.io.set(s, "dut_power", "on" if away else "off")
    rig.board.unplug()
    rig.pass_time(300)
    rig.board.plug_in()
    rig.pass_time(2.5)
    assert rig.io.view().contact == ("open" if away else "lost") and rig.board.outputs["dut_power"] == "off"


def test_an_output_that_changes_by_itself_all_the_time(rig):
    """It does go to its safe value each time, but does not stay there. That is not fought without end: three times in 30 s.
    What is said about it is true, and says when it is sent again. Nobody is sure of it, so the rest does not stay on."""
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    begun = rig.clock.now
    while rig.clock.now < begun + 28:
        if rig.board.outputs["fan"] == 100.0:
            rig.board.change("fan", 0.0)
        rig.pass_time(1)
        if rig.clock.now > begun + 7:
            view = rig.io.view()
            assert view.output("fan").state == "away" and view.controller is None and rig.board.outputs["dut_power"] == "off"
            assert re.search(r"fan does not stay at 100: it reads 0 %, and that is sent again at \d\d:\d\d:\d\d\.", view.note)
    assert rig.board.received.count("FAN 100") <= 4             # (once at the beginning)
    rig.pass_time(5)
    assert rig.board.outputs["fan"] == 100.0 and "does not stay" not in rig.io.view().note
    rig.board.change("fan", 0.0)                                # it is still watched, although no program is in control
    rig.pass_time(2)
    assert rig.board.outputs["fan"] == 100.0


def test_an_output_that_changes_and_cannot_be_made_safe(rig):
    """Its safe value is sent again and again, for as long as it has never been there."""
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.stuck["fan"] = 0.0
    rig.pass_time(10)
    view = rig.io.view()
    assert view.output("fan").state == "away" and view.controller is None and rig.board.outputs["dut_power"] == "off"
    assert "The output fan is not confirmed at 100, so everything is made safe" in view.note
    del rig.board.stuck["fan"]
    rig.pass_time(1.5)
    assert rig.board.outputs["fan"] == 100.0 and rig.io.view().output("fan").state == "safe"


def test_a_program_that_sets_it_again_starts_the_count_anew(make_rig):
    rig = make_rig(keepalive=None, timer=False)
    for _ in range(6):
        s = rig.session()
        rig.io.set(s, "dut_power", "on")
        rig.io.set(s, "fan", 40)
        rig.board.outputs["fan"] = 0.0                  # the firmware does something by itself
        rig.pass_time(3)
        assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}
        assert "The output fan reads 0 % although it was set to 40 %, so everything is made safe" in rig.io.view().note
        rig.io.end_session(s, clean=False)


# ---- slowly -----------------------------------------------------------------------------------------------------
def slow_fan() -> dict:
    outputs = described()["outputs"]
    outputs["fan"]["settle_ms"] = 3000
    return outputs


@pytest.mark.parametrize("busy", ["set", "all_safe"])
def test_a_safe_state_does_not_wait_for_a_slow_output(threaded, busy):
    io, board = threaded(outputs=slow_fan())
    s = io.open_session("script")
    io.set(s, "dut_power", "on")
    before = threading.Event()
    board.before = lambda _n, line: before.set() if line == "FAN 100" else None
    if busy == "all_safe":                              # (a program that crashes: all commands go out before the wait)
        work = threading.Thread(target=lambda: io.all_safe(s))
    else:
        work = threading.Thread(target=lambda: _quietly(lambda: io.set(s, "fan", 100)))
    work.start()
    assert before.wait(2)
    time.sleep(0.1)
    board.received.clear()
    started = time.perf_counter()
    stop = threading.Thread(target=lambda: io.safe_state("Pat"))
    stop.start()
    while "K1 0" not in board.received:
        assert time.perf_counter() - started < 1.0, "Safe State waits for the fan"
        time.sleep(0.005)
    stop.join(10)
    work.join(10)
    assert not io.away() and board.outputs == {"dut_power": "off", "fan": 100.0}


def _quietly(what) -> None:
    try:
        what()
    except DsoError:
        pass


def test_a_crash_does_not_wait_for_what_is_going_on(threaded):
    io, board = threaded(timer=False)
    s = io.open_session("script")
    io.set(s, "dut_power", "on")
    told: list[Exception] = []

    def silence() -> None:
        try:
            io.check_timer(s, 20)
        except DsoError as exc:
            told.append(exc)
    work = threading.Thread(target=silence)
    work.start()
    time.sleep(0.2)
    started = time.perf_counter()
    results = io.end_session(s, clean=False)
    assert time.perf_counter() - started < 1.0
    assert [r.outcome for r in results] == ["confirmed", "confirmed"] and board.outputs["dut_power"] == "off"
    work.join(2)
    assert isinstance(told[0], Interrupted)


def test_nothing_is_done_for_a_program_that_has_ended(threaded):
    """It died while its request was waiting for the board to start."""
    io, board = threaded()
    board.restarts_on_connect = 1.5
    s = io.open_session("script")
    told: list[Exception] = []

    def request(what) -> None:
        try:
            what()
        except DsoError as exc:
            told.append(exc)
    work = [threading.Thread(target=request, args=(what,)) for what in
            (lambda: io.set(s, "dut_power", "on"), lambda: io.run(s, "move", {"steps": 200}))]
    for thread in work:
        thread.start()
    time.sleep(0.5)
    io.end_session(s, clean=False)
    for thread in work:
        thread.join(10)
    assert len(told) == 2
    assert not {"K1 1", "MOVE 200"} & set(board.received) and board.history == []


# ---- without any error ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("keepalive", [None, KEEPALIVE, "any"])
def test_a_board_that_prints_its_outputs_and_falls_silent(make_rig, keepalive):
    rig = make_rig(keepalive=keepalive, timer=False, reads=PRINTS)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(20)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s
    rig.board.silent = True
    rig.pass_time(8)
    view = rig.io.view()
    assert view.contact == "lost" and view.controller is None and "No contact since" in view.note
    rig.board.silent = False
    rig.pass_time(15)
    assert rig.board.outputs["dut_power"] == "off"


def test_a_board_that_answers_but_prints_nothing_any_more(make_rig):
    rig = make_rig(keepalive=None, timer=False, reads=PRINTS)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    rig.board.prints = []
    rig.pass_time(20)
    view = rig.io.view()
    assert rig.board.outputs["dut_power"] == "off"
    assert view.controller is None and "dut_power" in view.note
    with pytest.raises(ControlEnded):
        rig.io.set(s, "fan", 40)


def test_an_answer_that_leaves_the_output_out(make_rig, monkeypatch):
    from metrideck.auxio.profile import RegexReply

    rig = make_rig(keepalive=None, timer=False, reads=[
        {"send": "STATUS?", "regex": r"FAN=(?P<fan>\S+)(?: K1=(?P<dut_power>\S+))?", "example": "FAN=100 K1=0"},
        {"send": "IN?", "reply": "T={t_board} LID={lid}"}])
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(3)
    monkeypatch.setattr(RegexReply, "render", lambda _self, values: f"FAN={values['fan']}")
    rig.pass_time(12)
    assert rig.board.outputs["dut_power"] == "off"
    assert rig.io.view().controller is None and "dut_power" in rig.io.view().note


def test_any_message_is_the_sign_of_life_of_a_board_that_prints(make_rig):
    rig = make_rig(keepalive="any", timer=True, reads=PRINTS)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(20)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().contact == "open"


@pytest.mark.parametrize("timer", [False, True])
def test_the_pc_sleeps_while_an_answer_is_on_its_way(make_rig, monkeypatch, timer):
    rig = make_rig(keepalive=KEEPALIVE if timer else None, timer=timer)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(1)
    read, slept = SimStream.read, []

    def sleeps_once(self: SimStream, timeout: float) -> bytes:
        data = read(self, timeout)
        if data and not slept:
            slept.append(True)
            rig.clock.sleep(3600)
        return data
    monkeypatch.setattr(SimStream, "read", sleeps_once)
    rig.pass_time(3610)
    assert slept and rig.board.outputs["dut_power"] == "off"
    with pytest.raises(ControlEnded, match="contact with the board was lost"):
        rig.io.set(s, "fan", 40)


def test_a_value_that_never_came_is_a_fault(make_rig):
    rig = make_rig(outputs=None, actions=None, identify=None, keepalive=None, reads=[{"reply": "T={t_board} LID={lid}"}])
    rig.board.prints = []
    reading = rig.io.read(rig.session(), "t_board")
    assert (reading.value, reading.fault) == (None, "stale")


def test_one_lost_answer_to_a_question_is_nothing(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.faults["STATUS?"] = "lost_reply"
    assert rig.io.read(s, "t_board").value == 55.0


def test_enabling_a_board_that_is_not_locked_disturbs_nobody(rig):
    a, b = rig.session("A"), rig.session("B")
    rig.io.set(a, "dut_power", "on")
    decided = rig.clock()
    rig.clock.sleep(0.1)
    rig.io.rearm(b, rig.io.view().stop_revision)
    rig.io.set(a, "fan", 40, decided_at=decided)
