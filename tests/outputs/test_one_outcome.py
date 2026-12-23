"""Tenth review: the end of a program has one outcome, given to whoever asks for it (V2), and every OFF a
restoration sends is reported if it is not confirmed (V9)."""
from __future__ import annotations

import threading

import pytest

from metrideck.errors import UncertainExecution
from metrideck.outputs import engine as engine_module
from metrideck.outputs.driver import LocalBackend, SupplyDriver

from .test_control_and_ends import _catch
from .test_engine import Bench

OFF1 = "OUTPut CH1,OFF"


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


def _hold_off(bench):
    entered, go = threading.Event(), threading.Event()

    def pause():
        entered.set()
        go.wait(5)
    bench.at(OFF1, pause)
    return entered, go


# ---- V2 --------------------------------------------------------------------------------------------------------
def test_ending_again_waits_for_the_end_under_way_and_says_what_it_says(bench):
    e, a = bench.engine, bench.session()
    bench.on(a)
    bench.sim.ignore(OFF1, 10)
    entered, go = _hold_off(bench)
    try:
        with pytest.raises(Exception):
            e.end_session(a, clean=False, timeout=0.1)
        assert entered.wait(5)
        with pytest.raises(Exception):                  # still under way: not "nothing to switch off"
            e.end_session(a, clean=False, timeout=0.1)
    finally:
        go.set()
    again = e.end_session(a, clean=False, timeout=5)
    assert [(r.channel, r.outcome) for r in again] == [("CH1", "failed")]


def test_ending_again_after_all_is_done_gives_the_same_outcome(bench):
    e, a = bench.engine, bench.session()
    bench.on(a)
    first = e.end_session(a, clean=False)
    assert [(r.channel, r.outcome) for r in first] == [("CH1", "confirmed")]
    assert a not in e._sessions                         # forgotten, its outcome is not
    assert e.end_session(a, clean=False) == first


def test_stopping_the_service_waits_for_an_end_under_way(bench):
    e, a = bench.engine, bench.session()
    bench.on(a)
    entered, go = _hold_off(bench)
    with pytest.raises(Exception):
        e.end_session(a, clean=False, timeout=0.1)
    assert entered.wait(5)
    done = []
    t = threading.Thread(target=lambda: done.append(e.end_all_sessions(timeout=5)), daemon=True)
    t.start()
    t.join(0.3)
    assert not done, "it returned while the OFF was still on its way"
    go.set()
    t.join(5)
    assert done == [[]] and not bench.sim.is_on("CH1")


def test_an_end_under_way_is_never_forgotten_however_many_programs_come_and_go(bench, monkeypatch):
    """S6: only an outcome that exists makes room for newer ones."""
    monkeypatch.setattr(engine_module, "_ENDS_KEPT", 3)
    e, a = bench.engine, bench.session()
    bench.on(a)
    entered, go = _hold_off(bench)
    with pytest.raises(Exception):
        e.end_session(a, clean=False, timeout=0.1)
    assert entered.wait(5)
    others = [e._submit_end(bench.session(f"s{n}"), clean=True) for n in range(8)]
    assert a in e._ends
    go.set()
    for f in others:
        f.result(5)
    assert [(r.channel, r.outcome) for r in e.end_session(a, clean=False, timeout=5)] == [("CH1", "confirmed")]
    for n in range(8):
        e.end_session(bench.session(f"t{n}"), clean=True)
    assert len(e._ends) == 3


def test_an_end_that_left_something_open_is_remembered_as_long_as_that_is(bench, monkeypatch):
    """Its OFF failed: whoever asks, however much later, is not told that there was nothing to switch off."""
    monkeypatch.setattr(engine_module, "_ENDS_KEPT", 3)
    e, a = bench.engine, bench.session()
    bench.on(a)
    bench.sim.ignore(OFF1, 10)
    first = e.end_session(a, clean=False)
    assert [(r.channel, r.outcome) for r in first] == [("CH1", "failed")]
    for n in range(8):
        e.end_session(bench.session(f"s{n}"), clean=True)
    assert e.end_session(a, clean=False) == first and len(e._ends) <= 4


def test_what_was_never_a_session_ends_with_nothing(bench):
    assert bench.engine.end_session("nobody", clean=True) == []


# ---- the same for a program's own side: whoever closes again gets the first outcome (Neon, 2e) ------------------
def _driver(bench) -> SupplyDriver:
    return SupplyDriver(bench.profile, LocalBackend(bench.engine, name="A", owns_engine=False), sim=bench.sim)


@pytest.fixture(params=["backend", "driver"])
def program(request, bench):
    """A program that switched CH1 on, and how it closes; its OFF does not take."""
    d = _driver(bench)
    d.apply_output("CH1", on=True)
    bench.sim.ignore(OFF1, 10)
    return d if request.param == "driver" else d._backend


def test_closing_again_says_what_the_first_close_said(program):
    first = program.close(clean=False)
    assert [(r.channel, r.outcome) for r in first] == [("CH1", "failed")]
    assert program.close() == first and program.close(clean=False) == first


def test_closing_from_a_second_thread_waits_for_the_first(bench, program):
    entered, go = _hold_off(bench)
    out: dict[int, object] = {}
    threads = [threading.Thread(target=lambda i=i: out.__setitem__(i, _catch(lambda: program.close(clean=False))),
                                daemon=True) for i in (0, 1)]
    threads[0].start()
    assert entered.wait(5)
    threads[1].start()
    threads[1].join(0.2)
    assert not out, "the second said something while the first was under way"
    go.set()
    for t in threads:
        t.join(5)
    assert [(r.channel, r.outcome) for r in out[0]] == [("CH1", "failed")] and out[1] == out[0]


def test_a_close_that_failed_fails_the_same_way_again(bench, program, monkeypatch):
    failure = UncertainExecution("not done in time")

    def end_session(*_a, **_kw):
        raise failure
    monkeypatch.setattr(bench.engine, "end_session", end_session)
    for _ in range(2):
        with pytest.raises(UncertainExecution, match="not done in time"):
            program.close()


def test_a_close_that_was_interrupted_does_not_claim_that_all_is_well(bench, program, monkeypatch):
    """Ctrl+C while it closes: that is not raised at the next close, but neither is nothing said."""
    def end_session(*_a, **_kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(bench.engine, "end_session", end_session)
    with pytest.raises(KeyboardInterrupt):
        program.close()
    with pytest.raises(UncertainExecution, match="interrupted"):
        program.close()


def test_a_block_that_closed_itself_ends_with_its_own_exception(bench, monkeypatch):
    def end_session(*_a, **_kw):
        raise UncertainExecution("not done in time")
    d = _driver(bench)
    monkeypatch.setattr(bench.engine, "end_session", end_session)
    with pytest.raises(ZeroDivisionError):
        with d:
            _catch(d.close)
            raise ZeroDivisionError


def test_a_local_driver_that_was_dropped_still_says_what_its_end_did(bench):
    d = _driver(bench)
    d.apply_output("CH1", on=True)
    d.abandon()
    assert not bench.sim.is_on("CH1")
    assert [(r.channel, r.outcome) for r in d.close()] == [("CH1", "confirmed")]
