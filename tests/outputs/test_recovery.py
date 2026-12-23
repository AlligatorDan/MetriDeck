"""What the engine leaves for a restarted service: written before an ON can arrive, cleared once off, and
acted on only against the same instrument."""
from __future__ import annotations

import pytest

from metrideck.errors import ControlDenied, DsoError, SafeStateLatched, UncertainExecution
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

from .test_engine import Bench, Clock


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


def _recording(bench) -> list:
    seen: list = []

    def record(records):
        seen.append((len(bench.sim.trace), records))
    bench.engine._on_obligations = record
    return seen


def test_the_record_is_written_before_the_on_can_arrive(bench):
    seen = _recording(bench)
    s = bench.session("A")
    bench.on(s)
    on_at = next(i for i, e in enumerate(bench.sim.trace) if e.detail == "OUTPut CH1,ON")
    first = next((at, rec) for at, rec in seen if rec)
    assert first[0] <= on_at and first[1][0]["channel"] == "CH1" and first[1][0]["session"] == "A"


def test_the_record_is_cleared_once_the_output_is_off(bench):
    seen = _recording(bench)
    s = bench.session()
    bench.on(s)
    bench.engine.apply(s, bench.auth(s), "CH1", on=False)
    assert seen[-1][1] == []


def _restarted(sim: SimInstrument, records, identity=None) -> OutputEngine:
    clock = Clock()
    return OutputEngine(compiled(sim.profile), sim.connect, instrument_id="bench", clock=clock, sleep=clock.sleep,
                        inherited=records, expected_identity=identity)


def test_a_restarted_service_switches_off_what_was_left_on_and_then_lets_programs_change_it(bench):
    s = bench.session("A")
    bench.on(s)
    identity = bench.engine.link.bound_identity
    records = bench.engine._obligations_locked()
    bench.engine.close()                    # the service dies; the supply stays on
    engine = _restarted(bench.sim, records, identity)
    try:
        engine.status(engine.open_session("probe"))     # after the recovery job, which goes first
        assert not bench.sim.is_on("CH1")
        assert engine.view().blocked is None
        b = engine.open_session("B")
        engine.apply(b, engine.auth(b), "CH2", on=True)
        assert bench.writes("OUTPut CH1,ON") == 1       # never sent again
    finally:
        engine.close()


def test_another_unit_at_the_address_is_left_alone_and_changes_stay_refused(bench):
    s = bench.session("A")
    bench.on(s)
    identity = bench.engine.link.bound_identity
    records = bench.engine._obligations_locked()
    bench.engine.close()
    bench.sim.replace_unit(serial="SIM-777")
    engine = _restarted(bench.sim, records, identity)
    try:
        status = engine.status(engine.open_session("probe"))
        assert bench.sim.is_on("CH1") and bench.writes("OUTPut CH1,OFF") == 0
        assert status.blocked and "CH1" in status.blocked
        b = engine.open_session("B")
        with pytest.raises(ControlDenied, match="restarted"):
            engine.apply(b, engine.auth(b), "CH2", on=True)
    finally:
        engine.close()


def test_a_safe_state_resolves_what_the_recovery_could_not(bench):
    s = bench.session("A")
    bench.on(s)
    records = bench.engine._obligations_locked()
    identity = bench.engine.link.bound_identity
    bench.engine.close()
    bench.sim.ignore("OUTPut CH1,OFF", count=4)
    engine = _restarted(bench.sim, records, identity)
    try:
        b = engine.open_session("B")
        assert engine.status(b).blocked
        stop = engine.safe_state(b)
        assert stop.results[0].outcome == "confirmed" and engine.view().blocked is None
    finally:
        engine.close()


def test_an_on_is_not_sent_while_its_record_cannot_be_written(bench):
    calls: list = []
    written: list = []

    def failing(records):
        calls.append(records)
        if len(calls) == 1:
            raise OSError("disk full")
        written.append((len(bench.sim.trace), records))
    bench.engine._on_obligations = failing
    s = bench.session("A")
    with pytest.raises(OSError, match="disk full"):
        bench.on(s)
    assert bench.writes("OUTPut CH1,ON") == 0 and not bench.sim.is_on("CH1")
    bench.on(s)                                 # the record is written this time, then the ON goes out
    on_at = next(i for i, e in enumerate(bench.sim.trace) if e.detail == "OUTPut CH1,ON")
    assert bench.sim.is_on("CH1")
    assert any(at <= on_at and rec and rec[0]["channel"] == "CH1" for at, rec in written)


