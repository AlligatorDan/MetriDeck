"""Second review (Astra, 2026-12-20), group 3: what is on record, how a preserved() block ends, and timeouts.

- What a restarted service must know (the outputs somebody answers for, and the Safe State latch) is written in
  order, the newest last, and a result is given only once it is on record. A record that could not be written
  is said (H15, M1).
- A preserved() block that cannot restore (stale, or cut short) still switches off what it switched on (H12).
- A caller that gives up waiting never takes back an admitted OFF, and is never handed control, a block or a
  restoration it no longer waits for (H16)."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.errors import DsoError, UncertainExecution
from metrideck.outputs import engine as engine_module
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled

from .test_acknowledged import Raw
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


# ---- Y5: an OFF is on record before it goes out ------------------------------------------------------------
OFF1 = "OUTPut CH1,OFF"


@pytest.fixture
def left_on():
    """CH1 was left on by a program that has closed: nobody answers for it, and nothing is on record."""
    b = Raw()
    a = b.session("A")
    b.told(a, b.apply(a, on=True))
    b.engine.end_session(a, clean=True)
    assert b.sim.is_on("CH1") and b.records[-1] == []
    yield b
    b.engine.close()


def _record_at(b, cmd: str) -> list:
    """What is on record each time `cmd` reaches the instrument."""
    seen: list = []
    b.sim.hook = lambda got, _conn: seen.append(b.records[-1]) if got == cmd else None
    return seen


def test_an_off_of_an_output_nobody_answers_for_is_on_record_before_it_goes_out(left_on):
    seen = _record_at(left_on, OFF1)
    left_on.apply(left_on.session("B"), on=False)
    assert [(r["channel"], r["needs_off"]) for r in seen[0]] == [("CH1", True)]
    assert left_on.records[-1] == []


@pytest.mark.parametrize("what", ["off", "safe-state"])
def test_also_where_writing_the_record_takes_a_moment(left_on, monkeypatch, what):
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 30.0)
    e, b, steps = left_on.engine, left_on.session("B"), []
    left_on.sim.hook = lambda cmd, _conn: steps.append("OFF") if cmd == OFF1 else None

    def slowly(_records, _latch) -> None:
        time.sleep(0.1)
        steps.append("on record")
    e._on_state = slowly
    e.apply(b, None, "CH1", on=False) if what == "off" else e.safe_state(b)
    assert steps[:2] == ["on record", "OFF"]


def test_so_a_service_that_dies_before_it_is_confirmed_switches_it_off_when_it_is_back(left_on):
    left_on.sim.ignore(OFF1)
    seen = _record_at(left_on, "SYSTem:STATus?")
    left_on.apply(left_on.session("B"), on=False)
    left_on.sim.press("CH1", True)                      # (as it was then: the OFF had been ignored)
    back = OutputEngine(compiled(left_on.profile), left_on.sim.connect, instrument_id="bench", clock=left_on.clock,
                        sleep=left_on.clock.sleep, inherited=seen[0])
    try:
        back.status(back.open_session("observer", pid=1))
        assert not left_on.sim.is_on("CH1")
    finally:
        back.close()


def test_a_safe_state_is_on_record_before_its_first_off_goes_out():
    latches, at_off = [], []
    b = Bench()
    engine = OutputEngine(compiled(b.profile), b.sim.connect, instrument_id="two", clock=b.clock, sleep=b.clock.sleep,
                          on_state=lambda _records, latch: latches.append(latch))
    b.sim.hook = lambda cmd, _conn: at_off.append(list(latches)) if cmd == OFF1 else None
    try:
        engine.safe_state(engine.open_session("A", pid=1))
        assert at_off[0] and at_off[0][-1]["pending"]
    finally:
        engine.close()
        b.engine.close()


@pytest.mark.parametrize("what", ["off", "safe-state"])
def test_a_record_that_takes_long_does_not_hold_it_up(left_on, what):
    """It goes out a moment later all the same; only its outcome is told once it is on record."""
    e, b = left_on.engine, left_on.session("B")
    gone, release = threading.Event(), threading.Event()
    left_on.sim.hook = lambda cmd, _conn: gone.set() if cmd == OFF1 else None
    e._on_state = lambda _records, _latch: release.wait(10)
    t, out = _in_thread(lambda: e.apply(b, None, "CH1", on=False) if what == "off" else e.safe_state(b))
    try:
        assert gone.wait(3)
        t.join(0.3)
        assert t.is_alive()
    finally:
        release.set()
        t.join(5)
    assert not isinstance(out[0], Exception) and not left_on.sim.is_on("CH1")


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
