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


# ---- V9 --------------------------------------------------------------------------------------------------------
def test_a_rollback_that_did_not_take_is_in_the_report(bench):
    e, a, s = bench.engine, bench.session(), bench.sim
    for ch in ("CH1", "CH2"):
        bench.on(a, ch)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)

    def arm():
        s.ignore(OFF1, 10)
        s.ignore("OUTPut CH2,ON", 1)
    bench.at("OUTPut CH1,ON", arm)
    report = e.finish_preserve(a, h, normal=True)
    assert s.is_on("CH1")
    assert any("CH2" in line for line in report.errors), report.errors
    assert any("CH1" in line and "may still be ON" in line for line in report.errors), report.errors


def test_a_rollback_only_a_person_can_confirm_says_so(bench):
    """CH2's restoration ON is ignored: it read OFF after an ON went out, so its OFF is no proof either."""
    e, a, s = bench.engine, bench.session(), bench.sim
    for ch in ("CH1", "CH2"):
        bench.on(a, ch)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)
    bench.at("OUTPut CH1,ON", lambda: s.ignore("OUTPut CH2,ON", 1))
    report = e.finish_preserve(a, h, normal=True)
    assert not s.is_on("CH1")
    assert e.view().output("CH2").needs_word() and e.view().output("CH2").needs_off
    assert any("CH2" in line and "confirm" in line for line in report.errors), report.errors


def test_a_stale_blocks_off_only_a_person_can_confirm_is_in_the_report(bench):
    e, a = bench.engine, bench.session()
    h = e.begin_preserve(a, bench.auth(a))
    bench.on(a, "CH3")                                  # cannot report itself
    e.apply(bench.session("B"), None, "CH2", on=False)
    report = e.finish_preserve(a, h, normal=True)
    assert any("CH3" in line and "confirm" in line for line in report.errors), report.errors


def test_a_restoration_cut_short_says_what_it_could_not_switch_off_again(bench):
    e, a, s = bench.engine, bench.session(), bench.sim
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)

    def cut():
        s.ignore(OFF1, 10)
        _catch(lambda: e.submit_apply(bench.session("B"), None, "CH2", on=False))
    bench.at("OUTPut CH1,ON", cut)
    report = e.finish_preserve(a, h, normal=True)
    assert any("CH1" in line and "may still be ON" in line for line in report.errors), report.errors


def test_a_failed_on_ends_the_restoration_there(bench):
    """S2: what went on again is switched off once, and the restoration is not then taken for one that is done, even
    if its program ends meanwhile."""
    e, a, s = bench.engine, bench.session(), bench.sim
    for ch in ("CH1", "CH2"):
        bench.on(a, ch)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)
    offs, ends = [], []

    def hook(cmd, _conn):
        if cmd == "OUTPut CH2,ON":
            s.ignore(OFF1, 10)
            offs.append("from here")
        elif cmd == OFF1 and offs:
            offs.append(cmd)
            if not ends:
                ends.append(e._submit_end(a, clean=True))
                offs.append("ended")
    s.ignore("OUTPut CH2,ON", 1)
    s.hook = hook
    report = e.finish_preserve(a, h, normal=True)
    lines = [line for line in report.errors if "CH1" in line]
    assert len(lines) == 1 and "may still be ON" in lines[0], report.errors
    assert not any("cut short" in line for line in report.errors), report.errors
    assert [(r.channel, r.outcome) for r in ends[0].result(5)][0] == ("CH1", "failed")


def test_an_end_just_after_nothing_had_to_be_restored_leaves_what_was_told(bench, monkeypatch):
    """S3: either the restoration had nothing to do and is done, or it was cut short: never both."""
    e, a = bench.engine, bench.session()
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    real, ends = e._retire_restoration, []

    def retire(job, **kw):
        if not ends:
            ends.append(e._submit_end(a, clean=True))
        return real(job, **kw)
    monkeypatch.setattr(e, "_retire_restoration", retire)
    report = e.finish_preserve(a, h, normal=True)
    results = ends[0].result(5)
    assert not report.errors and results == [] and bench.sim.on_history("CH1") == [True]


def test_an_end_just_before_nothing_had_to_be_restored_is_not_told_that_all_is_well(bench, monkeypatch):
    e, a = bench.engine, bench.session()
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    real, ends = e._differs, []

    def differs(ch, *saved_and_now):
        if ch == "CH2":                             # the last thing it looks at, after its last checkpoint
            ends.append(e._submit_end(a, clean=True))
        return real(ch, *saved_and_now)
    monkeypatch.setattr(e, "_differs", differs)
    report = e.finish_preserve(a, h, normal=True)
    assert len(ends) == 1 and [(r.channel, r.outcome) for r in ends[0].result(5)] == [("CH1", "confirmed")]
    assert report.errors == ("restoring was cut short: its program ended",)


def test_a_restoration_that_failed_just_as_its_caller_gave_up_says_how(bench, monkeypatch):
    """What it decided is what it says, also when that is a list of errors."""
    e, a = bench.engine, bench.session()
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)
    bench.sim.ignore(OFF1, 10)
    real, give_up, gave_up = e._retire_restoration, e._give_up, threading.Event()

    def retire(job, **kw):
        gave_up.wait(5)
        return real(job, **kw)

    def giving_up(job):
        try:
            return give_up(job)
        finally:
            gave_up.set()
    monkeypatch.setattr(e, "_retire_restoration", retire)
    monkeypatch.setattr(e, "_give_up", giving_up)
    report = e.finish_preserve(a, h, normal=True, timeout=0.5)
    assert gave_up.is_set() and any(line.startswith("CH1") for line in report.errors), report.errors


def test_nothing_goes_on_again_if_one_could_not_be_restored(bench, monkeypatch):
    """S5: known before the first ON, not after it."""
    e, a = bench.engine, bench.session()
    for ch in ("CH1", "CH2"):
        bench.on(a, ch)
    real = e._read_saved
    monkeypatch.setattr(e, "_read_saved", lambda ch: {} if ch == "CH2" else real(ch))
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)
    report = e.finish_preserve(a, h, normal=True)
    assert any("CH2 was not switched back on" in line for line in report.errors), report.errors
    assert bench.sim.on_history("CH1") == [True, False] and bench.sim.on_history("CH2") == [True, False]


def test_what_a_safe_state_was_left_to_switch_off_is_in_the_report(bench):
    """The restoration sends nothing more once a Safe State waits, and says so."""
    e, a, stops = bench.engine, bench.session(), []
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)
    bench.at("OUTPut CH1,ON", lambda: stops.append(e.request_safe_state(bench.session("B"))))
    report = e.finish_preserve(a, h, normal=True)
    assert any("CH1" in line and "Safe State" in line for line in report.errors), report.errors
    assert stops[0].result(5).results[0].outcome == "confirmed" and not bench.sim.is_on("CH1")
