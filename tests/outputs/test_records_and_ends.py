"""Second review (Astra, 2026-12-20), group 3: what is on record, how a preserved() block ends, and timeouts.

- What a restarted service must know (the outputs somebody answers for, and the Safe State latch) is written in
  order, the newest last, and a result is given only once it is on record. A record that could not be written
  is said (H15, M1).
- A preserved() block that cannot restore (stale, or cut short) still switches off what it switched on (H12).
- A caller that gives up waiting never takes back an admitted OFF, and is never handed control, a block or a
  restoration it no longer waits for (H16)."""
from __future__ import annotations

import threading

import pytest

from metrideck.errors import DsoError, UncertainExecution
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled

from .test_control_and_ends import Hold, _in_thread
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


class Gate:
    """A record write that waits inside, for the records or latches `when` picks."""

    def __init__(self, when) -> None:
        self.when, self.inside, self.release, self.seen = when, threading.Event(), threading.Event(), []

    def __call__(self, record) -> None:
        if self.when(record) and not self.inside.is_set():
            self.inside.set()
            self.release.wait(5)
        self.seen.append(record)


def _completed(latch) -> bool:
    return bool(latch) and not latch["pending"] and latch.get("latched") is not False


# ---- H15: in order, the newest last ----------------------------------------------------------------------
def test_an_older_latch_write_never_lands_after_the_rearm_that_followed_it(bench):
    a, b = bench.session("A"), bench.session("B")
    gate = Gate(_completed)
    bench.engine._on_latch = gate
    t1, _ = _in_thread(lambda: bench.engine.safe_state(a))
    assert gate.inside.wait(5)
    revision = bench.engine.view().stop_revision
    t2, out = _in_thread(lambda: bench.engine.rearm(b, revision))
    t2.join(0.3)
    gate.release.set()
    t1.join(5)
    t2.join(5)
    assert not isinstance(out[0], Exception)
    assert gate.seen[-1] == {"revision": revision, "pending": False, "latched": False}


def test_the_latch_and_what_must_still_be_confirmed_are_written_together(bench):
    writes = []
    engine = OutputEngine(compiled(bench.profile), bench.sim.connect, instrument_id="two", clock=bench.clock,
                          sleep=bench.clock.sleep, on_state=lambda records, latch: writes.append((records, latch)))
    try:
        a = engine.open_session("A", pid=1)
        engine.apply(a, engine.auth(a), "CH3", on=True)
        engine.safe_state(a)
        done = [(records, latch) for records, latch in writes if _completed(latch)]
        assert done and all(any(r["channel"] == "CH3" and r["needs_off"] for r in records) for records, _ in done)
    finally:
        engine.close()


def test_a_safe_state_is_reported_once_what_must_still_be_confirmed_is_on_record(bench):
    a = bench.session("A")
    bench.on(a, "CH3")
    gate = Gate(lambda records: any(r["channel"] == "CH3" and r["needs_off"] for r in records))
    bench.engine._on_obligations = gate
    t, out = _in_thread(lambda: bench.engine.safe_state(a))
    assert gate.inside.wait(5)
    t.join(0.3)
    waited = t.is_alive()
    gate.release.set()
    t.join(5)
    assert waited, "the Safe State was reported before its record was written"
    assert not isinstance(out[0], Exception)


def test_a_safe_state_whose_record_could_not_be_written_says_so(bench):
    a = bench.session("A")

    def failing(_latch):
        raise OSError("disk full")
    bench.engine._on_latch = failing
    stop = bench.engine.safe_state(a)
    assert not stop.failed                              # everything went off all the same
    assert "disk full" in stop.record_error
    assert "disk full" in bench.engine.view().error


