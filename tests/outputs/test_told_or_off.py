"""Eighth review, batch 1 (engine): an ON its program was not told of goes off when the program ends, and only
such an ON; an OFF owed by a block that restores nothing is owed in the same step that ends the block; an OFF
with settings changes nothing while the output may be live at any of its checks; an output answered for again
after its program ended is switched off by the service, and the engine keeps working; a refused ON shows what
was read."""
from __future__ import annotations

import threading

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import Interrupted, ScopeTimeout, StaleDecision, UncertainExecution, VerificationFailed

from .test_control_and_ends import _catch
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


def _drain(bench):
    bench.engine.status(bench.session("C"))


def _end_at_cleanup(bench, a, *, clean: bool = True):
    """End `a` at the very moment its block's cleanup is about to be submitted."""
    e = bench.engine
    real, ends = e._submit_preserve_cleanup, []

    def first_end(snap):
        ends.append(e._submit_end(a, clean=clean))
        return real(snap)
    e._submit_preserve_cleanup = first_end
    return ends


# ---- T1: the OFF a block owes is owed in the step that ends the block -----------------------------------------
def test_a_restoration_that_times_out_owes_its_off_before_anything_else_can_end_the_session(bench):
    e, a = bench.engine, bench.session()
    h = e.begin_preserve(a, bench.auth(a))
    bench.on(a)
    inside, gate = threading.Event(), threading.Event()

    def hold(_cmd, _conn):
        if not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    e.submit_status(a)
    assert inside.wait(5)
    ends = _end_at_cleanup(bench, a)
    try:
        out = _catch(lambda: e.finish_preserve(a, h, normal=True, timeout=0.05))
    finally:
        gate.set()
    assert isinstance(out, ScopeTimeout), out
    assert ends
    _drain(bench)
    assert bench.sim.on_history("CH1") == [True, False], bench.sim.on_history("CH1")


def test_a_stale_restoration_owes_its_off_before_anything_else_can_end_the_session(bench):
    e, a = bench.engine, bench.session()
    h = e.begin_preserve(a, bench.auth(a))
    bench.on(a)
    e.apply(bench.session("B"), None, "CH2", on=False)          # the snapshot is stale from now on
    ends = _end_at_cleanup(bench, a)
    report = e.finish_preserve(a, h, normal=True, timeout=2)
    assert report.errors and ends
    _drain(bench)
    assert bench.sim.on_history("CH1") == [True, False], bench.sim.on_history("CH1")


# ---- T2: an OFF with settings changes nothing while the output may be live --------------------------------------
@pytest.mark.parametrize("false_offs, said", [(1, VerificationFailed), (2, UncertainExecution),
                                              (3, UncertainExecution)])
def test_an_off_with_settings_changes_nothing_if_any_check_reads_it_live(bench, false_offs, said):
    e, a, s = bench.engine, bench.session(), bench.sim
    bench.on(a)
    before = s.setting("CH1")
    s.ignore("OUTPut CH1,OFF", 10)
    for _ in range(false_offs):
        s.reply("SYSTem:STATus?", "0x00")
    out = _catch(lambda: e.apply(a, bench.auth(a), "CH1", on=False, volts=30, amps=0.9))
    assert isinstance(out, said), out
    assert s.setting("CH1") == before, s.setting("CH1")
    view = e.view().output("CH1")
    assert view.needs_off and view.responsible_session == a, view


# ---- T6: answered for again after its program ended -------------------------------------------------------------
@pytest.mark.parametrize("model", ["siglent-spd3303x", "siglent-sdl1020x"])
def test_an_output_answered_for_again_after_its_program_ended_is_switched_off_by_the_service(model):
    b = Bench(model)
    try:
        e, a, s = b.engine, b.session(), b.sim
        load = model == "siglent-sdl1020x"
        ch = LOAD_INPUT if load else "CH1"
        if load:
            e.apply_load(a, b.auth(a), on=True)
        else:
            b.on(a)
        s.ignore(e.profile.switch_command(ch, False), 1)
        q = e.profile.state_query(ch)
        s.reply(q, "0" if load else "0x00", count=2)    # two false OFFs: its program no longer answers for it
        hits, ends = [], []

        def hook(cmd, _conn):
            if cmd == q:
                hits.append(cmd)
                if len(hits) == 3:                      # it reads ON again: the program ends right then
                    ends.append(e._submit_end(a, clean=True))
        s.hook = hook
        f = (e.submit_apply_load(a, b.auth(a), on=False, mode="CR", level=50) if load
             else e.submit_apply(a, b.auth(a), ch, on=False, volts=30))
        assert isinstance(_catch(lambda: f.result(5)), UncertainExecution)
        assert ends
        ends[0].result(5)
        s.hook = None
        b.engine.status(b.session("C"))
        assert e._thread.is_alive()
        view = e.view().output(ch)
        assert not s.is_on(ch), (s.on_history(ch), view)
        assert view.state == "off" and not view.needs_off, view
    finally:
        b.engine.close()


