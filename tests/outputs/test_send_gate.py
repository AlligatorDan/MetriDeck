"""Fourth review, engine: nothing but an OFF goes out once it is no longer wanted or allowed, checked right before
the write; a restore changes nothing about an output that is not proven off; and what is on record agrees with
what is in memory."""
from __future__ import annotations

import threading
from concurrent.futures import CancelledError

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, Interrupted, UncertainExecution
from metrideck.outputs.engine import OutputEngine

from .test_control_and_ends import Hold, _catch, _in_thread
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


@pytest.fixture
def load():
    b = Bench("siglent-sdl1020x")
    yield b
    b.engine.close()


def _hold_status(bench):
    """Hold the executor inside its next state read, until `gate` is set."""
    inside, gate = threading.Event(), threading.Event()

    def wait():
        inside.set()
        gate.wait(5)
    bench.at("SYSTem:STATus?", wait)
    return inside, gate


# ---- C1: the last look before an ON is followed by the check, not preceded by it ----------------------
def test_an_on_does_not_go_out_once_a_safe_state_was_admitted_during_its_last_read(bench):
    a = bench.session("A")
    bench.engine.status(a)
    bench.at("SYSTem:STATus?", lambda: bench.engine.request_safe_state(a))
    assert isinstance(_catch(lambda: bench.on(a)), Interrupted)
    bench.engine.status(a)
    assert bench.writes("OUTPut CH1,ON") == 0
    assert bench.sim.on_history("CH1") == []


def test_an_on_does_not_go_out_once_its_caller_stopped_waiting_during_its_last_read(bench):
    a = bench.session("A")
    bench.engine.status(a)
    inside, gate = _hold_status(bench)
    t, out = _in_thread(lambda: bench.on(a, timeout=0.1))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], (UncertainExecution, TimeoutError))
    gate.set()
    bench.engine.status(a)
    assert bench.writes("OUTPut CH1,ON") == 0
    o = bench.engine.view().output("CH1")
    assert o.responsible is None and not o.uncertain


# ---- C2: a setting held up while it is put on record is not sent after its caller left -----------------
def test_a_setting_held_up_on_record_does_not_go_out_after_an_off_timed_out(bench):
    a = bench.session("A")
    bench.on(a)
    inside, gate = threading.Event(), threading.Event()

    def hold(records, latch):
        if any(r["settings_uncertain"] for r in records) and not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.engine._on_state = hold
    t, out = _in_thread(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=30, timeout=0.1))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], UncertainExecution) and "nothing else" in str(out[0])
    gate.set()
    bench.engine.status(a)
    assert not bench.sim.is_on("CH1")
    assert bench.writes("CH1:VOLTage 30.0000") == 0
    assert bench.sim.setting("CH1")[0] == 5.0
    assert not bench.engine.view().output("CH1").uncertain


def test_a_mode_held_up_on_record_does_not_go_out_after_an_off_timed_out(load):
    a = load.session("A")
    inside, gate = threading.Event(), threading.Event()

    def hold(records, latch):
        if any(r["settings_uncertain"] for r in records) and not inside.is_set():
            inside.set()
            gate.wait(5)
    load.engine._on_state = hold
    t, out = _in_thread(lambda: load.engine.apply_load(a, load.auth(a), on=False, mode="CV", timeout=0.1))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], UncertainExecution)
    gate.set()
    load.engine.status(a)
    assert load.sim.load_mode == "CC"
    assert load.writes(load.engine.profile.mode_write("CV")) == 0


# ---- C3: a restore changes nothing about an output that is not proven off ------------------------------
def test_a_restore_leaves_the_settings_of_a_supply_output_not_proven_off(bench):
    a = bench.session("A")
    bench.engine.apply(a, bench.auth(a), "CH1", volts=30, amps=0.01)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=1, amps=1)
    bench.sim.lag("CH1", reads=30)
    bench.sim.ignore("OUTPut CH1,OFF", count=10)
    _catch(lambda: bench.on(a))
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert bench.sim.is_on("CH1")
    assert bench.sim.setting("CH1") == (1.0, 1.0)
    assert bench.writes("CH1:VOLTage 30.0000") == 1       # the one before the block, only
    assert any("CH1" in e and "may still be ON" in e for e in report.errors)
    assert not any("cannot report itself" in n for n in report.notes)
    assert bench.engine.view().output("CH1").needs_off


