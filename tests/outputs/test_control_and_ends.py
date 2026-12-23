"""Who may change an instrument, and what is owed when a program ends, is overridden, or a request goes wrong: an OFF
that was asked for is never lost, somebody answers for it until it is confirmed, and control is not handed on while
anything is still open."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import (
    ControlDenied,
    DsoError,
    NotInControl,
    ScopeTimeout,
    StaleDecision,
    UncertainExecution,
    VerificationFailed,
)
from metrideck.outputs import engine as engine_module
from metrideck.outputs.driver import LocalBackend, SupplyDriver

from .rig import ENDS, LOAD_OFF, OFF1, OFF3, STATE, Hold, caught, in_thread


# ---- override -------------------------------------------------------------------------------------------------------
def test_override_keeps_what_it_must_switch_off_even_if_the_other_closes_cleanly_meanwhile(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    epoch = bench.engine.view().epoch
    with Hold(bench):
        t, out = in_thread(lambda: bench.engine.override(b, expected_controller=a, expected_epoch=epoch))
        while bench.engine.view().epoch == epoch:
            threading.Event().wait(0.01)
        ended = bench.engine._submit_end(a, clean=True)
    t.join(10)
    ended.result(10)
    result = out[0]
    assert not bench.sim.is_on("CH1") and result.granted and bench.engine.view().controller == b


def test_override_does_not_hand_over_control_while_an_off_failed(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    bench.sim.ignore(OFF1, count=4)
    result = bench.override(b, a)
    assert not result.granted and result.open == ("CH1",) and bench.sim.is_on("CH1")
    assert bench.engine.view().controller is None
    with pytest.raises(ControlDenied):
        bench.on(b, "CH2")


def test_override_waits_for_a_persons_word_on_an_output_that_cannot_report(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH3")
    result = bench.override(b, a)
    assert not result.granted and result.open == ("CH3",)
    for s, kw in ((a, {"renew": True}), (b, {})):           # neither takes control back, nor gets it
        with pytest.raises(ControlDenied, match="CH3"):
            bench.on(s, **kw)
    assert not bench.sim.is_on("CH1")
    bench.engine.acknowledge_off(b, "CH3")
    bench.on(b)
    assert bench.sim.is_on("CH1")


def test_override_of_a_restarted_engine_is_stale(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    with pytest.raises(NotInControl, match="restarted"):
        bench.engine.override(b, expected_controller=a, expected_epoch=bench.engine.view().epoch,
                              expected_incarnation="an-older-one")
    assert bench.sim.is_on("CH1")


def test_an_override_is_not_granted_if_somebody_switched_off_after_it_was_admitted(bench):
    a, x, d = bench.session("A"), bench.session("X"), bench.session("D")
    bench.on(a)
    epoch = bench.engine.view().epoch
    with Hold(bench):
        t, out = in_thread(lambda: bench.engine.override(x, expected_controller=a, expected_epoch=epoch))
        while bench.engine.view().epoch == epoch:
            pass
        off = bench.engine.submit_apply(d, None, "CH2", on=False)
    t.join(10)
    off.result(10)
    assert not out[0].granted and out[0].why
    assert bench.engine.view().controller is None
    assert not bench.sim.is_on("CH1"), "what it had to switch off is off all the same"


def test_an_override_whose_deadline_passed_before_it_was_admitted_changes_nothing(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    v = bench.engine.view()
    out = caught(lambda: bench.engine.override(b, expected_controller=v.controller, expected_epoch=v.epoch,
                                               deadline=time.perf_counter() - 0.01))
    assert isinstance(out, ScopeTimeout), out
    assert bench.sim.is_on("CH1") and bench.engine.view().controller == a


def test_an_override_whose_deadline_passes_while_it_switches_off_hands_nothing_over(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    v = bench.engine.view()
    inside, gate = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        if cmd == OFF1 and not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    t, out = in_thread(lambda: bench.engine.override(b, expected_controller=v.controller, expected_epoch=v.epoch,
                                                      deadline=time.perf_counter() + 0.1))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], UncertainExecution), out[0]
    gate.set()
    bench.engine.status(b)
    assert not bench.sim.is_on("CH1")              # the OFF it admitted in time still went out
    assert bench.engine.view().controller is None   # but control was not handed over after its time


def test_an_override_whose_caller_gave_up_waiting_hands_nothing_over(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH1")
    epoch = bench.engine.view().epoch
    with Hold(bench):
        with pytest.raises(DsoError):
            bench.engine.override(b, expected_controller=a, expected_epoch=epoch, timeout=0.1)
    bench.engine.status(b)
    assert bench.engine.view().controller != b
    assert not bench.sim.is_on("CH1")                       # what it asked to switch off went off all the same


# ---- whom an owed OFF binds -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("ch3", ["was on", "is unknown"])
def test_after_a_safe_state_ch3_must_be_confirmed_before_anything_changes(bench, ch3):
    a = bench.session("A")
    if ch3 == "was on":
        bench.on(a, "CH3")
    bench.engine.rearm(a, bench.engine.safe_state(a).revision)
    with pytest.raises(ControlDenied, match="CH3.*confirm-off"):    # also for the program that was in control
        bench.on(a)
    assert not bench.sim.is_on("CH1")
    bench.engine.acknowledge_off(a, "CH3", generation=bench.generation("CH3"))
    bench.on(a)
    assert bench.sim.is_on("CH1")


def test_a_program_that_switched_its_own_output_off_may_go_on_with_the_others(bench):
    a = bench.session("A")
    bench.on(a, "CH3")
    bench.off(a, "CH3")      # its own OFF: it answers for CH3 itself
    bench.on(a, "CH1")
    assert bench.sim.is_on("CH1")


def test_a_confirmation_overtaken_by_a_newer_safe_state_is_refused(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH3")
    bench.off(a, "CH3")
    seen = bench.generation("CH3")
    with Hold(bench):
        t, out = in_thread(lambda: bench.engine.acknowledge_off(a, "CH3", generation=seen))
        while bench.engine._queue.empty():
            pass
        stop = bench.engine.request_safe_state(b)
    t.join(10)
    revision = stop.result(10).revision
    assert isinstance(out[0], StaleDecision)
    bench.engine.rearm(a, revision)
    with pytest.raises(ControlDenied, match="CH3"):
        bench.on(a, "CH1")
    bench.engine.acknowledge_off(a, "CH3", generation=bench.generation("CH3"))
    bench.on(a, "CH1")


def test_a_failed_off_of_an_output_nobody_answers_for_blocks_changes(bench):
    bench.sim.press("CH1", True)                    # on from the front panel
    a, b = bench.session("A"), bench.session("B")
    bench.sim.ignore(OFF1, count=2)
    with pytest.raises(VerificationFailed):
        bench.off(a)
    with pytest.raises(ControlDenied, match="CH1"):
        bench.on(b, "CH2")
    bench.off(a)
    bench.on(b, "CH2")


NAMES = ["A", "<script>", "<override>", "<safe_state>", "<several>", "previous-service", "", "#1"]


@pytest.mark.parametrize("name", NAMES)
def test_an_override_that_did_not_take_binds_the_program_it_was_taken_from(bench, name):
    a, other = bench.session(name), bench.session("B")
    bench.on(a)
    bench.off_fails(a, 20)                              # its own OFF
    taken = bench.override(other, a)
    assert not taken.granted
    before = bench.sim.setting("CH1")
    with pytest.raises(ControlDenied):
        bench.apply(a, volts=30, renew=True)
    assert bench.sim.setting("CH1") == before


@pytest.mark.parametrize("name", NAMES)
def test_a_programs_own_off_that_did_not_take_binds_the_others_and_not_itself(bench, name):
    a, other = bench.session(name), bench.session("B")
    bench.on(a)
    bench.off_fails(a)
    bench.apply(a, volts=6)           # its own: it may go on (it answers for it)
    with pytest.raises(ControlDenied):
        bench.apply(other, volts=30)


@pytest.mark.parametrize("first, second", [("A", "B"), ("<a>", "<b>"), ("A", "<b>"), ("<a>", "B"), ("A", "A")])
def test_an_off_two_programs_asked_for_binds_both(bench, first, second):
    a, other = bench.session(first), bench.session(second)
    bench.on(a)
    for s in (a, other):
        bench.off_fails(s, 10)
    for s in (a, other):
        with pytest.raises(ControlDenied):
            bench.apply(s, volts=30, renew=True)


@pytest.mark.parametrize("first", ["X", "A"])
def test_an_off_of_ones_own_does_not_take_the_place_of_one_that_did_not_hold(bench, first):
    """CH1 went off, and is on again. Before anybody saw that, a program asks for OFF itself and gets no answer. The OFF
    before it did not work, so it binds everybody: nothing is set on the output while it is on."""
    e, a, x = bench.engine, bench.session("A"), bench.session("X")
    s = {"A": a, "X": x}[first]
    bench.on(s)
    bench.off(s)
    bench.sim.press("CH1", True)
    if first == "X":
        e.end_session(x, clean=True)
    bench.sim.ignore(OFF1)
    bench.sim.fail(STATE, when="reply", exc=ScopeTimeout("no answer"))
    assert isinstance(caught(lambda: bench.off(a)), DsoError)
    assert bench.sim.is_on("CH1")
    live = []
    bench.sim.hook = lambda cmd, _conn: live.append(cmd) if cmd.startswith("CH1:VOLTage ") and bench.sim.is_on("CH1") \
        else None
    caught(lambda: bench.apply(a, volts=30))
    e.status(a, measure=False)
    assert not live and not bench.sim.is_on("CH1")


def test_another_programs_off_is_a_new_demand_an_older_word_does_not_answer(bench):
    a, x = bench.session("A"), bench.session("X")
    bench.off(a, "CH3")
    old = bench.generation("CH3")
    bench.on(a, "CH3")
    bench.sim.ignore(OFF3, count=5)
    bench.off(x, "CH3")
    assert bench.generation("CH3") != old
    assert isinstance(caught(lambda: bench.engine.acknowledge_off(a, "CH3", generation=old)), Exception)
    assert bench.engine.view().output("CH3").needs_off


def test_an_off_two_programs_demanded_is_a_barrier_for_both(bench):
    a, x = bench.session("A"), bench.session("X")
    bench.on(a, "CH3")
    bench.off(a, "CH3")
    bench.off(x, "CH3")
    for s in (a, x):
        assert isinstance(caught(lambda s=s: bench.on(s, renew=True)), Exception)
    assert not bench.sim.is_on("CH1")


@pytest.mark.parametrize("first", ["its own OFF", "the override"])
def test_an_overrides_off_binds_the_program_it_was_taken_from_whatever_else_asked_for_it(bench, first):
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    taken: list = []
    admitted = threading.Event()
    e.add_listener(lambda v: admitted.set() if v.controller is None else None)

    def take() -> None:
        taken.append(bench.override(other, a))
    t = threading.Thread(target=take)

    def meanwhile() -> None:
        if first == "its own OFF":
            t.start()
            assert admitted.wait(5)
        else:
            e.submit_apply(a, None, "CH1", on=False)
        bench.sim.reply(STATE, "0x00")
    bench.at(OFF1, meanwhile)
    bench.sim.ignore(OFF1, 50)
    if first == "its own OFF":
        assert isinstance(caught(lambda: bench.apply(a, on=False, volts=6)), DsoError)
    else:
        t.start()
    t.join(10)
    bench.settle()
    assert not taken[0].granted and taken[0].open == ("CH1",)
    with pytest.raises(ControlDenied):
        bench.apply(a, volts=30, renew=True)
    assert bench.sim.setting("CH1")[0] == 5 and bench.sim.is_on("CH1")


def test_an_imposed_off_binds_everybody_also_where_a_personal_one_is_already_owed(bench):
    """However the personal demand got there: whoever imposes an OFF when it runs makes it everybody's."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.off_fails(a)
    assert e._outputs["CH1"].off.exempt == a
    bench.sim.ignore(OFF1, 50)
    other = bench.session("B")
    job = engine_module._Job(engine_module.OFF, "override", lambda _j: e._switch_off_verified("CH1"), None, other)
    assert e._submit(job).result(10).outcome == "failed"
    assert e._outputs["CH1"].off.exempt is None


