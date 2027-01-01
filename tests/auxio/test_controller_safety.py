"""The controller of an I/O board: Safe State, lost contact, restarts, and what it says about them."""
from __future__ import annotations

import re
import threading
import time

import pytest

from metrideck.auxio.contact import steady
from metrideck.auxio.sim import SimBoard
from metrideck.errors import (ControlDenied, ControlEnded, DsoError, Interrupted, SafeStateLatched, StaleDecision,
                              VerificationFailed)

from .rig import KEEPALIVE, described, profile



def test_safe_state_is_locked_until_rearm(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    stop = rig.io.safe_state("somebody")
    assert [(r.channel, r.outcome) for r in stop.results] == [("dut_power", "confirmed"), ("fan", "confirmed")]
    with pytest.raises(SafeStateLatched) as e:
        rig.io.set(s, "dut_power", "on")
    rig.io.rearm(s, e.value.revision)
    rig.io.set(s, "dut_power", "on")


def test_what_was_decided_before_a_safe_state_is_refused_after_it(rig):
    s, before = rig.session(), rig.clock()
    rig.clock.sleep(0.1)
    rig.io.rearm(s, rig.io.safe_state("x").revision)
    with pytest.raises(StaleDecision):
        rig.io.set(s, "dut_power", "on", decided_at=before)


@pytest.mark.parametrize("clean", [True, False])
def test_what_was_decided_while_another_program_was_in_control_is_refused(rig, clean):
    a, b = rig.session("A"), rig.session("B")
    rig.io.set(a, "dut_power", "on")
    before = rig.clock()
    rig.clock.sleep(0.1)
    rig.io.end_session(a, clean=clean)
    with pytest.raises(StaleDecision):
        rig.io.set(b, "fan", 40, decided_at=before)
    rig.io.set(b, "fan", 40)


def test_nobody_gets_control_before_the_last_program_has_been_cleaned_up_after(rig):
    a, b = rig.session("A"), rig.session("B")
    rig.io.set(a, "dut_power", "on")
    rig.io._access.end(rig.io._access.sessions[a])              # its end has been heard of, and not begun
    with pytest.raises(ControlDenied, match="controlled by A"):
        rig.io.set(b, "fan", 40)
    assert rig.board.outputs == {"dut_power": "on", "fan": 100.0}


def test_the_note_is_on_disk_before_anything_leaves_safe(rig):
    seen = []
    rig.board.before = lambda n, line: seen.append((line, bool(rig.saved and rig.saved[-1][0])))
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "dut_power", "off")
    assert ("K1 1", True) in seen
    assert rig.saved[-1] == ([], None)


def test_no_note_no_switching_on_but_always_safe(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "dut_power", "off")
    rig.disk_full = True
    with pytest.raises(DsoError, match="disk"):
        rig.io.set(s, "dut_power", "on")
    assert rig.board.received.count("K1 1") == 1
    assert rig.io.safe_state("x").results[0].outcome == "confirmed"


def test_a_note_from_before_a_restart_makes_the_board_safe_first(rig):
    rig.io.set(rig.session(), "dut_power", "on")
    again = rig.restart_of_the_service()                       # the board still has power, nothing was cleaned up
    again.pass_time(1)
    assert again.board.outputs["dut_power"] == "off" and not again.io.away()