def test_a_restarted_service_waits_out_an_on_that_was_on_its_way(bench):
    s = bench.session("A")
    bench.sim.delay("OUTPut CH1,ON")
    bench.sim.fail("OUTPut CH1,ON", when="after", exc=OSError("cable"))
    with pytest.raises(UncertainExecution):
        bench.on(s)
    records = bench.engine._obligations_locked()
    assert records[0]["uncertain"]
    identity = bench.engine.link.bound_identity
    bench.engine.close()
    clock = Clock()
    start = clock.now

    def land(_s):
        if clock.now - start >= 1.0:
            clock.on_sleep = None
            bench.sim.run_delayed()             # the ON arrives after the restart, inside the window
    clock.on_sleep = land
    engine = OutputEngine(compiled(bench.sim.profile), bench.sim.connect, instrument_id="bench", clock=clock,
                          sleep=clock.sleep, inherited=records, expected_identity=identity)
    try:
        probe = engine.open_session("probe")
        engine.status(probe)
        bench.sim.run_delayed()
        assert not bench.sim.is_on("CH1")
        # it read OFF while an ON may have been on its way: a person confirms it, and only then is it free
        o = engine.view().output("CH1")
        assert o.contradicted and engine.view().blocked is not None
        engine.acknowledge_off(probe, "CH1", generation=o.off_generation)
        engine.status(probe)
        assert engine.view().blocked is None
    finally:
        engine.close()


def test_the_record_says_an_on_may_be_on_its_way_before_it_goes_out(bench):
    seen = _recording(bench)
    bench.on(bench.session("A"))
    first = next(rec for _at, rec in seen if rec)
    assert first[0]["uncertain"] is True
    assert seen[-1][1][0]["uncertain"] is False         # once it was seen to land


def _latching(bench) -> list:
    seen: list = []
    bench.engine._on_latch = seen.append
    return seen


def test_safe_state_is_recorded_at_once_and_its_end_too(bench):
    seen = _latching(bench)
    stop = bench.engine.safe_state(bench.session("panel"))
    assert seen[0]["pending"] and seen[0]["revision"] == stop.revision
    assert seen[-1] == {**seen[-1], "pending": False, "revision": stop.revision, "by": "panel"}


def test_a_restarted_service_keeps_the_latch_until_rearmed(bench):
    seen = _latching(bench)
    stop = bench.engine.safe_state(bench.session("panel"))
    bench.engine.close()
    clock = Clock()
    engine = OutputEngine(compiled(bench.sim.profile), bench.sim.connect, instrument_id="bench", clock=clock,
                          sleep=clock.sleep, latch=seen[-1], on_latch=seen.append)
    try:
        b = engine.open_session("B")
        view = engine.view()
        assert view.latched and view.stop_revision == stop.revision and "restarted" in view.last_stop.by
        with pytest.raises(SafeStateLatched):
            engine.apply(b, engine.auth(b), "CH1", on=True)
        engine.rearm(b, view.stop_revision)
        assert seen[-1] == {"revision": stop.revision, "pending": False, "latched": False}
        engine.apply(b, engine.auth(b), "CH1", on=True)
        assert bench.sim.is_on("CH1")
    finally:
        engine.close()


def test_rearm_that_cannot_be_recorded_leaves_it_latched(bench):
    stop = bench.engine.safe_state(bench.session("panel"))

    def failing(latch):
        if latch.get("latched") is False:
            raise OSError("disk full")
    bench.engine._on_latch = failing
    b = bench.session("B")
    with pytest.raises(DsoError, match="could not record"):
        bench.engine.rearm(b, stop.revision)
    assert bench.engine.view().latched


def test_a_safe_state_that_had_not_finished_is_done_again_after_a_restart(bench):
    s = bench.session("A")
    bench.on(s)
    identity = bench.engine.link.bound_identity
    bench.engine.close()                        # it died with a Safe State only just admitted
    clock = Clock()
    engine = OutputEngine(compiled(bench.sim.profile), bench.sim.connect, instrument_id="bench", clock=clock,
                          sleep=clock.sleep, expected_identity=identity,
                          latch={"revision": 1, "pending": True, "by": "panel"})
    try:
        engine.status(engine.open_session("probe"))
        view = engine.view()
        assert not bench.sim.is_on("CH1") and view.latched and view.stop_revision == 1
        assert view.last_stop.results[0].outcome == "confirmed"
    finally:
        engine.close()


def test_a_restart_with_only_a_setting_in_doubt_blocks_nothing_and_switches_nothing(bench):
    s = bench.session("A")
    bench.sim.fail("CH1:VOLTage 30.0000", when="after", exc=OSError("cable"))
    with pytest.raises(DsoError):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=30.0)
    records = bench.engine._obligations_locked()
    assert [(r["channel"], r["settings_uncertain"]) for r in records] == [("CH1", True)]
    bench.engine.close()
    engine = _restarted(bench.sim, records)
    try:
        assert engine.status(engine.open_session("probe")).blocked is None
        assert bench.writes("OUTPut CH1,OFF") == 0
    finally:
        engine.close()
