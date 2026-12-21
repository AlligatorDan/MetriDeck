"""Fifth review, engine: the last check is made inside the link, after its pacing, immediately before the write;
a rearm is decided before anything that says "enabled" is written; what is said about an OFF is what is known of
it; and a verified setting is what the next view shows."""
from __future__ import annotations

import sys
import threading

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import Interrupted, UncertainExecution

from .test_control_and_ends import _catch, _in_thread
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


def _at_pacing_before_write(bench, action):
    """Run `action()` once, inside the link's pacing sleep before a write (after the engine's own checks)."""
    link = bench.engine.link
    real = link._pace
    done = threading.Event()

    def pace():
        real()
        if sys._getframe(1).f_code.co_name == "write" and not done.is_set():
            done.set()
            action()
    link._pace = pace
    return done


# ---- N1: nothing between the last check and the write --------------------------------------------------
def test_an_on_does_not_go_out_once_a_safe_state_was_admitted_while_the_link_paced_it(bench):
    a = bench.session("A")
    bench.engine.status(a)
    reached = _at_pacing_before_write(bench, lambda: bench.engine.request_safe_state(a))
    assert isinstance(_catch(lambda: bench.on(a)), Interrupted)
    assert reached.is_set()
    bench.engine.status(a)
    assert bench.writes("OUTPut CH1,ON") == 0


def test_a_setting_does_not_go_out_once_a_safe_state_was_admitted_while_the_link_paced_it(bench):
    a = bench.session("A")
    bench.engine.status(a)
    _at_pacing_before_write(bench, lambda: bench.engine.request_safe_state(a))
    assert isinstance(_catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", volts=30)), Interrupted)
    bench.engine.status(a)
    assert bench.writes("CH1:VOLTage 30.0000") == 0
    assert bench.sim.setting("CH1")[0] == 5.0
    assert not bench.engine.view().output("CH1").uncertain


def test_a_mode_does_not_go_out_once_a_safe_state_was_admitted_while_the_link_paced_it(load):
    a = load.session("A")
    load.engine.status(a)
    _at_pacing_before_write(load, lambda: load.engine.request_safe_state(a))
    assert isinstance(_catch(lambda: load.engine.apply_load(a, load.auth(a), mode="CR", level=80)), Interrupted)
    load.engine.status(a)
    assert load.sim.load_mode == "CC"


def test_an_on_does_not_go_out_once_its_caller_stopped_waiting_while_the_link_paced_it(bench):
    a = bench.session("A")
    bench.engine.status(a)
    inside, gate = threading.Event(), threading.Event()

    def hold():
        inside.set()
        gate.wait(5)
    _at_pacing_before_write(bench, hold)
    t, out = _in_thread(lambda: bench.on(a, timeout=0.08))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], (UncertainExecution, TimeoutError))
    gate.set()
    bench.engine.status(a)
    assert bench.writes("OUTPut CH1,ON") == 0
    o = bench.engine.view().output("CH1")
    assert o.responsible is None and not o.uncertain


# ---- N12: a rearm is decided before "enabled" is written ------------------------------------------------
def test_a_safe_state_while_a_rearm_is_written_comes_after_the_rearm(bench):
    """The rearm was decided before its record went out, so it is not a rearm that lost: the Safe State after
    it latches again, and says so if its own record cannot be written."""
    a = bench.session("A")
    first = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3")
    inside, gate = threading.Event(), threading.Event()

    def writer(records, latch):
        if latch and latch.get("latched") is False:
            inside.set()
            gate.wait(5)
            return
        raise OSError("the new stop's record failed")
    bench.engine._on_state = writer
    t, out = _in_thread(lambda: bench.engine.rearm(a, first.revision))
    assert inside.wait(5)
    t2, out2 = _in_thread(lambda: bench.engine.safe_state(a))
    gate.set()
    t.join(5)
    t2.join(5)
    assert not isinstance(out[0], Exception), out[0]       # it won: decided before the Safe State came
    assert out2[0].revision == first.revision + 1 and out2[0].record_error
    assert bench.engine.view().latched


def test_a_rearm_shows_latched_and_admits_nothing_until_it_is_written(bench):
    a, b = bench.session("A"), bench.session("B")
    first = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3")
    inside, gate = threading.Event(), threading.Event()

    def writer(records, latch):
        if latch and latch.get("latched") is False:
            inside.set()
            gate.wait(5)
    bench.engine._on_state = writer
    t, out = _in_thread(lambda: bench.engine.rearm(a, first.revision))
    assert inside.wait(5)
    assert bench.engine.view().latched
    refused = _catch(lambda: bench.engine.submit_apply(b, bench.engine.auth(b), "CH1", on=True))
    gate.set()
    t.join(5)
    assert isinstance(refused, Exception)
    assert not bench.engine.view().latched


# ---- N13: what is said about an OFF is what is known of it -----------------------------------------------
def test_a_refused_setting_with_an_off_that_did_not_take_does_not_say_it_was_switched_off(bench):
    a = bench.session("A")
    bench.sim.lag("CH1", reads=30)
    bench.sim.ignore("OUTPut CH1,OFF", 10)
    _catch(lambda: bench.on(a))
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=10**400))
    assert isinstance(out, ValueError)
    assert "it was switched off" not in str(out) and "may still be ON" in str(out)
    assert bench.sim.is_on("CH1")


def test_a_restore_says_an_output_that_cannot_report_itself_may_still_be_on(bench):
    a = bench.session("A")
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.on(a, "CH3")
    bench.sim.ignore("OUTPut CH3,OFF", 10)
    report = bench.engine.finish_preserve(a, h, normal=True)
    said = " ".join((*report.errors, *report.notes))
    assert "CH3" in said and "may still be ON" in said
    assert not any("CH3 was switched off" in n for n in report.notes)
    assert bench.engine.view().output("CH3").needs_off


# ---- N14: a verified setting is what the next view shows ------------------------------------------------
def test_a_verified_setting_is_in_the_result_and_its_view(bench):
    a = bench.session("A")
    bench.engine.status(a)
    r = bench.engine.apply(a, bench.auth(a), "CH1", volts=30, amps=0.5, on=True)
    assert bench.sim.setting("CH1") == (30.0, 0.5)
    assert (r.output.v_set, r.output.i_set) == (30.0, 0.5)
    assert r.view.output("CH1").v_set == 30.0
    assert r.output.v_meas is None          # measured before the change: not this moment's


def test_a_verified_mode_and_level_are_in_the_result(load):
    a = load.session("A")
    load.engine.status(a)
    r = load.engine.apply_load(a, load.auth(a), mode="CR", level=80)
    assert (r.output.mode, r.output.level) == ("CR", 80.0)
    assert r.view.output(LOAD_INPUT).mode == "CR"
