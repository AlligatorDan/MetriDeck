"""Third review, engine: what is in doubt stays in doubt until it provably cannot land, and nothing is decided for a
caller that stopped waiting, or by a record that never got written."""
from __future__ import annotations

import threading

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, Interrupted, UncertainExecution
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.sim import SimInstrument
from metrideck.outputs.wire import checked_stop_from

from .test_control_and_ends import Hold, _catch, _in_thread
from .test_engine import Bench
from .test_profile import _compile, _supply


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


def _lose_on(bench, a, ch="CH1"):
    """ON goes out and lands, and the link fails before its outcome is read."""
    bench.sim.fail(f"OUTPut {ch},ON", when="after", exc=OSError("cut"))
    assert isinstance(_catch(lambda: bench.on(a, ch)), UncertainExecution)


# ---- a report that never followed an ON is no proof of OFF ----------------------------------------------
def test_a_lost_on_and_a_lagging_report_do_not_make_a_confirmed_safe_state(bench):
    a = bench.session("A")
    bench.sim.lag("CH1", reads=10)
    bench.sim.ignore("OUTPut CH1,OFF", count=10)
    _lose_on(bench, a)
    assert bench.sim.is_on("CH1")
    r = {x.channel: x for x in bench.engine.safe_state(a).results}["CH1"]
    assert r.outcome != "confirmed"
    view = bench.engine.view().output("CH1")
    assert view.state != "off" and view.needs_off and view.contradicted


def test_a_late_on_inside_the_window_does_not_make_a_confirmed_safe_state(bench):
    a = bench.session("A")
    bench.engine.status(a)
    bench.sim.delay("OUTPut CH1,ON")
    bench.sim.fail("OUTPut CH1,ON", when="after", exc=OSError("cut"))
    assert isinstance(_catch(lambda: bench.on(a)), UncertainExecution)
    bench.sim.lag("CH1", reads=10)
    bench.sim.ignore("OUTPut CH1,OFF", count=10)
    bench.at("OUTPut CH1,OFF", bench.sim.run_delayed)
    result = {x.channel: x for x in bench.engine.safe_state(a).results}["CH1"]
    assert bench.sim.is_on("CH1")
    assert result.outcome != "confirmed"
    assert bench.engine.view().output("CH1").state != "off"


def test_a_lost_on_that_did_not_land_needs_a_persons_word_after_its_off(bench):
    """The report was never seen to follow that ON, so its OFF is no proof: a person confirms it."""
    a = bench.session("A")
    bench.engine.status(a)
    bench.sim.fail("OUTPut CH1,ON", when="before", exc=OSError("cut"))
    assert isinstance(_catch(lambda: bench.on(a)), UncertainExecution)
    result = {x.channel: x for x in bench.engine.safe_state(a).results}["CH1"]
    assert result.outcome == "unconfirmed"
    gen = bench.engine.view().output("CH1").off_generation
    bench.engine.acknowledge_off(a, "CH1", generation=gen)
    assert not bench.engine.view().output("CH1").needs_off


# ---- a load's mode is not changed while an ON may land, nor written when it is already so -------------
def test_a_mode_change_waits_for_no_on_in_doubt(load):
    a = load.session("A")
    p = load.engine.profile
    load.sim.delay(p.switch_command(LOAD_INPUT, True))
    _catch(lambda: load.engine.apply_load(a, load.auth(a), on=True))
    assert load.engine.view().output(LOAD_INPUT).contradicted
    load.at(p.mode_write("CR"), load.sim.run_delayed)
    out = _catch(lambda: load.engine.apply_load(a, load.auth(a), mode="CR", level=50))
    assert isinstance(out, UncertainExecution)
    assert load.sim.load_mode == "CC"
    assert load.writes(p.mode_write("CR")) == 0


def test_restoring_a_mode_it_already_has_writes_nothing(load):
    a = load.session("A")
    p = load.engine.profile
    load.engine.apply_load(a, load.auth(a), level=0.5, on=True)
    h = load.engine.begin_preserve(a, load.auth(a))
    load.engine.apply_load(a, load.auth(a), level=0.75)
    load.sim.delay(p.mode_write("CC"))
    assert load.engine.finish_preserve(a, h, normal=True).errors == ()
    assert load.writes(p.mode_write("CC")) == 0
    load.engine.apply_load(a, load.auth(a), mode="CR", level=80)
    load.sim.run_delayed()
    assert load.sim.load_mode == "CR"


# ---- preserved(): what the block switched off stays off, and an ON in doubt is a change ------------------
def test_a_restore_failing_early_switches_off_what_was_switched_off_then_on_in_the_block(bench):
    a = bench.session("A")
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", on=False)
    bench.on(a)
    bench.sim.fail("SYSTem:STATus?", when="before", exc=OSError("cut"))
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert report.errors
    assert not bench.sim.is_on("CH1")


