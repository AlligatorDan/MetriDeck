"""Sixth review, engine: nothing follows an explicit OFF until it is proven off; a reading taken while a setting may
still land is not kept; a write that passed its last check is handed over before a stop or a give-up is admitted;
and a rearm opens the latch, and issues its authorization, only once it is written down."""
from __future__ import annotations

import threading

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import Interrupted, StaleDecision, UncertainExecution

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


# ---- R4: settings or a mode follow an explicit OFF only once it is proven ----------------------------------
@pytest.mark.parametrize("lag", [30, 4, 5])
def test_a_load_whose_off_is_not_proven_does_not_change_mode(load, lag):
    a = load.session("A")
    load.sim.lag(LOAD_INPUT, reads=lag)
    load.sim.ignore(load.engine.profile.switch_command(LOAD_INPUT, False), count=10)
    _catch(lambda: load.engine.apply_load(a, load.auth(a), on=True))
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), on=False, mode="CR", level=50))
    assert isinstance(out, Exception), out
    assert "it was switched off" not in str(out)
    assert load.sim.load_mode == "CC"
    assert load.engine.view().output(LOAD_INPUT).needs_off


def test_a_supply_whose_off_is_not_proven_does_not_change_its_settings(bench):
    a = bench.session("A")
    bench.sim.lag("CH1", reads=30)
    bench.sim.ignore("OUTPut CH1,OFF", 10)
    _catch(lambda: bench.on(a))
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=30))
    assert isinstance(out, UncertainExecution), out
    assert "may still be ON" in str(out)
    assert bench.sim.setting("CH1")[0] == 5.0
    assert bench.writes("CH1:VOLTage 30.0000") == 0


def test_a_proven_off_with_settings_still_changes_them(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=9)
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 9.0


def test_an_off_with_a_mode_change_never_switches_the_input_back_on(load):
    a = load.session("A")
    load.engine.apply_load(a, load.auth(a), on=True)
    load.engine.apply_load(a, load.auth(a), on=False, mode="CR", level=50)
    assert not load.sim.is_on(LOAD_INPUT) and load.sim.load_mode == "CR"
    assert load.sim.on_history(LOAD_INPUT) == [True, False]


# ---- R5: what was read while a setting could still land is not kept ----------------------------------------
def test_a_reading_taken_while_a_setting_may_land_is_not_kept(bench):
    a = bench.session("A")
    bench.engine.status(a)
    bench.sim.delay("CH1:VOLTage 30.0000")
    _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", volts=30))
    during = bench.engine.status(a).output("CH1")
    assert during.v_set is None                     # 5 V is what it read, not what it is about to be
    bench.sim.run_delayed()
    bench.clock.sleep(10)
    settled = bench.engine.status(a, measure=False).output("CH1")
    assert settled.v_set is None                    # the doubt ended without a read: nothing is known yet
    r = bench.on(a)
    assert r.output.v_set in (None, 30.0)
    assert bench.engine.status(a).output("CH1").v_set == 30.0


def test_a_load_level_read_while_it_may_land_is_not_kept(load):
    a = load.session("A")
    load.engine.status(a)
    load.sim.delay(":SOURce:CURRent:LEVel:IMMediate 2.0000")
    _catch(lambda: load.engine.apply_load(a, load.auth(a), level=2))
    assert load.engine.status(a).output(LOAD_INPUT).level is None
    load.sim.run_delayed()
    load.clock.sleep(10)
    assert load.engine.status(a, measure=False).output(LOAD_INPUT).level is None
    assert load.engine.status(a).output(LOAD_INPUT).level == 2.0


# ---- R8: a write past its last check is handed over before a stop or a give-up is admitted -----------------
def _after_last_check(bench, action):
    """Run `action` in another thread right after the last check let a write through (before it is handed to
    the transport), and give it time to get as far as it can. Returns the thread's (thread, out)."""
    engine = bench.engine
    real = engine._last_check
    started: list = []

    def last_check(job, what):
        check = real(job, what)

        def wrapped():
            release = check()
            if not started:
                started.append(_in_thread(action))
                started[0][0].join(0.3)
            return release
        return wrapped
    engine._last_check = last_check
    return started


