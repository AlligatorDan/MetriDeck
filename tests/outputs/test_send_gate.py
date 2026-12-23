"""Nothing goes out for a caller that stopped waiting, or once a Safe State was admitted. The last check is made
inside the link, after its pacing, immediately before the write; a write past that check is handed over before a stop,
an end or a give-up is admitted."""
from __future__ import annotations

import sys
import threading
import time

import pytest

from metrideck.errors import Interrupted, UncertainExecution

from .rig import AMPS, OFF1, ON1, STATE, VOLTS, Hold, Pause, caught, in_thread


# ---- wherever it is held up -----------------------------------------------------------------------------------------
def _at_its_last_read(b, action) -> None:
    todo = [action]

    def first() -> None:                    # (an ON reads the state, a setting what it is now)
        if todo:
            todo.pop()()
    b.once({STATE: first, VOLTS: first})


def _while_it_is_put_on_record(b, action) -> None:
    todo = [action]

    def writer(records, _latch) -> None:
        if todo and any(r["uncertain"] or r["settings_uncertain"] for r in records):
            todo.pop()()
    b.engine._on_state = writer


def _while_the_link_paces_it(b, action) -> None:
    """Inside the link's pacing sleep before a write, after the engine's own checks."""
    link, todo = b.engine.link, [action]
    real = link._pace

    def pace() -> None:
        real()
        if todo and sys._getframe(1).f_code.co_name == "write":
            todo.pop()()
    link._pace = pace


def _admit_a_safe_state(b) -> None:
    x = b.session("X")
    in_thread(lambda: b.engine.request_safe_state(x))
    end = time.monotonic() + 5
    while not b.engine.view().pending_stops:
        assert time.monotonic() < end
        time.sleep(0.001)


WHERE = (_at_its_last_read, _while_it_is_put_on_record, _while_the_link_paces_it)


@pytest.mark.parametrize("what", ["on", "setting"])
@pytest.mark.parametrize("held_up", WHERE)
def test_nothing_goes_out_once_a_safe_state_was_admitted(bench, held_up, what):
    a = bench.session("A")
    bench.engine.status(a)
    done: list = []
    held_up(bench, lambda: done.append(_admit_a_safe_state(bench)))
    assert isinstance(caught(lambda: bench.on(a) if what == "on" else bench.apply(a, volts=30)), Interrupted)
    assert done
    bench.settle()
    assert bench.writes(ON1) == bench.writes("CH1:VOLTage 30.0000") == 0
    assert bench.sim.on_history("CH1") == [] and bench.sim.setting("CH1")[0] == 5.0
    o = bench.engine.view().output("CH1")
    assert o.responsible is None and not o.uncertain


def test_a_change_cut_short_between_its_settings_asks_nothing_more_either(bench):
    """It makes way for the Safe State at once."""
    a = bench.session("A")
    bench.engine.status(a)
    bench.at("CH1:VOLTage 6.0000", lambda: bench.at(VOLTS, lambda: _admit_a_safe_state(bench)))   # as it is read back
    before = len(bench.sim.trace)
    assert isinstance(caught(lambda: bench.apply(a, volts=6, amps=0.2)), Interrupted)
    bench.settle()
    sent = [e.detail for e in bench.sim.trace[before:] if e.kind == "recv"]
    assert AMPS not in sent[sent.index("CH1:VOLTage 6.0000"):sent.index(OFF1)], sent


def test_nor_does_a_mode(load):
    a = load.session("A")
    load.engine.status(a)
    _while_the_link_paces_it(load, lambda: _admit_a_safe_state(load))
    assert isinstance(caught(lambda: load.set_load(a, mode="CR", level=80)), Interrupted)
    load.settle()
    assert load.sim.load_mode == "CC"


@pytest.mark.parametrize("held_up", WHERE)
def test_an_on_does_not_go_out_once_its_caller_stopped_waiting(bench, held_up):
    a, pause = bench.session("A"), Pause()
    bench.engine.status(a)
    held_up(bench, pause)
    out = caught(lambda: bench.on(a, timeout=0.5))
    assert pause.inside.is_set() and isinstance(out, (UncertainExecution, TimeoutError)), out
    pause.go.set()
    bench.settle()
    assert bench.writes(ON1) == 0
    o = bench.engine.view().output("CH1")
    assert o.responsible is None and not o.uncertain


@pytest.mark.parametrize("held_up", [None, _while_it_is_put_on_record])
def test_nor_do_the_settings_of_an_off_that_timed_out(bench, held_up):
    a, pause = bench.session("A"), Pause()
    bench.on(a)
    if held_up is None:                     # before anything of it was done
        bench.at(STATE, pause)
        bench.engine.submit_status(a)
    else:
        held_up(bench, pause)
    out = caught(lambda: bench.apply(a, on=False, volts=30, timeout=0.5))
    assert pause.inside.is_set() and isinstance(out, UncertainExecution) and "nothing else" in str(out)
    pause.go.set()
    bench.settle()
    assert not bench.sim.is_on("CH1")
    assert bench.writes("CH1:VOLTage 30.0000") == 0 and bench.sim.setting("CH1")[0] == 5.0
    assert not bench.engine.view().output("CH1").uncertain


def test_nor_does_its_mode(load):
    a, pause = load.session("A"), Pause()
    _while_it_is_put_on_record(load, pause)
    out = caught(lambda: load.set_load(a, on=False, mode="CV", timeout=0.5))
    assert pause.inside.is_set() and isinstance(out, UncertainExecution)
    pause.go.set()
    load.settle()
    assert load.sim.load_mode == "CC"
    assert load.writes(load.engine.profile.mode_write("CV")) == 0


