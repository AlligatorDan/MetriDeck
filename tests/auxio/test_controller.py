"""The controller of an I/O board: reading, setting, and who is in control."""
from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pytest

from metrideck.auxio import controller
from metrideck.errors import ControlDenied, DsoError, ExchangeFailed, UncertainExecution, VerificationFailed

from .rig import KEEPALIVE, described



def test_looking_never_switches_anything(rig):
    rig.board.outputs["dut_power"] = "on"                       # somebody else's doing
    s = rig.session()
    assert rig.io.read(s, "t_board").unit == "degC"
    assert rig.io.refresh(s).output("dut_power").value == "on"
    rig.pass_time(10)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller is None
    assert "ALIVE 2000" not in rig.board.received               # it would start the timer of its firmware


def test_a_board_nobody_has_looked_after_starts_from_safe(rig):
    rig.board.outputs.update(dut_power="on", fan=20.0)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    assert rig.board.outputs == {"dut_power": "off", "fan": 40.0}
    assert [h[1:] for h in rig.board.history] == [("dut_power", "off"), ("fan", 100.0), ("fan", 40.0)]


def test_set_says_what_the_board_reads_back(rig):
    r = rig.io.set(rig.session(), "dut_power", "on")
    assert (r.output.state, r.output.value, r.view.controller_name) == ("away", "on", "script")
    rig.board.faults["FAN 40"] = "ignored"
    with pytest.raises(VerificationFailed, match="fan.*40.*still reads 100"):
        rig.io.set(rig.io.view().controller, "fan", 40)


def test_a_lost_answer_is_settled_by_reading_and_nothing_is_sent_twice(rig):
    s = rig.session()
    rig.io.set(s, "fan", 50)
    rig.board.faults["K1 1"] = "lost_reply"
    assert rig.io.set(s, "dut_power", "on").output.value == "on"
    rig.board.faults["FAN 60"] = "lost_command"
    with pytest.raises(VerificationFailed):
        rig.io.set(s, "fan", 60)
    assert (rig.board.received.count("K1 1"), rig.board.received.count("FAN 60")) == (1, 1)


def test_an_action_is_never_repeated(rig):
    s = rig.session()
    rig.io.run(s, "move", {"steps": 200})
    rig.board.faults["MOVE 100"] = "lost_reply"
    with pytest.raises(UncertainExecution, match="move"):
        rig.io.run(s, "move", {"steps": 100})
    assert rig.board.received.count("MOVE 100") == 1


def test_one_program_controls_the_whole_board(rig):
    a, b = rig.session("A"), rig.session("B")
    rig.io.set(a, "dut_power", "on")
    for change in (lambda: rig.io.set(b, "fan", 40), lambda: rig.io.run(b, "move", {"steps": 1})):
        with pytest.raises(ControlDenied, match="A"):
            change()
    assert rig.io.read(b, "dut_power").value == "on"
    rig.io.end_session(a, clean=True)
    rig.io.set(b, "fan", 40)


def test_what_stays_on_when_a_program_ends(rig):
    for clean, keep, told, stays in [(True, False, True, True), (True, False, False, False), (False, False, True, False),
                                     (False, True, True, True), (False, True, False, False)]:
        s = rig.session(keep_outputs_on=keep)
        r = rig.io.set(s, "dut_power", "on")
        if told:
            rig.io.acknowledge(s, r.serial)
        rig.io.end_session(s, clean=clean)
        assert (rig.board.outputs["dut_power"] == "on") is stays, (clean, keep, told)


def test_the_controller_stays_small():
    assert len(Path(controller.__file__).read_text("utf-8").splitlines()) < 900


# ---- ends ------------------------------------------------------------------------------------------------------
def test_an_abnormal_end_makes_the_whole_board_safe(rig):
    first = rig.session("first")
    rig.io.acknowledge(first, rig.io.set(first, "dut_power", "on").serial)
    rig.io.end_session(first, clean=True)
    second = rig.session("second")
    rig.io.set(second, "fan", 40)
    assert rig.board.outputs == {"dut_power": "on", "fan": 40.0}            # the next program finds it as it was left
    made = rig.io.end_session(second, clean=False)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}
    assert [(r.channel, r.outcome) for r in made] == [("dut_power", "confirmed"), ("fan", "confirmed")]


