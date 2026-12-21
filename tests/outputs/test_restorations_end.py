"""Sixth review, batch 2 (engine): a restoration is retired on every path it ends by, so the end of its session
switches off only what a restoration still undecided may switch back on; an ON that was never sent is not counted
as switched on in its block; and an Override has a deadline of its own."""
from __future__ import annotations

import sys
import threading
import time

import pytest

from metrideck.errors import ScopeTimeout, UncertainExecution

from .test_control_and_ends import _catch, _in_thread
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


# ---- R3: a restoration that ended is retired ---------------------------------------------------------------
def test_an_unchanged_block_leaves_nothing_for_a_clean_end_to_switch_off(bench):
    a = bench.session(keep_outputs_on=True)
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.finish_preserve(a, h, normal=True)
    bench.engine.end_session(a, clean=True)
    assert bench.sim.is_on("CH1") and bench.sim.on_history("CH1") == [True]


def test_an_on_after_the_block_is_not_undone_by_a_clean_end(bench):
    a = bench.session(keep_outputs_on=True)
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.finish_preserve(a, h, normal=True)
    bench.engine.apply(a, bench.auth(a), "CH1", on=False)
    bench.on(a)
    bench.engine.end_session(a, clean=True)
    assert bench.sim.is_on("CH1")


def test_a_restoration_cancelled_before_it_ran_leaves_what_was_on_before_it(bench):
    a = bench.session(keep_outputs_on=True)
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    inside, gate = threading.Event(), threading.Event()

    def hold(_cmd, _conn):
        if not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    f = bench.engine.submit_status(a)
    assert inside.wait(5)
    out = _catch(lambda: bench.engine.finish_preserve(a, h, normal=True, timeout=0.05))
    assert isinstance(out, ScopeTimeout), out
    bench.sim.hook = None
    gate.set()
    f.result(5)
    bench.engine.status(a)
    bench.engine.end_session(a, clean=False)       # abnormal, but it opted to keep its outputs on
    assert bench.sim.is_on("CH1")


def test_a_restoration_still_undecided_at_the_end_is_still_switched_off(bench):
    """(What the fifth review's N11 fix is for: kept.)"""
    a = bench.session(keep_outputs_on=True)
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)
    inside, gate = threading.Event(), threading.Event()

    def hold(cmd, _conn):          # after the ON went out (not inside its write, which an end waits for)
        if cmd == "SYSTem:STATus?" and bench.sim.is_on("CH1") and bench.sim.on_history("CH1")[-2:] == [False, True] \
                and not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    t, out = _in_thread(lambda: bench.engine.finish_preserve(a, h, normal=True))
    assert inside.wait(5)
    ended, _ = _in_thread(lambda: bench.engine.end_session(a, clean=True))
    time.sleep(0.05)
    gate.set()
    t.join(5)
    ended.join(5)
    assert not bench.sim.is_on("CH1")


# ---- R7: an ON that was never sent is not counted as switched on in the block ----------------------------
def test_an_on_that_was_not_sent_does_not_power_cycle_the_block(bench):
    a = bench.session()
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    inside, gate = threading.Event(), threading.Event()

    def sleep(_s):
        if sys._getframe(3).f_code.co_name != "write" or inside.is_set():
            return
        inside.set()
        gate.wait(5)
    bench.clock.on_sleep = sleep
    t, out = _in_thread(lambda: bench.on(a, "CH2", timeout=0.08))
    assert inside.wait(5)
    t.join(5)
    gate.set()
    bench.clock.on_sleep = None
    bench.engine.status(a)
    assert bench.sim.on_history("CH2") == []
    assert "CH2" not in bench.engine._snapshot.energised
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert not report.errors
    assert bench.sim.on_history("CH1") == [True]       # not cycled ON, OFF, ON


# ---- R9: an Override has a deadline of its own ----------------------------------------------------------------
def test_an_override_whose_deadline_passed_before_it_was_admitted_changes_nothing(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    v = bench.engine.view()
    out = _catch(lambda: bench.engine.override(b, expected_controller=v.controller, expected_epoch=v.epoch,
                                               deadline=time.perf_counter() - 0.01))
    assert isinstance(out, ScopeTimeout), out
    assert bench.sim.is_on("CH1") and bench.engine.view().controller == a


def test_an_override_whose_deadline_passes_while_it_switches_off_hands_nothing_over(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    v = bench.engine.view()
    inside, gate = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        if cmd == "OUTPut CH1,OFF" and not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    t, out = _in_thread(lambda: bench.engine.override(b, expected_controller=v.controller, expected_epoch=v.epoch,
                                                      deadline=time.perf_counter() + 0.1))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], UncertainExecution), out[0]
    gate.set()
    bench.engine.status(b)
    assert not bench.sim.is_on("CH1")              # the OFF it admitted in time still went out
    assert bench.engine.view().controller is None   # but control was not handed over after its time