# ---- a write past its last check is handed over first ---------------------------------------------------------------
def test_a_safe_state_before_the_last_check_still_stops_the_on(bench):
    a = bench.session("A")
    bench.engine.status(a)
    bench.around_last_check(before=lambda: bench.engine.request_safe_state(a))
    caught(lambda: bench.on(a))
    bench.engine.status(a)
    assert bench.writes(ON1) == 0


def _meanwhile(b, action) -> list:
    """Run `action` in another thread once the last check has let a write through, and give it time to get as far as it
    can: its (thread, out)."""
    started: list = []

    def start() -> None:
        started.append(in_thread(action))
        started[0][0].join(0.3)
    b.around_last_check(after=start)
    return started


def test_a_safe_state_asked_for_between_the_last_check_and_the_write_comes_after_the_write(bench):
    a = bench.session("A")
    bench.engine.status(a)
    started = _meanwhile(bench, lambda: bench.engine.request_safe_state(a))
    pending: list = []
    bench.at(ON1, lambda: pending.append(bench.engine.view().pending_stops))
    caught(lambda: bench.on(a))
    started[0][0].join(5)
    started[0][1][0].result(5)
    assert pending == [0]                           # not admitted while the ON was being handed over
    assert bench.sim.on_history("CH1") == [True, False]


def test_a_caller_that_stops_waiting_between_the_last_check_and_the_write_is_told_it_went_out(bench):
    a = bench.session("A")
    bench.engine.status(a)
    jobs: list = []
    real = bench.engine._submit
    bench.engine._submit = lambda job: (jobs.append(job), real(job))[1]
    started = _meanwhile(bench, lambda: (bench.engine._give_up(jobs[-1]), bench.writes(ON1)))
    got = caught(lambda: bench.on(a))
    started[0][0].join(5)
    # whichever was first, the end of the ON or the give-up: told that it is on, or that nobody waits to be told
    assert not isinstance(got, Exception) or isinstance(got, Interrupted) and "is on, but" in str(got)
    assert started[0][1][0][1] == 1                 # the give-up was admitted only after the ON had gone out


@pytest.mark.parametrize("clean", [True, False])
def test_a_session_ending_while_its_on_is_handed_over_has_it_switched_off(bench, clean):
    """Its program is told the ON was cut short, so it did not leave it on: it goes off, clean end or not."""
    a, pause, ended_in = bench.session(), Pause(), threading.Event()
    bench.engine.status(a)
    bench.around_last_check(after=pause)

    def after_on(cmd, _conn):      # the job goes on only once the end has been admitted
        if cmd == STATE and bench.sim.is_on("CH1") and not ended_in.is_set():
            ended_in.wait(5)
    bench.sim.hook = after_on
    t, out = in_thread(lambda: bench.on(a, timeout=20))
    assert pause.inside.wait(5)
    real = bench.engine._submit_end

    def submit_end(*args, **kw):
        try:
            return real(*args, **kw)
        finally:
            ended_in.set()
    bench.engine._submit_end = submit_end
    u, _ = in_thread(lambda: bench.engine.end_session(a, clean=clean))
    u.join(0.3)
    assert u.is_alive()                     # it waits for the ON that is being handed over
    pause.go.set()
    t.join(5)
    u.join(5)
    bench.sim.hook = None
    assert isinstance(out[0], Exception), out[0]
    bench.engine.status(bench.session("B"))
    assert bench.sim.on_history("CH1") == [True, False]


@pytest.mark.parametrize("what", ["letting go", "stopping the service"])
def test_these_wait_for_a_write_being_handed_over(bench, what):
    a, pause = bench.session(), Pause()
    bench.engine.status(a)
    bench.around_last_check(after=pause)
    t, _ = in_thread(lambda: bench.apply(a, volts=30, timeout=20))
    assert pause.inside.wait(5)
    u, _ = in_thread(lambda: bench.engine.release_control(a) if what == "letting go"
                     else bench.engine.stop_admitting("stopping"))
    u.join(0.3)
    assert u.is_alive()
    pause.go.set()
    t.join(5)
    u.join(5)
    assert bench.sim.setting("CH1")[0] == 30.0


# ---- a caller that stopped waiting ----------------------------------------------------------------------------------
def test_a_change_that_timed_out_before_it_started_is_not_done_later(bench):
    s = bench.session()
    with Hold(bench):
        with pytest.raises(TimeoutError, match="nothing was sent"):
            bench.on(s, timeout=0.1)
    bench.engine.status(s)
    assert not bench.sim.is_on("CH1") and bench.writes(ON1) == 0


def test_a_change_that_timed_out_while_running_says_it_may_take_effect(bench):
    """Held at the read after its ON went out: not decided yet when its caller stops waiting. (Held inside the
    write, the caller's giving up waits for the write, and the change may be decided by then: its caller is told
    what was decided, `test_interleavings`.)"""
    s = bench.session()
    release = threading.Event()

    def hold(cmd, _conn):
        if cmd == STATE and bench.sim.is_on("CH1"):
            release.wait(5)
    bench.sim.hook = hold
    try:
        with pytest.raises(UncertainExecution, match="may take effect"):
            bench.on(s, timeout=0.2)
    finally:
        release.set()


def test_an_off_whose_caller_gave_up_waiting_still_goes_out(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    with Hold(bench):
        with pytest.raises(UncertainExecution):
            bench.apply(a, on=False, timeout=0.1)
    bench.engine.status(a)
    assert not bench.sim.is_on("CH1")
