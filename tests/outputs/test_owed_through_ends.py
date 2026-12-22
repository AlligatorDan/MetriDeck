"""Seventh review, batch 1 (engine): a cancelled restoration's cleanup is owed from the moment it is decided; an
output that reads ON again after an explicit OFF is not changed and is answered for again; a view never shows
settings a write may be about to change; ending, letting go and stopping wait for a write past its last check;
and an ON to an output that is already ON is not counted as switched on in its block."""
from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ScopeTimeout, UncertainExecution
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

from .test_control_and_ends import _catch, _in_thread
from .test_engine import Bench, Clock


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


def _held_status(bench, a):
    inside, gate = threading.Event(), threading.Event()

    def hold(_cmd, _conn):
        if not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    f = bench.engine.submit_status(a)
    assert inside.wait(5)
    return f, gate


# ---- S4: a cancelled restoration's cleanup survives the end of its session ----------------------------------
@pytest.mark.parametrize("clean", [True, False])
def test_a_restoration_cancelled_before_it_ran_still_switches_off_what_the_block_switched_on(bench, clean):
    a = bench.session(keep_outputs_on=not clean)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.on(a)
    f, gate = _held_status(bench, a)
    out = _catch(lambda: bench.engine.finish_preserve(a, h, normal=True, timeout=0.05))
    assert isinstance(out, ScopeTimeout), out
    assert bench.engine.view().output("CH1").needs_off      # owed from the moment it was decided
    t, _ = _in_thread(lambda: bench.engine.end_session(a, clean=clean))
    time.sleep(0.05)
    bench.sim.hook = None
    gate.set()
    t.join(5)
    f.result(5)
    bench.engine.status(bench.session("B"))
    assert not bench.sim.is_on("CH1")
    assert bench.sim.on_history("CH1") == [True, False]


# ---- S5: an explicit OFF that reads ON again changes nothing, and is answered for --------------------------------
def test_a_supply_that_reads_on_again_after_its_off_is_not_changed(bench):
    a = bench.session()
    bench.on(a)
    bench.sim.ignore("OUTPut CH1,OFF", 10)
    bench.sim.reply("SYSTem:STATus?", "0x00", count=2)     # two false OFF replies; the next read says ON
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=30, amps=0.9))
    assert isinstance(out, UncertainExecution), out
    assert bench.sim.setting("CH1")[0] == 5.0
    o = bench.engine.view().output("CH1")
    assert o.needs_off and o.responsible_session == a


def test_a_settable_output_that_cannot_report_itself_gets_no_settings_after_an_off(bench):
    p = replace(bench.profile, commands={k: v for k, v in bench.profile.commands.items()
                                         if k != "read_output_state"})
    clock = Clock()
    sim = SimInstrument(p)
    e = OutputEngine(compiled(p), sim.connect, instrument_id="custom", clock=clock, sleep=clock.sleep)
    try:
        a = e.open_session("A")
        e.apply(a, e.auth(a), "CH1", on=True)
        sim.ignore("OUTPut CH1,OFF", 10)
        out = _catch(lambda: e.apply(a, e.auth(a), "CH1", on=False, volts=30))
        assert isinstance(out, UncertainExecution), out
        assert sim.setting("CH1")[0] != 30.0
    finally:
        e.close()


def test_a_load_that_reads_on_again_after_its_off_is_answered_for(load):
    a = load.session()
    load.engine.apply_load(a, load.auth(a), on=True)
    load.sim.ignore(load.engine.profile.switch_command(LOAD_INPUT, False), 10)
    load.sim.reply(load.engine.profile.state_query(LOAD_INPUT), "0")
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), on=False, mode="CR", level=50))
    assert isinstance(out, Exception), out
    assert load.sim.load_mode == "CC"
    if load.sim.load_on:
        o = load.engine.view().output(LOAD_INPUT)
        assert o.needs_off and o.responsible_session == a
        load.engine.end_session(a, clean=False)
        assert load.sim.on_history(LOAD_INPUT)[-1] is False or o.needs_off


# ---- S7: a view does not show settings a write may be about to change ----------------------------------------
def test_a_view_while_a_setting_is_being_verified_shows_no_settings(bench):
    a = bench.session()
    bench.engine.status(a)
    inside, gate = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        if cmd.startswith("CH1:VOLTage?") and bench.sim.setting("CH1")[0] == 30:
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    t, out = _in_thread(lambda: bench.engine.apply(a, bench.auth(a), "CH1", volts=30))
    assert inside.wait(5)
    try:
        assert bench.engine.view().output("CH1").v_set is None
    finally:
        gate.set()
        t.join(5)
    assert bench.engine.view().output("CH1").v_set == 30.0