def test_a_short_loss_of_contact_is_nothing(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.unplug()
    rig.pass_time(1.0)
    rig.board.plug_in()
    rig.pass_time(2)
    assert (rig.board.outputs["dut_power"], rig.io.view().controller) == ("on", s)


@pytest.mark.parametrize("timer, words", [(True, "should have gone safe by itself at .*not confirmed"),
                                          (False, "No contact.*may still be on: dut_power")])
def test_a_long_loss_of_contact(make_rig, timer, words):
    rig = make_rig(timer=timer, keepalive=KEEPALIVE if timer else None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.unplug()
    rig.pass_time(5)
    v = rig.io.view()
    assert v.contact == "lost" and v.output("dut_power").state == "unknown" and re.search(words, v.note)
    assert rig.board.outputs["dut_power"] == ("off" if timer else "on")
    rig.board.plug_in()
    rig.pass_time(31)
    assert rig.board.outputs["dut_power"] == "off" and rig.io.view().output("dut_power").state == "safe"
    with pytest.raises(ControlEnded, match="contact"):
        rig.io.set(s, "dut_power", "on")


def test_another_board_on_the_same_port_gets_nothing(rig):
    rig.io.set(rig.session(), "dut_power", "on")
    other = SimBoard(profile(identify={"send": "ID?", "reply": "other"}), clock=rig.clock)
    rig.board.unplug()
    rig.swap_board(other)
    rig.pass_time(60)
    assert set(other.received) == {"ID?"} and rig.io.away()
    assert "other" in rig.io.view().last_error.why


def test_the_pc_slept_for_an_hour(make_rig):
    rig = make_rig(timer=False, keepalive=None)
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.clock.sleep(3600)                                       # nothing ran meanwhile, not even run_due()
    rig.pass_time(1)
    assert rig.board.outputs["dut_power"] == "off"
    with pytest.raises(ControlEnded):
        rig.io.set(s, "dut_power", "on")


def test_a_tight_loop_does_not_hold_up_the_sign_of_life(rig):
    rig.board.delay = 0.05
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    for n in range(200):
        rig.io.set(s, "fan", 40 + n % 2)
    assert [h[2] for h in rig.board.history if h[1] == "dut_power"] == ["on"]    # the board's timer never ran out


def test_an_output_that_does_not_stay_safe(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "dut_power", "off")
    rig.board.stuck["dut_power"] = "on"                          # whatever it is told
    rig.pass_time(29)
    before = rig.board.received.count("K1 0")
    rig.pass_time(10)
    assert 10 <= rig.board.received.count("K1 0") - before <= 20
    assert "dut_power does not stay at off: it reads on." in rig.io.view().note


def test_errors_are_counted_not_repeated(rig, caplog):
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.unplug()
    rig.pass_time(300)
    entries = rig.io.errors()
    assert len(entries) <= 3 and entries[-1].count > 5
    assert len([r for r in caplog.records if r.name.startswith("metrideck.auxio")]) < 10


# ---- outputs that are not what they should be --------------------------------------------------------------------
def test_a_board_that_restarted_by_itself(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.board.restart(silent=0.3)                               # shorter than a loss of contact
    rig.pass_time(3)
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0}
    with pytest.raises(ControlEnded, match="dut_power reads off although it was set to on"):
        rig.io.set(s, "fan", 40)
    rig.io.set(rig.session("again"), "fan", 40)


def test_one_wrong_reply_changes_nothing(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.faults["STATUS?"] = "wrong_reply"
    rig.pass_time(3)
    assert (rig.board.outputs["dut_power"], rig.io.view().controller) == ("on", s)
    assert [h[2] for h in rig.board.history] == ["on"]


def test_an_output_that_can_no_longer_be_read(make_rig):
    rig = make_rig()
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.refuses["STATUS?"] = "sensor bus is stuck"        # it answers, but does not say what its outputs do
    rig.pass_time(5)
    assert rig.board.outputs["dut_power"] == "off"
    with pytest.raises(ControlEnded, match="cannot be read"):
        rig.io.set(s, "dut_power", "on")
    v = rig.io.view()
    assert v.output("dut_power").state != "safe" and rig.io.away()      # sent, but nobody has confirmed it


def test_a_safe_value_that_did_not_take_is_sent_again(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.faults["K1 0"] = "ignored"
    n = len(rig.board.received)
    assert rig.io.set(s, "dut_power", "off").output.state == "safe"
    assert (rig.board.outputs["dut_power"], rig.board.received[n:].count("K1 0")) == ("off", 2)


# ---- Safe State --------------------------------------------------------------------------------------------------
def test_anybody_may_and_the_program_is_told(rig):
    s = rig.session("script")
    rig.io.set(s, "dut_power", "on")
    stop = rig.io.safe_state("Pat")
    v = rig.io.view()
    assert (v.latched, v.stop_revision, v.controller) == (True, stop.revision, None) and "Pat" in v.note
    assert (v.lock.by, v.lock.at) == (stop.by, stop.at)
    rig.io.rearm(rig.session("Pat"), stop.revision)             # somebody else enables it again
    assert rig.io.view().lock is None
    with pytest.raises(ControlEnded, match="Safe State by Pat"):
        rig.io.set(s, "dut_power", "on")


def test_only_the_safe_state_that_was_seen_is_lifted(rig):
    first = rig.io.safe_state("A")
    rig.io.safe_state("B")
    with pytest.raises(StaleDecision):
        rig.io.rearm(rig.session(), first.revision)
    assert rig.io.view().latched


def test_the_lock_survives_a_restart_of_the_service(rig):
    stop = rig.io.safe_state("A")
    again = rig.restart_of_the_service()
    s = again.session()
    with pytest.raises(SafeStateLatched) as e:
        again.io.set(s, "dut_power", "on")
    assert e.value.revision == stop.revision
    again.io.rearm(s, stop.revision)
    again.io.set(s, "dut_power", "on")
    assert again.saved[-1][1] is None


def test_a_lock_that_cannot_be_written_is_said(rig):
    rig.disk_full = True
    stop = rig.io.safe_state("A")
    assert "disk" in stop.record_error and {r.outcome for r in stop.results} == {"confirmed"}


def test_the_one_line_that_makes_everything_safe(make_rig):
    rig = make_rig(safe={"send": "SAFE", "reply": "OK"})
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    n = len(rig.board.received)
    rig.io.safe_state("x")
    assert "SAFE" in rig.board.received[n:] and not {"K1 0", "FAN 100"} & set(rig.board.received[n:])
    rig.io.rearm(s, rig.io.view().stop_revision)
    rig.io.set(s, "dut_power", "on")
    rig.board.faults["SAFE"] = "ignored"
    n = len(rig.board.received)
    assert {r.outcome for r in rig.io.safe_state("x").results} == {"confirmed"}
    assert [line for line in rig.board.received[n:] if line in ("SAFE", "K1 0", "FAN 100")] == ["SAFE", "K1 0"]


def test_one_output_that_fails_does_not_hold_up_the_others(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    rig.board.refuses["K1 0"] = "relay driver failed"
    results = {r.channel: r for r in rig.io.safe_state("x").results}
    assert results["dut_power"].outcome == "failed" and "relay driver failed" in results["dut_power"].detail
    assert results["fan"].outcome == "confirmed" and rig.board.outputs["fan"] == 100.0
    assert rig.io.away()


def test_without_contact_it_is_said_at_once_and_done_later(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.board.unplug()
    rig.pass_time(3)
    at = rig.clock.now
    stop = rig.io.safe_state("x")
    assert rig.clock.now == at and {r.outcome for r in stop.results} == {"failed"}
    assert "no contact" in stop.results[0].detail.lower()
    rig.board.plug_in()
    rig.board.outputs["dut_power"] = "on"
    rig.pass_time(31)
    assert rig.board.outputs["dut_power"] == "off" and not rig.io.away() and rig.io.view().latched


def test_a_safe_state_comes_next(threaded):
    """Asked for while a `set` waits for its answer: it does not wait for the rest of that, and what is queued is
    refused."""
    io, board = threaded(timeout_s=4)                           # (its reply timeout: 0.5 s)
    s = io.open_session("script")
    io.set(s, "dut_power", "on")
    waiting, outcomes = threading.Event(), []

    def slow(_n: int, line: str) -> None:
        if line == "FAN 1":
            waiting.set()
    board.before = slow
    board.faults["FAN 1"] = "lost_reply"

    def try_to(value: float) -> None:
        try:
            io.set(s, "fan", value)
            outcomes.append("done")
        except (SafeStateLatched, ControlEnded, Interrupted) as exc:
            outcomes.append(type(exc).__name__)
    threads = [threading.Thread(target=try_to, args=(value,)) for value in (1, 2, 3)]
    threads[0].start()
    assert waiting.wait(5)
    for t in threads[1:]:
        t.start()
    time.sleep(0.05)
    at = time.perf_counter()
    stop = io.safe_state("x")
    took = time.perf_counter() - at
    for t in threads:
        t.join(5)
    assert {r.outcome for r in stop.results} == {"confirmed"} and took < 1.5
    assert outcomes.count("done") == 0 and len(outcomes) == 3
    assert not {"FAN 2", "FAN 3"} & set(board.received)


def test_relays_wait_for_the_power_but_not_for_long(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "fan", 40)
    at, n = rig.clock.now, len(rig.board.history)
    rig.io.safe_state("x", power_off=lambda: False)
    changes = {name: when - at for when, name, _value in rig.board.history[n:]}
    assert changes["fan"] < 0.1 and changes["dut_power"] == pytest.approx(2.0, abs=0.1)     # its timer did not run out


def test_relays_follow_as_soon_as_the_power_is_off(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    at = rig.clock.now
    rig.io.safe_state("x", power_off=lambda: rig.clock.now - at > 0.5)
    assert rig.board.history[-1][0] - at == pytest.approx(0.5, abs=0.1)


# ---- contact -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value, pauses", [("on", [2, 2, 2, 2]), ("off", [2, 5, 10, 30])])
def test_how_often_it_tries_again(rig, value, pauses):
    """Often while an output may be away from its safe value, and with longer and longer pauses otherwise."""
    rig.io.set(rig.session(), "dut_power", value)
    tries = []
    connect = rig.board.connect
    rig.board.unplug()
    at = rig.clock.now

    def counted():
        tries.append(rig.clock.now - at)
        return connect()
    rig.board.connect = counted
    rig.pass_time(120)
    early, late = [t for t in tries if t < 2], [t for t in tries if t >= 2]
    gaps = [b - a for a, b in zip(late, late[1:])]
    assert 6 <= len(early) <= 11
    assert [round(g) for g in gaps[:4]] == pauses and round(gaps[-1]) == pauses[-1]


def test_nobody_needs_it_any_more(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    rig.io.set(s, "dut_power", "off")
    rig.io.end_session(s, clean=True)
    rig.board.unplug()
    rig.pass_time(10)
    assert rig.io.view().contact == "closed" and not rig.io.away()


def test_only_looking_at_a_board_that_goes_away(rig):
    rig.board.outputs["dut_power"] = "on"
    s = rig.session()
    rig.io.read(s, "fan")
    rig.board.unplug()
    rig.pass_time(5)
    assert rig.io.view().contact == "lost"
    rig.board.plug_in()
    rig.pass_time(31)
    assert rig.io.read(s, "fan").value == 100.0 and rig.board.outputs["dut_power"] == "on"


# ---- the timer of its firmware -------------------------------------------------------------------------------------
def test_whether_its_timer_works(make_rig):
    for timer, reads in [(True, "off"), (False, "on")]:
        rig = make_rig(timer=timer)
        s = rig.session()
        rig.io.set(s, "dut_power", "on")
        n, at = len(rig.board.received), rig.clock.now
        readings = rig.io.check_timer(s, 4.0)
        assert readings["dut_power"].value == reads
        assert rig.board.received[n] == "STATUS?" and rig.clock.now - at >= 4.0      # nothing at all before that
        assert rig.board.outputs["dut_power"] == "off" and not rig.io.away()
        rig.io.set(s, "dut_power", "on")                                            # it is still in control


def test_a_safe_state_cuts_the_silence_short(threaded):
    io, board = threaded(timer=False)
    s = io.open_session("script")
    io.set(s, "dut_power", "on")
    t = threading.Thread(target=lambda: pytest.raises(DsoError, io.check_timer, s, 20.0))
    t.start()
    time.sleep(0.2)
    at = time.perf_counter()
    io.safe_state("x")
    assert time.perf_counter() - at < 1.0 and board.outputs["dut_power"] == "off"
    t.join(2)
    assert not t.is_alive()


# ---- the end of the service ----------------------------------------------------------------------------------------
def test_the_service_stops(rig):
    a = rig.session("A", keep_outputs_on=True)
    rig.io.acknowledge(a, rig.io.set(a, "dut_power", "on").serial)
    rig.io.end_session(a, clean=True)                           # left on on purpose
    results = rig.io.make_safe_and_close("the service is stopping")
    assert rig.board.outputs["dut_power"] == "off" and rig.saved[-1][0] == []
    assert ("dut_power", "confirmed") in [(r.channel, r.outcome) for r in results]
    with pytest.raises(DsoError, match="closed"):
        rig.io.set(a, "dut_power", "on")


def test_the_service_stops_without_contact(rig):
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.unplug()
    rig.pass_time(3)
    results = rig.io.make_safe_and_close("the service is stopping")
    assert results[0].outcome == "failed" and rig.saved[-1][0][0]["outputs"] == ["dut_power"]


def test_an_error_that_ends_is_logged_with_its_count(rig, caplog):
    caplog.set_level("INFO")
    rig.io.set(rig.session(), "dut_power", "on")
    rig.board.unplug()
    rig.pass_time(20)
    rig.board.plug_in()
    rig.pass_time(31)
    assert re.search(r"\d+ times since \d\d:\d\d:\d\d", caplog.text)
    e = rig.io.view().last_error
    assert e is not None and rig.io.view().error_count >= e.count > 1


def test_every_kind_of_error_is_kept(rig):
    s = rig.session()
    rig.io.set(s, "fan", 50)
    rig.board.refuses["FAN 60"] = "fan is blocked"
    with pytest.raises(DsoError):
        rig.io.set(s, "fan", 60)
    e = rig.io.errors()[-1]
    assert (e.channel, e.wanted, e.sent, e.received, e.count) == ("fan", "fan = 60", "FAN 60", "ERR fan is blocked", 1)
    assert e.why == "the board said: fan is blocked" and abs(e.at - time.time()) < 60
    for n in range(150):
        rig.board.refuses[f"FAN {n % 7}"] = f"reason {n}"
        with pytest.raises(DsoError):
            rig.io.set(s, "fan", n % 7)
    assert len(rig.io.errors()) == 100 and "reason 149" in rig.io.errors()[-1].why


# ---- found while reading the code again ----------------------------------------------------------------------------
def test_an_output_that_says_something_else_each_time(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "on")
    take, asked = rig.board.texts, []
    rig.board.before = lambda _n, line: asked.append(line) if line == "STATUS?" else None
    rig.board.texts = lambda: {**take(), "dut_power": str(len(asked) % 2)}
    at = rig.clock.now
    assert rig.io.safe_state("x").results[0].outcome == "failed" and rig.clock.now - at < 2


@pytest.mark.parametrize("change", [lambda io, s: io.set(s, "dut_power", "on"), lambda io, s: io.run(s, "move", {"steps": 9})])
def test_a_safe_state_in_the_very_last_moment(rig, change):
    s = rig.session()
    rig.io.set(s, "fan", 50)
    between, calls = rig.io._between, []

    def and_then_somebody_presses_safe_state(*whom, **how):
        between(*whom, **how)
        calls.append(1)
        if len(calls) == 1:
            rig.io.safe_state("x")
    rig.io._between = and_then_somebody_presses_safe_state
    with pytest.raises(SafeStateLatched):
        change(rig.io, s)
    assert not {"K1 1", "MOVE 9"} & set(rig.board.received) and rig.board.outputs["fan"] == 100.0


def test_the_clock_goes_on_while_the_pc_sleeps():
    a, b = steady(), time.time()
    time.sleep(0.05)
    assert steady() - a == pytest.approx(time.time() - b, abs=0.03)
    if hasattr(time, "CLOCK_BOOTTIME"):
        assert abs(steady() - time.clock_gettime(time.CLOCK_BOOTTIME)) < 0.1


# ---- found by the fault list ---------------------------------------------------------------------------------------
def test_an_off_that_could_not_be_delivered_goes_out_later(rig):
    s = rig.session()
    rig.io.acknowledge(s, rig.io.set(s, "dut_power", "on").serial)
    rig.board.unplug(1.0)
    for _ in range(2):                                          # (the second time it knows that the connection is gone)
        with pytest.raises(DsoError):
            rig.io.read(s, "fan")
    with pytest.raises(DsoError):
        rig.io.set(s, "dut_power", "off")
    rig.io.end_session(s, clean=True)
    rig.pass_time(3)
    assert rig.board.outputs["dut_power"] == "off" and not rig.io.away()


def test_without_a_reply_one_reading_is_not_enough(rig):
    s = rig.session()
    rig.io.set(s, "dut_power", "off")
    rig.board.faults.update({"K1 1": "lost_command", "STATUS?": "wrong_reply"})     # it says on, and is off
    with pytest.raises(VerificationFailed, match="still reads off"):
        rig.io.set(s, "dut_power", "on")


# ---- the service stops, for good --------------------------------------------------------------------------------
@pytest.mark.parametrize("change", [lambda io, s: io.set(s, "dut_power", "on"), lambda io, s: io.run(s, "move", {"steps": 5}),
                                    lambda io, s: io.set(s, "fan", 40)])
def test_once_the_board_is_made_safe_for_good_no_other_program_changes_anything(rig, change):
    first, second = rig.session("first"), rig.session("second")
    rig.io.set(first, "dut_power", "on")
    really_close, refused = rig.io.close, []

    def another_one_comes_in_between() -> bool:
        try:
            change(rig.io, second)
        except DsoError as exc:
            refused.append(str(exc))
        return really_close()
    rig.io.close = another_one_comes_in_between
    rig.io.make_safe_and_close("the MetriDeck service is stopping")
    assert rig.board.outputs == {"dut_power": "off", "fan": 100.0} and "MOVE 5" not in rig.board.received
    assert len(refused) == 1 and "the MetriDeck service is stopping" in refused[0]


def test_a_safe_state_says_what_was_read(make_rig):
    """Within its `tolerance` that is safe, but it need not be the safe value itself."""
    outputs = described()["outputs"]
    outputs["fan"]["tolerance"] = 20
    rig = make_rig(outputs=outputs)
    s = rig.session()
    rig.io.set(s, "fan", 40)
    rig.board.stuck["fan"] = 85.0
    said = {r.channel: (r.outcome, r.detail) for r in rig.io.safe_state("somebody").results}
    assert said == {"dut_power": ("confirmed", "reads off"), "fan": ("confirmed", "reads 85, safe is 100")}