def test_a_safe_state_asked_for_between_the_last_check_and_the_write_comes_after_the_write(bench):
    a = bench.session("A")
    bench.engine.status(a)
    stops: list = []
    started = _after_last_check(bench, lambda: stops.append(bench.engine.request_safe_state(a)))
    seen: list = []
    real_hook = bench.sim.hook

    def hook(received, conn):
        if received == "OUTPut CH1,ON":
            seen.append(bench.engine.view().pending_stops)
        if real_hook is not None:
            real_hook(received, conn)
    bench.sim.hook = hook
    _catch(lambda: bench.on(a))
    started[0][0].join(5)
    stops[0].result(5)
    assert seen == [0]                              # not admitted while the ON was being handed over
    assert bench.sim.on_history("CH1") == [True, False]
    assert not bench.sim.is_on("CH1")


def test_a_caller_that_stops_waiting_between_the_last_check_and_the_write_is_told_it_went_out(bench):
    a = bench.session("A")
    bench.engine.status(a)
    job_of: list = []
    real_submit = bench.engine._submit

    def submit(job):
        job_of.append(job)
        return real_submit(job)
    bench.engine._submit = submit
    gave_up: list = []
    started = _after_last_check(bench, lambda: gave_up.append(
        (bench.engine._give_up(job_of[-1]), bench.writes("OUTPut CH1,ON"))))
    got = _catch(lambda: bench.on(a))
    started[0][0].join(5)
    # whichever was first, the end of the ON or the give-up: told that it is on, or that nobody waits to be told
    assert not isinstance(got, Exception) or isinstance(got, Interrupted) and "is on, but" in str(got)
    assert gave_up and gave_up[0][1] == 1          # the give-up was admitted only after the ON had gone out


def test_a_safe_state_before_the_last_check_still_stops_the_on(bench):
    a = bench.session("A")
    bench.engine.status(a)
    real = bench.engine._last_check

    def last_check(job, what):
        check = real(job, what)

        def wrapped():
            bench.engine.request_safe_state(a)
            return check()
        return wrapped
    bench.engine._last_check = last_check
    _catch(lambda: bench.on(a))
    bench.engine.status(a)
    assert bench.writes("OUTPut CH1,ON") == 0


# ---- R11: a rearm opens, and authorizes, only once it is written --------------------------------------------
def _held_rearm(bench, a, stop):
    inside, gate = threading.Event(), threading.Event()

    def writer(records, latch):
        if latch and latch.get("latched") is False:
            inside.set()
            gate.wait(5)
    bench.engine._on_state = writer
    t, out = _in_thread(lambda: bench.engine.rearm(a, stop.revision))
    assert inside.wait(5)
    return t, out, gate


def test_what_is_decided_on_a_latched_view_while_the_rearm_is_written_is_refused_after_it(bench):
    a, b = bench.session("A"), bench.session("B")
    stop = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3")
    t, out, gate = _held_rearm(bench, a, stop)
    seen = bench.engine.view()
    assert seen.latched
    decided_now = bench.engine.auth(b)                  # a decision taken on what is shown: latched
    from metrideck.outputs.engine import Auth
    numeric = Auth(b, seen.epoch)
    gate.set()
    t.join(5)
    assert not isinstance(out[0], Exception), out[0]
    for auth, ch in ((decided_now, "CH1"), (numeric, "CH2")):
        assert isinstance(_catch(lambda: bench.engine.apply(b, auth, ch, on=True)), StaleDecision)
        assert not bench.sim.is_on(ch)


def test_a_decision_in_transit_while_the_rearm_is_written_is_stale_once_it_arrives(bench):
    import time
    a, b = bench.session("A"), bench.session("B")
    stop = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3")
    t, out, gate = _held_rearm(bench, a, stop)
    decided_at = time.perf_counter()
    gate.set()
    t.join(5)
    late = bench.engine.auth(b, decided_at=decided_at)
    assert isinstance(_catch(lambda: bench.engine.apply(b, late, "CH1", on=True)), StaleDecision)
    assert not bench.sim.is_on("CH1")


def test_the_rearms_own_authorization_is_the_one_that_works(bench):
    a = bench.session("A")
    stop = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3")
    auth = bench.engine.rearm(a, stop.revision)
    assert auth.epoch == bench.engine.view().epoch
    bench.engine.apply(a, auth, "CH1", on=True)
    assert bench.sim.is_on("CH1")