def test_a_disrupted_restore_switches_off_what_was_switched_off_then_on_in_the_block(bench):
    a, x = bench.session("A"), bench.session("X")
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)
    bench.engine.apply(a, bench.auth(a), "CH1", on=False)
    bench.on(a)
    with Hold(bench):
        t, out = _in_thread(lambda: bench.engine.finish_preserve(a, h, normal=True))
        while bench.engine._queue.empty():
            threading.Event().wait(0.001)
        bench.engine.submit_apply(x, None, "CH2", on=False)
    t.join(5)
    assert out and out[0].errors
    assert not bench.sim.is_on("CH1")


def test_an_on_in_doubt_in_the_block_is_not_unchanged(bench):
    a = bench.session("A")
    bench.engine.status(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.sim.delay("OUTPut CH1,ON")
    _catch(lambda: bench.on(a))
    bench.engine.finish_preserve(a, h, normal=True)
    bench.sim.run_delayed()       # the late ON lands after the block
    assert bench.writes("OUTPut CH1,OFF") >= 1
    o = bench.engine.view().output("CH1")
    assert o.needs_off or o.contradicted


def test_a_finish_given_up_on_does_not_switch_on_after_its_record_is_written(bench):
    a = bench.session("A")
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)
    gate, inside = threading.Event(), threading.Event()

    def hold(records, latch):
        if any(r["uncertain"] for r in records):
            inside.set()
            gate.wait(5)
    bench.engine._on_state = hold
    t, out = _in_thread(lambda: bench.engine.finish_preserve(a, h, normal=True, timeout=0.1))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], UncertainExecution)
    gate.set()
    bench.engine.status(a)
    assert bench.sim.on_history("CH1")[-1] is False
    assert not bench.sim.is_on("CH1")


def test_an_on_does_not_go_out_once_a_safe_state_was_admitted_while_its_record_was_written(bench):
    a, x = bench.session("A"), bench.session("X")
    bench.engine.status(a)
    gate, inside = threading.Event(), threading.Event()

    def hold(records, latch):
        if any(r["uncertain"] for r in records) and not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.engine._on_state = hold
    t, out = _in_thread(lambda: bench.on(a))
    assert inside.wait(5)
    stop = bench.engine.request_safe_state(x)
    gate.set()
    t.join(5)
    assert isinstance(out[0], Interrupted)
    stop.result(10)
    assert bench.writes("OUTPut CH1,ON") == 0
    o = bench.engine.view().output("CH1")
    assert o.responsible is None and not o.uncertain


# ---- settings on a live output --------------------------------------------------------------------------
def test_off_with_settings_on_an_output_that_may_be_on_changes_no_setting(bench):
    """(Sixth review, R4: once lowered-first, now not at all: an OFF that is not proven is no OFF to change
    settings behind.)"""
    a = bench.session("A")
    bench.engine.apply(a, bench.auth(a), "CH1", amps=0.006)
    bench.sim.lag("CH1", reads=20)
    bench.sim.ignore("OUTPut CH1,OFF", count=10)
    _catch(lambda: bench.on(a))
    out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=20, amps=0.001))
    assert isinstance(out, UncertainExecution)
    assert bench.sim.setting("CH1") == (5.0, pytest.approx(0.006))


def test_settings_of_an_off_given_up_on_are_not_written(bench):
    a = bench.session("A")
    bench.on(a)
    with Hold(bench):
        out = _catch(lambda: bench.engine.apply(a, bench.auth(a), "CH1", on=False, volts=30, timeout=0.01))
        assert isinstance(out, UncertainExecution)
    bench.engine.status(a)
    assert not bench.sim.is_on("CH1")
    assert bench.sim.setting("CH1")[0] != 30.0


def test_a_setting_that_cannot_be_read_back_stays_in_doubt(bench):
    bench.engine.close()
    data = _supply()
    del data["commands"]["set_voltage"]["query"]
    data["commands"]["set_voltage"]["readback_verify"] = False
    p = _compile(data)
    sim = SimInstrument(p.profile)
    e = OutputEngine(p, sim.connect, instrument_id="mod", clock=bench.clock, sleep=bench.clock.sleep)
    try:
        a = e.open_session("A")
        sim.delay("CH1:VOLTage 30.0000")
        e.apply(a, e.auth(a), "CH1", volts=30)
        assert e.view().output("CH1").responsible is None
        out = _catch(lambda: e.apply(a, e.auth(a), "CH1", volts=1, on=True))
        assert isinstance(out, UncertainExecution)
        assert not sim.is_on("CH1")
    finally:
        e.close()


# ---- futures: an admitted OFF or Safe State cannot be called back --------------------------------------
def test_a_safe_state_cannot_be_cancelled(bench):
    a = bench.session("A")
    bench.on(a)
    with Hold(bench):
        f = bench.engine.request_safe_state(a)
        assert f.cancel() is False
    f.result(10)
    assert bench.engine.view().pending_stops == 0
    assert not bench.sim.is_on("CH1")