def test_while_nothing_can_be_recorded_an_off_still_goes_out_and_the_view_says_why(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    broken = [True]

    def records(_records):
        if broken[0]:
            raise OSError("disk full")
    bench.engine._on_obligations = records
    bench.engine.apply(a, bench.auth(a), "CH1", on=False)
    assert not bench.sim.is_on("CH1")
    assert "disk full" in bench.engine.view().error
    broken[0] = False
    bench.engine.status(a)
    assert not bench.engine.view().error


def test_rearm_does_not_keep_others_waiting_while_it_writes(bench):
    a = bench.session("A")
    stop = bench.engine.safe_state(a)
    gate = Gate(lambda latch: bool(latch) and latch.get("latched") is False)
    bench.engine._on_latch = gate
    t, out = _in_thread(lambda: bench.engine.rearm(a, stop.revision))
    assert gate.inside.wait(5)
    looked, _ = _in_thread(bench.engine.view)
    looked.join(1)
    blocked = looked.is_alive()
    still_latched = bench.engine.view().latched if not blocked else None
    gate.release.set()
    t.join(5)
    assert not blocked, "a view waited for the rearm's write"
    assert still_latched, "enabled again before that was on record"
    assert not isinstance(out[0], Exception) and not bench.engine.view().latched


# ---- M1: an end is done once it is on record ---------------------------------------------------------------
def test_a_clean_end_returns_once_it_is_on_record(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    gate = Gate(lambda records: records == [])
    bench.engine._on_obligations = gate
    t, out = _in_thread(lambda: bench.engine.end_session(a, clean=True))
    assert gate.inside.wait(5)
    t.join(0.3)
    waited = t.is_alive()
    gate.release.set()
    t.join(5)
    assert waited, "the end was reported before it was on record"
    assert out == [[]]


def test_a_clean_end_that_could_not_be_recorded_says_so(bench):
    a = bench.session("A")
    bench.on(a, "CH1")

    def records(rec):
        if rec == []:
            raise OSError("disk full")
    bench.engine._on_obligations = records
    with pytest.raises(DsoError, match="disk full"):
        bench.engine.end_session(a, clean=True)


# ---- H12: a block that cannot restore still switches off what it switched on ------------------------------
def test_an_output_switched_on_in_a_block_that_went_stale_goes_off(bench):
    a, b = bench.session("A"), bench.session("B")
    handle = bench.engine.begin_preserve(a, bench.auth(a))
    bench.on(a, "CH2")
    bench.engine.apply(b, None, "CH1", on=False)            # somebody else's OFF: the snapshot is stale
    report = bench.engine.finish_preserve(a, handle, normal=False)
    assert report.errors
    assert not bench.sim.is_on("CH2")
    bench.engine.end_session(a, clean=True)
    assert not bench.sim.is_on("CH2")


def test_an_output_switched_off_and_on_again_in_a_block_that_went_stale_goes_off(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH1")
    handle = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", on=False)   # explicitly: it stays off
    bench.on(a, "CH1")
    bench.engine.apply(b, None, "CH2", on=False)
    report = bench.engine.finish_preserve(a, handle, normal=True)
    assert report.errors
    assert not bench.sim.is_on("CH1")


def test_a_restoration_cut_short_while_switching_back_on_switches_off_what_it_switched_on(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH1")
    bench.on(a, "CH2")
    handle = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6.0)
    bench.at("OUTPut CH1,ON", lambda: bench.engine.submit_apply(b, None, "CH2", on=False))
    report = bench.engine.finish_preserve(a, handle, normal=True)
    assert report.errors
    assert not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")


# ---- H16: giving up waiting -------------------------------------------------------------------------------
def test_an_off_whose_caller_gave_up_waiting_still_goes_out(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    with Hold(bench):
        with pytest.raises(UncertainExecution):
            bench.engine.apply(a, bench.auth(a), "CH1", on=False, timeout=0.1)
    bench.engine.status(a)
    assert not bench.sim.is_on("CH1")


def test_an_override_whose_caller_gave_up_waiting_hands_nothing_over(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH1")
    epoch = bench.engine.view().epoch
    with Hold(bench):
        with pytest.raises(DsoError):
            bench.engine.override(b, expected_controller=a, expected_epoch=epoch, timeout=0.1)
    bench.engine.status(b)
    assert bench.engine.view().controller != b
    assert not bench.sim.is_on("CH1")                       # what it asked to switch off went off all the same


def test_a_preserved_block_whose_caller_gave_up_waiting_is_not_left_open(bench):
    a = bench.session("A")
    with Hold(bench):
        with pytest.raises(DsoError):
            bench.engine.begin_preserve(a, bench.auth(a), timeout=0.1)
    bench.engine.status(a)
    handle = bench.engine.begin_preserve(a, bench.auth(a))
    assert handle


def test_a_restoration_whose_caller_gave_up_waiting_does_not_cycle_the_outputs(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    handle = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6.0)
    offs = bench.writes("OUTPut CH1,OFF")
    with Hold(bench):
        with pytest.raises(DsoError):
            bench.engine.finish_preserve(a, handle, normal=True, timeout=0.1)
    bench.engine.status(a)
    assert bench.writes("OUTPut CH1,OFF") == offs and bench.sim.is_on("CH1")


def test_a_program_that_ends_inside_a_block_leaves_nothing_on_that_the_block_switched_on(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    bench.engine.begin_preserve(a, bench.auth(a))
    bench.on(a, "CH2")
    bench.engine.end_session(a, clean=True)
    assert not bench.sim.is_on("CH2") and bench.sim.is_on("CH1")