def test_who_only_looked_leaves_nothing_behind(rig):
    a, b = rig.session("A"), rig.session("B")
    rig.io.set(a, "dut_power", "on")
    rig.io.read(b, "fan")
    assert rig.io.end_session(b, clean=False) == [] and rig.board.outputs["dut_power"] == "on"
    with pytest.raises(DsoError, match="ended"):
        rig.io.read(b, "fan")


def test_a_program_ends_once_and_whoever_asks_again_hears_the_same(rig):
    s, looked = rig.session("A"), rig.session("B")
    rig.io.set(s, "dut_power", "on")
    made = rig.io.end_session(s, clean=False)
    assert {r.channel: r.outcome for r in made} == {"dut_power": "confirmed", "fan": "confirmed"}
    assert rig.io.end_session(s, clean=False) == made and rig.io.end_session(s, clean=True) == made
    assert rig.io.end_session(looked, clean=False) == rig.io.end_session(looked, clean=False) == []
    assert rig.io.end_session("nobody", clean=False) == []


def test_an_end_that_fails_fails_for_whoever_asks_again_too(rig, monkeypatch):
    s, failed = rig.session("A"), Future()
    rig.io.set(s, "dut_power", "on")
    failed.set_exception(DsoError("the board is closed"))
    monkeypatch.setattr(rig.io._worker, "submit", lambda *args, **kw: failed)
    for _ in range(2):
        with pytest.raises(DsoError, match="the board is closed"):
            rig.io.end_session(s, clean=False)


def test_not_every_end_is_remembered_for_ever(rig, monkeypatch):
    monkeypatch.setattr(controller, "_ENDS_KEPT", 3)
    for _ in range(8):
        s = rig.session()
        rig.io.set(s, "dut_power", "on")
        made = rig.io.end_session(s, clean=False)
    assert len(rig.io._ends) <= 4 and rig.io.end_session(s, clean=False) == made


def test_what_a_program_keeps_on_is_named_if_it_was_to_go_safe_and_did_not(rig):
    """It wants its outputs left on whatever happens; but this one it has switched off, and the board does not do it."""
    s = rig.session("A", keep_outputs_on=True)
    for output, value in (("dut_power", "on"), ("fan", 40)):
        rig.io.acknowledge(s, rig.io.set(s, output, value).serial)
    rig.board.before = lambda n, _line: rig.board.faults.update({n: "ignored"})
    with pytest.raises(VerificationFailed):
        rig.io.set(s, "dut_power", "off")
    assert [(r.channel, r.outcome) for r in rig.io.end_session(s, clean=False)] == [("dut_power", "failed")]
    assert rig.board.outputs["fan"] == 40


@pytest.mark.parametrize("lost_by", ["contact", "a Safe State"])
@pytest.mark.parametrize("keep", [False, True])
def test_one_that_has_lost_control_still_answers_for_what_it_has_switched_on(make_rig, lost_by, keep):
    rig = make_rig(timer=False)
    s, other = rig.session("A", keep_outputs_on=keep, pid=7), rig.session("B", pid=8)
    rig.io.set(s, "dut_power", "on")
    rig.board.unplug()
    if lost_by == "contact":
        rig.pass_time(6)
        assert rig.io.view().contact == "lost"
    else:
        rig.io.safe_state("somebody")
    assert rig.io.view().controller is None and rig.board.outputs["dut_power"] == "on"
    assert rig.io.answering(7) == [s] and rig.io.answering(8) == []
    assert rig.io.what_is_away(s) == ["dut_power"] and rig.io.what_is_away(other) == []
    assert rig.io.end_session(other, clean=False) == []
    assert ("dut_power", "failed") in [(r.channel, r.outcome) for r in rig.io.end_session(s, clean=False)]
    rig.board.plug_in()
    rig.pass_time(10)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.answering(7) == []