# ---- an output that nobody answered for -----------------------------------------------------------------------------
def _left_on(bench):
    e, x = bench.engine, bench.session("X")
    bench.on(x)
    e.end_session(x, clean=True)
    assert bench.sim.is_on("CH1") and e.view().output("CH1").responsible is None


@pytest.mark.parametrize("clean", [True, False])
def test_an_off_that_did_not_take_on_an_output_nobody_answered_for_is_sent_again_at_the_end(bench, clean):
    e = bench.engine
    _left_on(bench)
    a = bench.session("A")
    bench.off_fails(a)
    results = e.end_session(a, clean=clean)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]
    assert not bench.sim.is_on("CH1")


def test_the_off_before_a_mode_change_of_a_load_nobody_answered_for_is_sent_again_at_the_end(load):
    e, x, a = load.engine, load.session("X"), load.session("A")
    load.set_load(x, on=True)
    e.end_session(x, clean=True)
    load.sim.ignore(LOAD_OFF, 2)
    assert isinstance(caught(lambda: load.set_load(a, mode="CR", level=10)), VerificationFailed)
    assert load.sim.is_on(LOAD_INPUT)
    assert [(r.channel, r.outcome) for r in e.end_session(a, clean=True)] == [(LOAD_INPUT, "confirmed")]
    assert not load.sim.is_on(LOAD_INPUT)