def test_a_restore_leaves_the_mode_of_a_load_not_proven_off(load):
    a = load.session("A")
    h = load.engine.begin_preserve(a, load.auth(a))
    load.engine.apply_load(a, load.auth(a), mode="CR", level=80)
    load.sim.lag(LOAD_INPUT, reads=30)
    load.sim.ignore(load.engine.profile.switch_command(LOAD_INPUT, False), count=10)
    _catch(lambda: load.engine.apply_load(a, load.auth(a), on=True))
    report = load.engine.finish_preserve(a, h, normal=True)
    assert load.sim.is_on(LOAD_INPUT)
    assert load.sim.load_mode == "CR"
    assert load.writes(load.engine.profile.mode_write("CC")) == 0
    assert any("may still be ON" in e for e in report.errors)
    assert load.engine.view().output(LOAD_INPUT).needs_off


# ---- C8: a restore given up on while its last record is written ----------------------------------------
def test_a_restore_given_up_on_during_its_last_record_switches_off_what_it_switched_back_on(bench):
    a = bench.session("A")
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)
    inside, gate = threading.Event(), threading.Event()

    def hold(records, latch):
        if bench.sim.is_on("CH1") and any(r["channel"] == "CH1" and not r["uncertain"] for r in records) \
                and not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.engine._on_state = hold
    t, out = _in_thread(lambda: bench.engine.finish_preserve(a, h, normal=True, timeout=0.1))
    assert inside.wait(5)
    t.join(5)
    gate.set()
    bench.engine.status(a)
    if isinstance(out[0], Exception):       # it said nothing is switched back on: then nothing is
        assert "nothing is switched back on" in str(out[0])
        assert not bench.sim.is_on("CH1")
    else:                                   # or it finished first, and said so
        assert out[0].errors == () and bench.sim.is_on("CH1")


def test_a_restore_that_finished_before_its_caller_stopped_waiting_reports_what_it_did(bench):
    a = bench.session("A")
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)
    inside, gate = threading.Event(), threading.Event()
    real = bench.engine._sync_obligations
    calls = []

    def after_run():
        calls.append(1)
        if bench.engine._job is None and bench.sim.is_on("CH1") and not inside.is_set():
            inside.set()            # the executor's own write, after the job decided
            gate.wait(5)
        real()
    bench.engine._sync_obligations = after_run
    t, out = _in_thread(lambda: bench.engine.finish_preserve(a, h, normal=True, timeout=0.1))
    assert inside.wait(5)
    t.join(5)
    gate.set()
    assert not isinstance(out[0], Exception), out[0]
    assert out[0].errors == ()
    assert bench.sim.is_on("CH1")


# ---- M1: an ON seen to land is not a reason to doubt a later OFF ---------------------------------------
def test_an_off_after_a_lost_on_that_was_then_seen_on_is_confirmed(bench):
    a = bench.session("A")
    bench.sim.fail("OUTPut CH1,ON", when="after", exc=OSError("lost"))
    assert isinstance(_catch(lambda: bench.on(a)), UncertainExecution)
    assert bench.engine.status(a).output("CH1").state == "on"
    result = {r.channel: r for r in bench.engine.safe_state(a).results}["CH1"]
    assert result.outcome == "confirmed"
    assert not bench.engine.view().output("CH1").contradicted


# ---- C5: a number too big for a float refuses the settings, not the OFF --------------------------------
def test_an_off_with_a_voltage_too_big_for_a_float_still_switches_off(bench):
    a = bench.session("A")
    bench.on(a)
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=10**400))
    assert isinstance(out, ValueError)
    assert not bench.sim.is_on("CH1")


def test_a_load_off_with_a_level_too_big_for_a_float_still_switches_off(load):
    a = load.session("A")
    load.engine.apply_load(a, load.auth(a), on=True)
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), on=False, mode="CC", level=10**400))
    assert isinstance(out, ValueError)
    assert not load.sim.is_on(LOAD_INPUT)