def test_what_a_program_answers_for_is_the_whole_board_while_it_is_in_control(rig):
    s, other = rig.session("A", pid=7), rig.session("B", pid=8)
    assert rig.io.answering(7) == [] and rig.io.what_is_away(s) == []
    for output, value in (("dut_power", "on"), ("fan", 40)):
        rig.io.acknowledge(s, rig.io.set(s, output, value).serial)
    assert rig.io.answering(7) == [s] and rig.io.what_is_away(s) == rig.io.what_is_away() == ["dut_power", "fan"]
    assert rig.io.what_is_away(other) == []
    rig.io.end_session(s, clean=True)                           # left on on purpose
    assert rig.io.answering(7) == [s] and rig.io.end_session(s, clean=False) == []


# ---- what counts as confirmed ----------------------------------------------------------------------------------
def test_safe_means_two_reads_in_a_row(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    before = rig.board.received.count("STATUS?")
    assert {r.outcome for r in rig.io.all_safe(s)} == {"confirmed"}
    assert rig.board.received.count("STATUS?") - before == 2
    rig.io.set(s, "dut_power", "on")
    before = len(rig.board.received)
    rig.board.faults["STATUS?"] = "wrong_reply"                 # the first of them says that the relay is still on
    assert {r.outcome for r in rig.io.all_safe(s)} == {"confirmed"}
    assert rig.board.received[before:].count("STATUS?") == 3
    assert rig.io.view().output("dut_power").state == "safe"


def test_an_output_that_cannot_report_itself(make_rig):
    data = described()
    data["outputs"]["dut_power"]["readback"] = "none"
    data["reads"] = [{"send": "S", "reply": "FAN={fan} T={t_board} LID={lid}"}]
    rig = make_rig(outputs=data["outputs"], reads=data["reads"])
    s = rig.session("A")
    out = rig.io.set(s, "dut_power", "on").output
    assert (out.state, out.value, out.asked) == ("sent", None, "on") and rig.io.away()
    results = {r.channel: r.outcome for r in rig.io.end_session(s, clean=False)}
    assert results == {"dut_power": "unconfirmed", "fan": "confirmed"} or results == {"dut_power": "unconfirmed"}
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().output("dut_power").state == "sent"
    rig.io.set(rig.session("B"), "fan", 40)                     # the next program is not held up by it


def test_a_number_that_reads_back_a_little_off(make_rig):
    rig = make_rig()
    rig.board.outputs                                           # (its firmware rounds: 40 becomes 40.8)
    take = rig.board.texts
    rig.board.texts = lambda: {**take(), "fan": "40.8" if rig.board.outputs["fan"] == 40.0 else take()["fan"]}
    assert rig.io.set(rig.session(), "fan", 40).output.value == 40.8


def test_an_output_that_takes_its_time(make_rig):
    data = described()
    data["outputs"]["fan"]["settle_ms"] = 300
    rig = make_rig(outputs=data["outputs"])
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    at = rig.clock.now
    rig.io.set(s, "fan", 40)
    assert 0.3 <= rig.clock.now - at < 0.4


def test_an_output_set_by_hand_on_the_boards_refusal(rig):
    s = rig.session()
    rig.io.set(s, "fan", 50)
    rig.board.refuses["FAN 60"] = "fan is blocked"
    with pytest.raises(ExchangeFailed, match="fan.*the board said: fan is blocked"):
        rig.io.set(s, "fan", 60)
    rig.pass_time(3)
    assert rig.io.view().controller == s and rig.board.outputs["fan"] == 50.0       # nothing else happened


def test_what_is_asked_for_must_be_possible(rig):
    s = rig.session()
    for call, words in [(lambda: rig.io.set(s, "fan", 101), "fan.*0 to 100"), (lambda: rig.io.set(s, "fam", 1), "fam.*fan"),
                        (lambda: rig.io.set(s, "t_board", 1), "t_board.*only be read"),
                        (lambda: rig.io.run(s, "mov", {}), "mov.*move"), (lambda: rig.io.read(s, "x"), "x"),
                        (lambda: rig.io.run(s, "move", {}), "steps")]:
        with pytest.raises(ValueError, match=words):
            call()
    assert rig.board.received == []


# ---- reading ---------------------------------------------------------------------------------------------------
def test_a_value_that_stopped_coming(make_rig):
    rig = make_rig(outputs=None, actions=None, identify=None, keepalive=None, reads=[{"reply": "T={t_board} LID={lid}"}])
    s = rig.session()
    assert rig.io.read(s, "t_board").value == 55.0
    rig.pass_time(3)
    assert rig.io.view().inputs[0].value == 55.0
    rig.board.prints = []
    rig.pass_time(6)
    assert rig.io.view().inputs[0].fault == "stale" and rig.io.read(s, "t_board").fault == "stale"


def test_a_board_that_is_not_there(make_rig):
    rig = make_rig()
    rig.board.unplug()
    s = rig.session()
    with pytest.raises(ExchangeFailed, match="connection|connect"):
        rig.io.read(s, "fan")
    rig.board.plug_in()
    assert rig.io.read(s, "fan").value == 100.0                 # asked again, it tries again


def test_the_connection_is_closed_when_nobody_needs_it(rig):
    s = rig.session()
    rig.io.read(s, "fan")
    rig.io.end_session(s, clean=True)
    rig.pass_time(29)
    assert rig.io.view().contact == "open"
    rig.pass_time(2)
    assert rig.io.view().contact == "closed"
    n = len(rig.board.received)
    rig.pass_time(60)
    assert len(rig.board.received) == n


def test_it_stays_open_while_something_is_on(rig):
    s = rig.session()
    rig.io.acknowledge(s, rig.io.set(s, "dut_power", "on").serial)
    rig.io.end_session(s, clean=True)
    rig.pass_time(120)
    assert rig.io.view().contact == "open" and rig.board.outputs["dut_power"] == "on"
    assert rig.io.away() and not rig.io.free()


def test_a_board_whose_sign_of_life_is_any_message(make_rig):
    rig = make_rig(keepalive="any", poll_s=60)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(30)
    assert rig.board.outputs["dut_power"] == "on" and rig.io.view().controller == s


# ---- its own thread --------------------------------------------------------------------------------------------
def test_eight_threads_at_once(threaded):
    io, board = threaded()
    s = io.open_session("script")
    wrong: list = []

    def work(n: int) -> None:
        for k in range(10):
            asked = 10 * n + k
            got = io.set(s, "fan", asked) if n % 2 else io.read(s, "t_board")
            if n % 2 and got.output.asked != asked or not n % 2 and got.value != 55.0:
                wrong.append((n, k, got))
    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert wrong == [] and board.received.count("ID?") == 1


def test_closing_does_not_wait_for_a_silent_board(threaded):
    io, board = threaded()
    board.silent = True
    s = io.open_session("script")
    t = threading.Thread(target=lambda: pytest.raises(DsoError, io.read, s, "fan"))
    t.start()
    t.join(0.3)
    assert t.is_alive()
    started = threading.Event()
    closer = threading.Thread(target=lambda: (started.set(), io.close()))
    closer.start()
    closer.join(2.0)
    assert not closer.is_alive()
    t.join(2.0)
    assert not t.is_alive()


def test_a_board_that_only_has_a_sign_of_life(make_rig):
    rig = make_rig(timer=True, keepalive=KEEPALIVE)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.pass_time(20)
    assert rig.board.outputs["dut_power"] == "on"
    sent = rig.board.received.count("ALIVE 2000")
    assert 38 <= sent <= 45                                     # four in every 2 s


def test_its_thread_begins_once_everything_is_there(threaded, monkeypatch, caplog):
    start = threading.Thread.start

    def started_and_running(thread):
        start(thread)
        time.sleep(0.05)
    monkeypatch.setattr(threading.Thread, "start", started_and_running)
    threaded()
    assert "failed" not in caplog.text