def test_a_setting_that_lands_after_control_moved_makes_earlier_decisions_stale(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.engine.status(a)
    inside, gate = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        if cmd.startswith("CH1:VOLTage?") and bench.sim.setting("CH1")[0] == 30:
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    t, out = _in_thread(lambda: bench.engine.apply(a, bench.auth(a), "CH1", volts=30))
    assert inside.wait(5)
    f = bench.engine.submit_apply(b, None, "CH2", on=False)     # moves control and the epoch
    seen = bench.engine.view().epoch
    gate.set()
    t.join(5)
    f.result(5)
    assert bench.engine.view().epoch != seen


# ---- S8: ending, letting go and stopping wait for a write past its last check --------------------------------
def _paused_after_check(bench):
    engine = bench.engine
    real = engine._last_check
    inside, gate = threading.Event(), threading.Event()

    def last_check(job, what):
        check = real(job, what)

        def wrapped():
            release = check()
            if not inside.is_set():
                inside.set()
                gate.wait(5)
            return release
        return wrapped
    engine._last_check = last_check
    return inside, gate


@pytest.mark.parametrize("clean", [True, False])
def test_a_session_ending_while_its_on_is_handed_over_has_it_switched_off(bench, clean):
    """Its program is told the ON was cut short, so it did not leave it on: it goes off, clean end or not."""
    a = bench.session()
    bench.engine.status(a)
    inside, gate = _paused_after_check(bench)
    ended_in = threading.Event()

    def after_on(cmd, _conn):      # the job goes on only once the end has been admitted
        if cmd == "SYSTem:STATus?" and bench.sim.is_on("CH1") and not ended_in.is_set():
            ended_in.wait(5)
    bench.sim.hook = after_on
    t, out = _in_thread(lambda: bench.on(a, timeout=20))
    assert inside.wait(5)
    real = bench.engine._submit_end

    def submit_end(*args, **kw):
        try:
            return real(*args, **kw)
        finally:
            ended_in.set()
    bench.engine._submit_end = submit_end
    u, _ = _in_thread(lambda: bench.engine.end_session(a, clean=clean))
    u.join(0.3)
    assert u.is_alive()                     # it waits for the ON that is being handed over
    gate.set()
    t.join(5)
    u.join(5)
    bench.sim.hook = None
    assert isinstance(out[0], Exception), out[0]
    bench.engine.status(bench.session("B"))
    assert bench.sim.on_history("CH1") == [True, False]


def test_letting_go_waits_for_a_setting_being_handed_over(bench):
    a = bench.session()
    bench.engine.status(a)
    inside, gate = _paused_after_check(bench)
    t, out = _in_thread(lambda: bench.engine.apply(a, bench.auth(a), "CH1", volts=30))
    assert inside.wait(5)
    u, released = _in_thread(lambda: bench.engine.release_control(a))
    u.join(0.3)
    assert u.is_alive()
    gate.set()
    t.join(5)
    u.join(5)
    assert bench.sim.setting("CH1")[0] == 30.0


def test_stopping_the_service_waits_for_a_write_being_handed_over(bench):
    a = bench.session()
    bench.engine.status(a)
    inside, gate = _paused_after_check(bench)
    t, out = _in_thread(lambda: bench.on(a, timeout=20))
    assert inside.wait(5)
    u, _ = _in_thread(lambda: bench.engine.stop_admitting("stopping"))
    u.join(0.3)
    assert u.is_alive()
    gate.set()
    t.join(5)
    u.join(5)


# ---- S10: an ON to an output already ON is not switched on in the block -----------------------------------
def test_an_on_to_an_output_already_on_does_not_power_cycle_the_block(bench):
    a = bench.session()
    bench.on(a)
    bench.on(a, "CH2")
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.on(a, "CH2")
    assert "CH2" not in bench.engine._snapshot.energised
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert not report.errors
    assert bench.sim.on_history("CH1") == [True] and bench.sim.on_history("CH2") == [True]


def test_an_output_switched_on_in_the_block_still_counts(bench):
    """(R7/S10 must not hide a real ON in the block.)"""
    a = bench.session()
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.on(a, "CH2")
    assert "CH2" in bench.engine._snapshot.energised
    bench.engine.finish_preserve(a, h, normal=True)
    assert not bench.sim.is_on("CH2")