# ---- M2: the future of an OFF whose settings were refused cannot be called back ------------------------
def test_an_off_whose_settings_were_refused_cannot_be_cancelled_and_its_retry_says_why(bench):
    a = bench.session("A")
    bench.on(a)
    with Hold(bench):
        f = bench.engine.submit_apply(a, None, "CH1", on=False, volts=-1, op_id="bad")
        assert f.cancel() is False
    assert isinstance(_catch(lambda: f.result(10)), ValueError)
    assert not bench.sim.is_on("CH1")
    again = _catch(lambda: bench.engine.apply(a, None, "CH1", on=False, volts=-1, op_id="bad"))
    assert isinstance(again, ValueError) and not isinstance(again, CancelledError)


# ---- H2: a Safe State asked for again is answered, not done again --------------------------------------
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


# ---- H5: a rearm is on record exactly as it is in memory -----------------------------------------------
def _restarted_latched(bench, disk) -> bool:
    records, latch = disk[-1]
    e = OutputEngine(bench.engine.profile, bench.sim.connect, instrument_id="restart", clock=bench.clock,
                     sleep=bench.clock.sleep, inherited=records, latch=latch)
    try:
        return e.view().latched
    finally:
        e.close()


def test_a_rearm_whose_session_ended_while_it_was_written_is_on_record_as_it_is_in_memory(bench):
    a = bench.session("A")
    stop = bench.engine.safe_state(a)
    disk, inside, gate = [], threading.Event(), threading.Event()

    def writer(records, latch):
        if latch and latch.get("latched") is False and not inside.is_set():
            inside.set()
            gate.wait(5)
            disk.append((records, latch))
            return
        if inside.is_set():
            raise OSError("repair failed")
        disk.append((records, latch))
    bench.engine._on_state = writer
    t, out = _in_thread(lambda: bench.engine.rearm(a, stop.revision))
    assert inside.wait(5)
    t2, _ = _in_thread(lambda: bench.engine.end_session(a, clean=False))
    threading.Event().wait(0.05)
    gate.set()
    t.join(5)
    t2.join(5)
    assert bench.engine.view().latched == _restarted_latched(bench, disk)


def test_a_rearm_that_cannot_be_written_stays_latched(bench):
    a = bench.session("A")
    stop = bench.engine.safe_state(a)

    def fail(records, latch):
        raise OSError("disk")
    bench.engine._on_state = fail
    out = _catch(lambda: bench.engine.rearm(a, stop.revision))
    assert isinstance(out, DsoError) and "disk" in str(out)
    assert bench.engine.view().latched


def test_nothing_goes_on_between_a_rearm_and_its_record(bench):
    """Until the rearm is on record, an ON (which is put on record first) waits; if the rearm cannot be written,
    the ON is refused."""
    a, b = bench.session("A"), bench.session("B")
    stop = bench.engine.safe_state(a)
    inside, gate = threading.Event(), threading.Event()

    def writer(records, latch):
        if latch and latch.get("latched") is False:
            inside.set()
            gate.wait(5)
            raise OSError("disk")
    bench.engine._on_state = writer
    t, out = _in_thread(lambda: bench.engine.rearm(a, stop.revision))
    assert inside.wait(5)
    on = _catch(lambda: bench.engine.submit_apply(b, bench.engine.auth(b), "CH1", on=True))
    gate.set()
    t.join(5)
    assert isinstance(out[0], DsoError)
    if not isinstance(on, Exception):
        assert isinstance(_catch(lambda: on.result(10)), Exception)
    bench.engine._on_state = None
    assert bench.writes("OUTPut CH1,ON") == 0
    assert bench.engine.view().latched


# ---- L1: a time too long to print is no answer, and no exception ---------------------------------------
def test_a_safe_state_answer_with_a_time_too_long_to_print_confirms_nothing():
    from metrideck.outputs.wire import checked_stop_from

    stop = checked_stop_from({"revision": 1, "by": "X", "at": 10 ** 5000, "results": []}, ["CH1"])
    assert [r.outcome for r in stop.results] == ["failed"]


def test_a_generation_without_its_engine_is_refused_by_the_local_backend(bench):
    from metrideck.outputs.driver import LocalBackend

    backend = LocalBackend(bench.engine, name="A", owns_engine=False)
    backend.apply("CH3", on=False)
    gen = backend.last_view.output("CH3").off_generation
    with pytest.raises(ValueError, match="incarnation"):
        backend.acknowledge_off("CH3", generation=gen)
    backend.acknowledge_off("CH3", generation=gen, incarnation=bench.engine.incarnation)
    assert not bench.engine.view().output("CH3").needs_off
