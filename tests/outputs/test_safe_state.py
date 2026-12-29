"""Safe State and the deliberate rearm after it: done once, on record as it is in memory, and nothing goes on in
between."""
from __future__ import annotations

import threading
import time
from concurrent.futures import CancelledError

import pytest

from metrideck.errors import DsoError, SafeStateLatched, StaleDecision
from metrideck.outputs.engine import Auth
from metrideck.outputs.wire import checked_stop_from

from .rig import ON1, Gate, Hold, caught, in_thread, rearmed


# ---- it is done, and done once --------------------------------------------------------------------------------------
def test_a_safe_state_asked_for_again_after_its_session_ended_is_not_done_again(bench):
    a, b = bench.session("A"), bench.session("B")
    first = bench.engine.request_safe_state(a, request_id="same").result(10)
    bench.engine.end_session(a, clean=False)
    bench.engine.rearm(b, first.revision)
    bench.engine.acknowledge_off(b, "CH3")
    bench.on(b)
    again = bench.engine.request_safe_state(a, request_id="same").result(10)
    assert again.duplicate and again.revision == first.revision
    assert bench.engine.view().stop_revision == first.revision
    assert bench.sim.is_on("CH1")


def test_a_safe_state_asked_for_first_after_its_session_ended_is_not_done_twice(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.engine.end_session(a, clean=False)
    first = bench.engine.request_safe_state(a, request_id="late").result(10)
    bench.engine.rearm(b, first.revision)
    bench.engine.acknowledge_off(b, "CH3")
    bench.on(b)
    again = bench.engine.request_safe_state(a, request_id="late").result(10)
    assert again.duplicate and again.revision == first.revision
    assert bench.sim.is_on("CH1")


def test_a_safe_state_cannot_be_cancelled(bench):
    a = bench.session("A")
    bench.on(a)
    with Hold(bench):
        f = bench.engine.request_safe_state(a)
        assert f.cancel() is False
    f.result(10)
    assert bench.engine.view().pending_stops == 0
    assert not bench.sim.is_on("CH1")


def test_an_off_cannot_be_cancelled(bench):
    a = bench.session("A")
    bench.on(a)
    with Hold(bench):
        f = bench.engine.submit_apply(a, None, "CH1", on=False)
        assert f.cancel() is False
    f.result(10)
    assert not bench.sim.is_on("CH1")


def test_an_off_whose_settings_were_refused_cannot_be_cancelled_and_its_retry_says_why(bench):
    a = bench.session("A")
    bench.on(a)
    with Hold(bench):
        f = bench.engine.submit_apply(a, None, "CH1", on=False, volts=-1, op_id="bad")
        assert f.cancel() is False
    assert isinstance(caught(lambda: f.result(10)), ValueError)
    assert not bench.sim.is_on("CH1")
    again = caught(lambda: bench.off(a, volts=-1, op_id="bad"))
    assert isinstance(again, ValueError) and not isinstance(again, CancelledError)


def test_a_safe_state_after_a_restart_does_not_reuse_an_old_revision(bench):
    a = bench.session("A")
    first = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3", generation=bench.generation("CH3"))
    bench.engine.rearm(a, first.revision)
    with bench.restarted(**bench.dies()) as engine:
        assert not engine.view().latched
        b = engine.open_session("B", pid=2)
        assert engine.safe_state(b).revision > first.revision
        assert isinstance(caught(lambda: engine.rearm(b, first.revision)), StaleDecision)


# ---- the latch is on record -----------------------------------------------------------------------------------------
def _done(latch) -> bool:
    """A Safe State that is over, and not rearmed yet."""
    return bool(latch) and not latch["pending"] and latch.get("latched") is not False


def test_safe_state_is_recorded_at_once_and_its_end_too(bench):
    stop = bench.engine.safe_state(bench.session("panel"))
    first, last = bench.latches[0], bench.latches[-1]
    assert first["pending"] and first["revision"] == stop.revision
    assert last == {**last, "pending": False, "revision": stop.revision, "by": "panel"}


def test_a_restarted_service_keeps_the_latch_until_rearmed(bench):
    stop = bench.engine.safe_state(bench.session("panel"))
    bench.engine.close()
    with bench.restarted(latch=bench.latches[-1], on_state=bench.record) as engine:
        b = engine.open_session("B")
        view = engine.view()
        assert view.latched and view.stop_revision == stop.revision and "restarted" in view.last_stop.by
        with pytest.raises(SafeStateLatched):
            engine.apply(b, engine.auth(b), "CH1", on=True)
        engine.rearm(b, view.stop_revision)
        assert bench.latches[-1] == {"revision": stop.revision, "pending": False, "latched": False}
        engine.apply(b, engine.auth(b), "CH1", on=True)
        assert bench.sim.is_on("CH1")


def test_a_safe_state_that_had_not_finished_is_done_again_after_a_restart(bench):
    bench.on(bench.session("A"))
    left = bench.dies()                         # with a Safe State only just admitted
    with bench.restarted(expected_identity=left["expected_identity"],
                         latch={"revision": 1, "pending": True, "by": "panel"}) as engine:
        engine.status(engine.open_session("probe"))
        view = engine.view()
        assert not bench.sim.is_on("CH1") and view.latched and view.stop_revision == 1
        assert view.last_stop.results[0].outcome == "confirmed"


def test_an_older_latch_write_never_lands_after_the_rearm_that_followed_it(bench):
    a, b = bench.session("A"), bench.session("B")
    gate = Gate(bench, lambda _records, latch: _done(latch)).held(lambda: bench.engine.safe_state(a))
    revision = bench.engine.view().stop_revision
    t, out = in_thread(lambda: bench.engine.rearm(b, revision))
    t.join(0.3)
    gate.let_go()
    t.join(5)
    assert not isinstance(out[0], Exception)
    assert gate.latches[-1] == {"revision": revision, "pending": False, "latched": False}


def test_a_safe_state_is_reported_once_what_must_still_be_confirmed_is_on_record(bench):
    a = bench.session("A")
    bench.on(a, "CH3")

    def unconfirmed(records) -> bool:
        return any(r["channel"] == "CH3" and r["needs_off"] for r in records)
    gate = Gate(bench, lambda records, _latch: unconfirmed(records)).held(lambda: bench.engine.safe_state(a))
    gate.thread.join(0.3)
    assert gate.thread.is_alive(), "the Safe State was reported before its record was written"
    assert not isinstance(gate.let_go(), Exception)
    written = [records for records, latch in zip(gate.records, gate.latches) if _done(latch)]
    assert written and all(unconfirmed(records) for records in written)     # in one write with the latch


def test_a_safe_state_whose_record_could_not_be_written_says_so(bench):
    a = bench.session("A")

    def full(_records, _latch):
        raise OSError("disk full")
    bench.engine._on_state = full
    stop = bench.engine.safe_state(a)
    assert not stop.failed                              # everything went off all the same
    assert "disk full" in stop.record_error
    assert "disk full" in bench.engine.view().error


def test_while_nothing_can_be_recorded_an_off_still_goes_out_and_the_view_says_why(bench):
    a = bench.session("A")
    bench.on(a)

    def full(_records, _latch):
        raise OSError("disk full")
    bench.engine._on_state = full
    bench.off(a)
    assert not bench.sim.is_on("CH1")
    assert "disk full" in bench.engine.view().error
    bench.engine._on_state = bench.record
    bench.engine.status(a)
    assert not bench.engine.view().error


# ---- a rearm opens, and authorizes, only once it is written ---------------------------------------------------------
@pytest.fixture
def stopped(bench):
    """A Safe State is latched: `bench.stop`, and nothing else is in the way."""
    a = bench.session("A")
    bench.stop = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3")
    return bench


def _rearming(b) -> Gate:
    """A rearm that is just being written down."""
    a = b.session("A")
    return Gate(b, rearmed).held(lambda: b.engine.rearm(a, b.stop.revision))


def test_a_rearm_shows_latched_and_admits_nothing_until_it_is_written(stopped):
    b = stopped.session("B")
    gate = _rearming(stopped)
    looked, view = in_thread(stopped.engine.view)
    looked.join(1)
    assert view and view[0].latched                     # nobody waits for the rearm's write either
    refused = caught(lambda: stopped.engine.submit_apply(b, stopped.auth(b), "CH1", on=True))
    assert not isinstance(gate.let_go(), Exception)
    assert isinstance(refused, Exception)
    assert not stopped.engine.view().latched


def test_a_rearm_that_cannot_be_written_stays_latched(stopped):
    b = stopped.session("B")
    gate = _rearming(stopped)
    gate.fails = OSError("disk full")
    on = caught(lambda: stopped.engine.submit_apply(b, stopped.auth(b), "CH1", on=True))
    out = gate.let_go()
    assert isinstance(out, DsoError) and "could not record" in str(out) and "disk full" in str(out)
    assert isinstance(on if isinstance(on, Exception) else caught(lambda: on.result(10)), Exception)
    assert stopped.writes(ON1) == 0
    assert stopped.engine.view().latched


def test_a_safe_state_while_a_rearm_is_written_comes_after_the_rearm(stopped):
    """The rearm was decided before its record went out, so it is not a rearm that lost: the Safe State after
    it latches again, and says so if its own record cannot be written."""
    a, engine = stopped.session("A"), stopped.engine
    inside, go = threading.Event(), threading.Event()

    def writer(records, latch):
        if not rearmed(records, latch):
            raise OSError("the new stop's record failed")
        inside.set()
        go.wait(5)
    engine._on_state = writer
    t, out = in_thread(lambda: engine.rearm(a, stopped.stop.revision))
    assert inside.wait(5)
    t2, out2 = in_thread(lambda: engine.safe_state(a))
    go.set()
    t.join(5)
    t2.join(5)
    assert not isinstance(out[0], Exception), out[0]       # it won: decided before the Safe State came
    assert out2[0].revision == stopped.stop.revision + 1 and out2[0].record_error
    assert engine.view().latched


def test_what_is_decided_on_a_latched_view_while_the_rearm_is_written_is_refused_after_it(stopped):
    b = stopped.session("B")
    gate = _rearming(stopped)
    seen = stopped.engine.view()
    assert seen.latched
    on_what_is_shown, on_its_epoch, decided_at = stopped.auth(b), Auth(b, seen.epoch), time.perf_counter()
    assert not isinstance(gate.let_go(), Exception)
    in_transit = stopped.engine.auth(b, decided_at=decided_at)      # decided then, and arrives only now
    for auth, ch in ((on_what_is_shown, "CH1"), (on_its_epoch, "CH2"), (in_transit, "CH1")):
        assert isinstance(caught(lambda: stopped.engine.apply(b, auth, ch, on=True)), StaleDecision)
        assert not stopped.sim.is_on(ch)


def test_the_rearms_own_authorization_is_the_one_that_works(stopped):
    a = stopped.session("A")
    auth = stopped.engine.rearm(a, stopped.stop.revision)
    assert auth.epoch == stopped.engine.view().epoch
    stopped.engine.apply(a, auth, "CH1", on=True)
    assert stopped.sim.is_on("CH1")


@pytest.mark.parametrize("disk", ["works", "is full after it"])
def test_a_rearm_whose_session_ended_while_it_was_written_is_on_record_as_it_is_in_memory(bench, disk):
    """It was decided before the session ended, and written down: it holds, and nothing needs writing again."""
    a = bench.session("A")
    stop = bench.engine.safe_state(a)
    gate = Gate(bench, rearmed).held(lambda: bench.engine.rearm(a, stop.revision))
    t, _ = in_thread(lambda: bench.engine.end_session(a, clean=False))
    time.sleep(0.05)
    if disk != "works":
        gate.full = OSError("repair failed")
    gate.let_go()
    t.join(5)
    assert not bench.engine._rearm_unwritten
    with bench.restarted(gate.records[-1], latch=gate.latches[-1]) as engine:
        assert bench.engine.view().latched == engine.view().latched


def test_a_second_rearm_changes_nothing_for_the_program_that_goes_on(stopped):
    """Two people click Enable again. What the first one switched on by then is not latched, not even for a moment, and
    a disk that is full does not latch it again."""
    a, b, engine = stopped.session("A"), stopped.session("B"), stopped.engine
    engine.apply(a, engine.rearm(a, stopped.stop.revision), "CH1", on=True)
    seen, decided = [], engine.auth(a)
    engine.add_listener(lambda view: seen.append(view.latched))

    def full(_records, _latch):
        seen.append(engine.view().latched)
        raise OSError("disk full")
    engine._on_state = full
    auth = engine.rearm(b, stopped.stop.revision)
    view = engine.view()
    assert not view.latched and True not in seen and auth.epoch == view.epoch
    assert stopped.sim.is_on("CH1") and view.controller == a and view.output("CH1").state == "on"
    engine._on_state = lambda _records, _latch: None
    engine.apply(a, decided, "CH1", volts=4)                # what it had decided still counts


# ---- an answer that proves nothing confirms nothing -----------------------------------------------------------------
def test_an_incomplete_safe_state_answer_confirms_nothing():
    stop = checked_stop_from({"revision": 1, "results": [], "by": "x", "at": 0.0}, ["CH1", "CH2"])
    assert [(r.channel, r.outcome) for r in stop.results] == [("CH1", "failed"), ("CH2", "failed")]


@pytest.mark.parametrize("answer", [
    {"revision": 1, "results": [{}], "by": "x", "at": 0.0},
    {"revision": 1, "results": [{"channel": "CH1", "outcome": "confirmed", "detail": 42}], "by": "x", "at": 0.0},
    {"revision": "1", "results": [], "by": "x", "at": 0.0},
    {"results": [{"channel": "CH1", "outcome": "confirmed"}]},
    None, [],
])
def test_a_malformed_safe_state_answer_confirms_nothing_and_raises_nothing(answer):
    stop = checked_stop_from(answer, ["CH1"])
    assert [(r.channel, r.outcome) for r in stop.results] == [("CH1", "failed")]


def test_a_safe_state_answer_about_another_request_confirms_nothing():
    answer = {"revision": 1, "results": [{"channel": "CH1", "outcome": "confirmed"}], "by": "x", "at": 0.0,
              "request_id": "old"}
    stop = checked_stop_from(answer, ["CH1"], "new")
    assert [(r.channel, r.outcome) for r in stop.results] == [("CH1", "failed")]
    assert checked_stop_from(answer, ["CH1"], "old").results[0].outcome == "confirmed"


@pytest.mark.parametrize("at", [10 ** 400, 10 ** 5000], ids=["too big for a float", "too long to print"])
def test_a_stop_result_with_an_impossible_time_is_no_result(at):
    stop = checked_stop_from({"revision": 1, "by": "X", "at": at, "results": []}, ["CH1"])
    assert stop.revision == -1 and [r.outcome for r in stop.failed] == ["failed"]