# ---- T8, T9: the end and an ON whose job is still running --------------------------------------------------------
def _hold_after_on(bench):
    entered, go = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        if cmd == "SYSTem:STATus?" and bench.sim.is_on("CH1") and not entered.is_set():
            entered.set()
            go.wait(5)
    bench.sim.hook = hold
    return entered, go


@pytest.mark.parametrize("how", ["clean", "kept"])
def test_an_on_cut_short_after_it_went_out_goes_off_when_its_program_ends(how):
    """T8: the program was told it was cut short, not that it is on: it did not leave it on."""
    b = Bench()
    try:
        e = b.engine
        a = b.session(keep_outputs_on=how == "kept")
        entered, go = _hold_after_on(b)
        f = e.submit_apply(a, b.auth(a), "CH1", on=True)
        assert entered.wait(5)
        stop = e.submit_apply(b.session("B"), None, "CH2", on=False)
        go.set()
        assert isinstance(_catch(lambda: f.result(5)), Interrupted)
        stop.result(5)
        e.end_session(a, clean=how == "clean")
        _drain(b)
        assert b.sim.on_history("CH1") == [True, False], b.sim.on_history("CH1")
    finally:
        b.engine.close()


def test_an_on_told_to_its_program_later_is_left_on_at_a_clean_end(bench):
    """T8: once the program has been told how it is, a clean end leaves it."""
    e, a = bench.engine, bench.session()
    entered, go = _hold_after_on(bench)
    f = e.submit_apply(a, bench.auth(a), "CH1", on=True)
    assert entered.wait(5)
    e.submit_apply(bench.session("B"), None, "CH2", on=False)
    go.set()
    assert isinstance(_catch(lambda: f.result(5)), Interrupted)
    bench.sim.hook = None
    e.apply(a, bench.auth(a), "CH1", on=True, renew=True)       # on again, and told so
    e.end_session(a, clean=True)
    _drain(bench)
    assert bench.sim.is_on("CH1"), bench.sim.on_history("CH1")


def test_a_redundant_on_cut_short_by_a_clean_end_leaves_the_earlier_on(bench):
    """T9: nothing went out for it, and the ON before it was told."""
    e, a, s = bench.engine, bench.session(), bench.sim
    bench.on(a)
    entered, go = _hold_after_on(bench)
    f = e.submit_apply(a, bench.auth(a), "CH1", on=True)
    assert entered.wait(5)
    end = e._submit_end(a, clean=True)
    go.set()
    _catch(lambda: f.result(5))
    end.result(5)
    s.hook = None
    _drain(bench)
    assert s.on_history("CH1") == [True], s.on_history("CH1")


def test_an_on_that_went_out_and_was_not_told_goes_off_if_its_program_ended_meanwhile(bench):
    """S8, still: an end admitted while its ON is being verified."""
    e, a, s = bench.engine, bench.session(), bench.sim
    entered, go = _hold_after_on(bench)
    f = e.submit_apply(a, bench.auth(a), "CH1", on=True)
    assert entered.wait(5)
    end = e._submit_end(a, clean=True)
    go.set()
    _catch(lambda: f.result(5))
    end.result(5)
    s.hook = None
    _drain(bench)
    assert s.on_history("CH1") == [True, False], s.on_history("CH1")


# ---- T12: a refused ON shows what was read ------------------------------------------------------------------
def test_an_on_refused_for_other_settings_shows_the_settings_it_read(bench):
    e, a, s = bench.engine, bench.session(), bench.sim
    e.apply(a, bench.auth(a), "CH1", volts=6, amps=0.5)
    assert e.view().output("CH1").v_set == 6
    s.connect().write("CH1:VOLTage 30")                         # somebody else, not through the engine
    out = _catch(lambda: e.apply(a, bench.auth(a), "CH1", on=True, expect_volts=6, expect_amps=0.5))
    assert isinstance(out, StaleDecision), out
    assert e.view().output("CH1").v_set == 30, e.view().output("CH1")
    assert not s.is_on("CH1")