def test_an_off_cannot_be_cancelled(bench):
    a = bench.session("A")
    bench.on(a)
    with Hold(bench):
        f = bench.engine.submit_apply(a, None, "CH1", on=False)
        assert f.cancel() is False
    f.result(10)
    assert not bench.sim.is_on("CH1")


# ---- records: what is written and what is said ----------------------------------------------------------
def test_a_rearm_whose_session_ended_meanwhile_is_on_record_as_it_is_in_memory(bench):
    """It was decided before the session ended, and written down: it holds, and nothing needs writing again."""
    a = bench.session("A")
    stop = bench.engine.safe_state(a)
    gate, inside, disk = threading.Event(), threading.Event(), []

    def hold(records, latch):
        if latch and latch.get("latched") is False and not inside.is_set():
            inside.set()
            gate.wait(5)
        disk.append(latch)
    bench.engine._on_state = hold
    t, out = _in_thread(lambda: bench.engine.rearm(a, stop.revision))
    assert inside.wait(5)
    t2, _ = _in_thread(lambda: bench.engine.end_session(a, clean=False))
    threading.Event().wait(0.05)
    gate.set()
    t.join(5)
    t2.join(5)
    assert not bench.engine._rearm_unwritten
    assert bench.engine.view().latched is (disk[-1].get("latched") is not False)


def test_an_abnormal_end_says_its_record_failed(bench):
    a = bench.session("A")
    bench.on(a)

    def fail(records, latch):
        raise OSError("disk")
    bench.engine._on_state = fail
    out = _catch(lambda: bench.engine.end_session(a, clean=False))
    assert isinstance(out, DsoError) and "disk" in str(out)
    assert not bench.sim.is_on("CH1")


def test_a_restart_with_a_pending_safe_state_knows_the_inherited_on_before_it_switches_off():
    """The Safe State that was under way is done again only once what was inherited is known: its first record
    still has the ON that may land, and it does not confirm OFF while that ON could."""
    b = Bench()
    b.engine.close()
    writes, wrote = [], threading.Event()
    record = {"channel": "CH1", "session": "A", "pid": 1, "needs_off": False, "uncertain": True,
              "contradicted": False, "settings_uncertain": False}

    def on_state(records, latch):
        writes.append([r["channel"] for r in records])
        wrote.set()

    def inherited():
        wrote.wait(1.0)             # (a Safe State that runs before this is read has written by now)
        yield record
    e = OutputEngine(b.engine.profile, b.sim.connect, instrument_id="again", clock=b.clock, sleep=b.clock.sleep,
                     on_state=on_state, inherited=inherited(),
                     latch={"revision": 1, "pending": True, "by": "A", "at": 0.0})
    try:
        e.status(e.open_session("B"))
        assert writes and "CH1" in writes[0]
        assert {r.channel: r for r in e.view().last_stop.results}["CH1"].outcome != "confirmed"
    finally:
        e.close()


def test_a_stop_result_with_an_impossible_time_is_no_result():
    stop = checked_stop_from({"revision": 1, "by": "X", "at": 10 ** 400, "results": []}, ["CH1"])
    assert stop.revision == -1 and stop.failed


def test_a_restore_interrupted_during_its_last_on_does_not_report_it_restored(bench):
    a, x = bench.session("A"), bench.session("X")
    bench.on(a)
    h = bench.engine.begin_preserve(a, bench.auth(a))
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)
    bench.at("OUTPut CH1,ON", lambda: bench.engine.submit_apply(x, None, "CH2", on=False))
    report = bench.engine.finish_preserve(a, h, normal=True)
    assert report.errors and "cut short" in report.errors[0]
    assert not bench.sim.is_on("CH1")


def test_another_programs_off_is_a_new_demand_an_older_word_does_not_answer(bench):
    a, x = bench.session("A"), bench.session("X")
    bench.engine.apply(a, bench.auth(a), "CH3", on=False)
    old = bench.engine.view().output("CH3").off_generation
    bench.on(a, "CH3")
    bench.sim.ignore("OUTPut CH3,OFF", count=5)
    bench.engine.apply(x, None, "CH3", on=False)
    o = bench.engine.view().output("CH3")
    assert o.off_generation != old
    assert isinstance(_catch(lambda: bench.engine.acknowledge_off(a, "CH3", generation=old)), Exception)
    assert bench.engine.view().output("CH3").needs_off


def test_an_off_two_programs_demanded_is_a_barrier_for_both(bench):
    a, x = bench.session("A"), bench.session("X")
    bench.on(a, "CH3")
    bench.engine.apply(a, bench.auth(a), "CH3", on=False)
    bench.engine.apply(x, None, "CH3", on=False)
    for s in (a, x):
        assert isinstance(_catch(lambda s=s: bench.engine.apply(s, bench.auth(s), "CH1", on=True, renew=True)),
                          Exception)
    assert not bench.sim.is_on("CH1")