def test_an_override_takes_over_an_off_that_did_not_take_on_an_output_nobody_answered_for(bench):
    e = bench.engine
    _left_on(bench)
    a, other = bench.session("A"), bench.session("B")
    bench.apply(a, "CH2", volts=6)           # A controls it
    bench.off_fails(a)
    assert not e.release(a)                             # something it answers for may be on
    taken = bench.override(other, a)
    assert taken.granted and not bench.sim.is_on("CH1")


def test_an_off_that_took_leaves_nobody_answering(bench):
    e = bench.engine
    _left_on(bench)
    a = bench.session("A")
    bench.off(a)
    view = e.view().output("CH1")
    assert view.state == "off" and view.responsible is None and not view.needs_off
    assert e.release(a)


# ---- an OFF goes out, whatever is wrong with what was asked for with it ---------------------------------------------
def test_an_off_that_cannot_reach_the_instrument_is_still_owed_after_a_clean_end(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.link.drop("test: the cable")
    bench.sim.fail("*IDN?", when="before", exc=OSError("cable"), count=1)
    with pytest.raises(DsoError):
        bench.off(a)
    assert bench.sim.is_on("CH1")
    results = bench.engine.end_session(a, clean=True)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")] and not bench.sim.is_on("CH1")


@pytest.mark.parametrize("volts", [99.0, 10 ** 400], ids=["over the limit", "too big for a float"])
def test_off_goes_out_even_with_a_setting_that_is_refused(bench, volts):
    a = bench.session("A")
    bench.on(a)
    with pytest.raises(ValueError, match="switched off"):
        bench.apply(a, on=False, volts=volts)
    assert not bench.sim.is_on("CH1")


def test_off_goes_out_even_when_its_settings_are_not_this_programs_to_change(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    with pytest.raises(NotInControl, match="switched off"):
        bench.apply(b, volts=1.0, on=False)
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] != 1.0


def test_a_load_off_with_a_level_too_big_for_a_float_still_switches_off(load):
    a = load.session("A")
    load.set_load(a, on=True)
    out = caught(lambda: load.set_load(a, on=False, mode="CC", level=10**400))
    assert isinstance(out, ValueError)
    assert not load.sim.is_on(LOAD_INPUT)


# ---- what a program asked for last is what counts -------------------------------------------------------------------
HOWS = ("ignored", "lost")


def _off_fails(b, a, how) -> None:
    if how == "ignored":
        return b.off_fails(a)
    supply = b.profile.archetype != "electronic_load"
    b.sim.fail(OFF1 if supply else LOAD_OFF, when="before", exc=DsoError("the cable"))
    out = caught(lambda: b.off(a) if supply else b.engine.apply_load(a, None, on=False))
    assert isinstance(out, DsoError)


@pytest.mark.parametrize("how", HOWS)
def test_a_change_of_mode_after_an_off_that_failed_leaves_the_input_off(load, how):
    a = load.session("A")
    load.set_load(a, on=True, mode="CC", level=0.5)
    _off_fails(load, a, how)
    assert load.sim.is_on(LOAD_INPUT)
    got = load.set_load(a, mode="CR", level=10)
    assert got.output.state == "off" and not got.on and not got.output.needs_off
    assert not load.sim.is_on(LOAD_INPUT) and load.sim.load_mode == "CR"
    assert load.sim.on_history(LOAD_INPUT) == [True, False]


def test_a_change_of_mode_of_a_live_load_still_switches_it_on_again(load):
    a = load.session("A")
    load.set_load(a, on=True, mode="CC", level=0.5)
    assert load.set_load(a, mode="CR", level=10).output.state == "on"
    assert load.sim.on_history(LOAD_INPUT) == [True, False, True]


@pytest.mark.parametrize("how", HOWS)
def test_a_change_of_mode_that_asks_for_on_switches_it_on(load, how):
    e, a = load.engine, load.session("A")
    load.set_load(a, on=True, mode="CC", level=0.5)
    _off_fails(load, a, how)
    assert load.set_load(a, on=True, mode="CR", level=10).output.state == "on"
    e.end_session(a, clean=True)
    assert load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("kw", [{}, {"volts": 9}], ids=["on", "on-with-settings"])
def test_an_on_that_its_program_was_told_takes_back_its_own_off(bench, how, kw):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    _off_fails(bench, a, how)
    got = bench.on(a, **kw)
    assert got.output.state == "on" and not got.output.needs_off
    e.end_session(a, clean=True)
    assert bench.sim.is_on("CH1") and e.view().output("CH1").responsible is None


def test_that_is_on_record_when_the_program_gets_its_answer(bench):
    a = bench.session("A")
    bench.on(a)
    _off_fails(bench, a, "lost")
    assert [r["needs_off"] for r in bench.records[-1]] == [True]
    bench.on(a)
    assert [r["needs_off"] for r in bench.records[-1]] == [False]


def test_a_setting_does_not_take_it_back(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    _off_fails(bench, a, "ignored")
    bench.apply(a, volts=3)
    assert e.view().output("CH1").needs_off
    e.end_session(a, clean=True)
    assert not bench.sim.is_on("CH1")


def test_nor_an_on_that_its_program_was_not_told(raw):
    """Whoever asked for the ON stopped waiting: the OFF is still its last word."""
    a = raw.session("A")
    raw.told(a, raw.on(a))
    _off_fails(raw, a, "ignored")
    raw.times_out(a, on=True)
    assert raw.engine.view().output("CH1").needs_off


@pytest.mark.parametrize("how", HOWS)
@pytest.mark.parametrize("keep, clean", ENDS)
def test_nor_one_whose_answer_was_lost(raw, how, keep, clean):
    """It finds the output on, as the OFF before had not worked. That is an ON of its own all the same: that its program
    acknowledged the one before does not say that it knows of this one."""
    a = raw.session("A", keep_outputs_on=keep)
    first = raw.on(a)
    raw.told(a, first)
    _off_fails(raw, a, how)
    assert raw.on(a).output.state == "on"           # (this answer never gets there)
    raw.told(a, first)                                          # (an old one that is acknowledged again)
    assert [r.channel for r in raw.engine.end_session(a, clean=clean)] == ["CH1"]
    assert not raw.sim.is_on("CH1") and raw.records[-1] == []


@pytest.mark.parametrize("keep, clean", ENDS)
def test_nor_one_of_a_load(raw_load, keep, clean):
    e, a = raw_load.engine, raw_load.session("A", keep_outputs_on=keep)
    raw_load.told(a, raw_load.set_load(a, on=True, mode="CC", level=0.5))
    _off_fails(raw_load, a, "ignored")
    assert raw_load.set_load(a, on=True).output.state == "on"
    e.end_session(a, clean=clean)
    assert not raw_load.sim.is_on(LOAD_INPUT)


@pytest.mark.parametrize("keep, clean", ENDS)
def test_one_that_its_program_acknowledged_is_left_on(raw, keep, clean):
    a = raw.session("A", keep_outputs_on=keep)
    raw.told(a, raw.on(a))
    _off_fails(raw, a, "ignored")
    raw.told(a, raw.on(a))
    assert raw.engine.end_session(a, clean=clean) == [] and raw.sim.is_on("CH1")


def test_nor_an_off_that_somebody_else_asked_for_too(bench):
    e, a, b = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    _off_fails(bench, a, "ignored")
    bench.sim.ignore(OFF1, 2)
    assert isinstance(caught(lambda: bench.off(b)), DsoError)
    assert isinstance(caught(lambda: bench.on(a, renew=True)), DsoError)
    assert e.view().output("CH1").needs_off


# ---- ends -----------------------------------------------------------------------------------------------------------
def test_a_clean_end_is_on_record_before_it_counts(bench):
    a = bench.session("A")
    bench.on(a)
    assert bench.records[-1]
    bench.engine.end_session(a, clean=True)
    assert bench.records[-1] == [] and bench.sim.is_on("CH1")


def test_closing_says_whether_the_executor_has_stopped(bench):
    with Hold(bench):
        assert bench.engine.close(timeout=0.1) is False
    assert bench.engine.close() is True


def test_an_abnormal_end_says_its_record_failed(bench):
    a = bench.session("A")
    bench.on(a)

    def fail(records, latch):
        raise OSError("disk")
    bench.engine._on_state = fail
    out = caught(lambda: bench.engine.end_session(a, clean=False))
    assert isinstance(out, DsoError) and "disk" in str(out)
    assert not bench.sim.is_on("CH1")


def test_ending_again_waits_for_the_end_under_way_and_says_what_it_says(bench):
    e, a = bench.engine, bench.session()
    bench.on(a)
    bench.sim.ignore(OFF1, 10)
    entered, go = bench.pause_at(OFF1)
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
    entered, go = bench.pause_at(OFF1)
    with pytest.raises(Exception):
        e.end_session(a, clean=False, timeout=0.1)
    assert entered.wait(5)
    t, done = in_thread(lambda: e.end_all_sessions(timeout=5))
    t.join(0.3)
    assert not done, "it returned while the OFF was still on its way"
    go.set()
    t.join(5)
    assert done == [[]] and not bench.sim.is_on("CH1")


def test_an_end_under_way_is_never_forgotten_however_many_programs_come_and_go(bench, monkeypatch):
    """Only an outcome that exists makes room for newer ones."""
    monkeypatch.setattr(engine_module, "_ENDS_KEPT", 3)
    e, a = bench.engine, bench.session()
    bench.on(a)
    entered, go = bench.pause_at(OFF1)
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


# ---- the same for a program's own side: whoever closes again gets the first outcome ---------------------------------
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
    entered, go = bench.pause_at(OFF1)
    out: dict[int, object] = {}
    threads = [threading.Thread(target=lambda i=i: out.__setitem__(i, caught(lambda: program.close(clean=False))),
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
            caught(d.close)
            raise ZeroDivisionError


def test_a_local_driver_that_was_dropped_still_says_what_its_end_did(bench):
    d = _driver(bench)
    d.apply_output("CH1", on=True)
    d.abandon()
    assert not bench.sim.is_on("CH1")
    assert [(r.channel, r.outcome) for r in d.close()] == [("CH1", "confirmed")]
