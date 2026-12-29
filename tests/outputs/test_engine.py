"""The output engine against the simulator: what programs ask for, and what they are told."""
from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import (
    ControlDenied,
    ControlEnded,
    DsoError,
    InstrumentMismatch,
    Interrupted,
    SafeStateLatched,
    StaleDecision,
    UncertainExecution,
    VerificationFailed,
)
from metrideck.outputs.profile import compiled

from .rig import AMPS, LOAD, LOAD_OFF, LOAD_ON, OFF1, ON1, STATE, SUPPLY, VOLTS, Bench, caught, land_late


# ---- reading --------------------------------------------------------------------------------------------------------
def test_nothing_is_known_until_the_instrument_says_so(bench):
    view = bench.engine.view()
    assert {o.channel: o.state for o in view.outputs} == {"CH1": "unknown", "CH2": "unknown", "CH3": "unknown"}
    status = bench.engine.status(bench.session())
    assert {o.channel: o.state for o in status.outputs} == {"CH1": "off", "CH2": "off", "CH3": "unknown"}
    ch1 = status.output("CH1")
    assert (ch1.v_set, ch1.i_set, ch1.reportable) == (5.0, 1.0, True)
    assert not status.output("CH3").reportable


def test_a_garbled_state_reply_is_no_evidence_and_drops_the_link(bench):
    s = bench.session()
    bench.sim.reply(STATE, "ERR -113")
    status = bench.engine.status(s)
    assert status.output("CH1").state == "unknown" and status.error
    assert bench.engine.status(s).output("CH1").state == "off"      # a new link, read properly


# ---- changing -------------------------------------------------------------------------------------------------------
def test_settings_are_written_and_verified(bench):
    s = bench.session()
    bench.apply(s, volts=3.3, amps=0.5)
    assert bench.sim.setting("CH1") == (3.3, 0.5)


def test_a_setting_over_the_limit_sends_nothing(bench):
    s = bench.session()
    with pytest.raises(ValueError, match="exceeds"):
        bench.apply(s, volts=40.0)
    assert not [e for e in bench.sim.trace if e.kind == "recv" and "VOLT" in e.detail and "?" not in e.detail]


def test_a_setting_that_does_not_read_back_stops_the_operation_before_on(bench):
    s = bench.session()
    bench.sim.reply(VOLTS, "4.0000", count=4)    # before the write, and its readback (each asked twice)
    with pytest.raises(VerificationFailed):
        bench.apply(s, volts=3.3, on=True)
    assert not bench.sim.is_on("CH1") and bench.writes(ON1) == 0


@pytest.mark.parametrize("volts, first", [(8.0, "CH1:CURRent"), (2.0, "CH1:VOLTage")])
def test_a_live_output_gets_whatever_goes_down_first(bench, volts, first):
    s = bench.session()
    bench.on(s)
    bench.apply(s, volts=volts, amps=0.2)
    writes = [e.detail for e in bench.sim.trace if e.kind == "recv" and ("VOLTage " in e.detail
                                                                        or "CURRent " in e.detail)]
    assert writes[0].startswith(first)


def test_a_live_output_whose_settings_cannot_be_read_is_not_changed(bench):
    s = bench.session()
    bench.on(s)
    bench.sim.reply(AMPS, "garbage")
    with pytest.raises(DsoError, match="safe order"):
        bench.apply(s, volts=8.0, amps=0.2)
    assert bench.sim.setting("CH1") == (5.0, 1.0)


def test_on_is_confirmed_and_never_sent_twice(bench):
    s = bench.session()
    bench.sim.ignore(ON1)
    with pytest.raises(VerificationFailed):
        bench.on(s)
    assert bench.writes(ON1) == 1 and not bench.sim.is_on("CH1")
    assert bench.engine.view().output("CH1").responsible == "script"     # it may still have been on its way


def test_a_slow_relay_is_given_time(bench):
    s = bench.session()
    bench.sim.lag("CH1", reads=1)
    bench.on(s)
    assert bench.engine.view().output("CH1").state == "on"


def test_off_is_sent_again_if_it_was_lost(bench):
    s = bench.session()
    bench.on(s)
    bench.sim.ignore(OFF1)
    bench.off(s)
    assert not bench.sim.is_on("CH1") and bench.writes(OFF1) == 2


# ---- control --------------------------------------------------------------------------------------------------------
def test_one_program_controls_others_read_and_switch_off(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH1")
    bench.on(a, "CH2")
    with pytest.raises(ControlDenied, match="A"):
        bench.on(b, "CH1")
    assert bench.engine.status(b).output("CH1").state == "on"
    bench.off(b)       # anybody may
    assert not bench.sim.is_on("CH1") and bench.sim.is_on("CH2")    # and CH2 is not touched
    with pytest.raises(ControlEnded, match="B switched CH1 off"):
        bench.on(a, "CH1")
    with pytest.raises(ControlDenied):                          # A still answers for CH2
        bench.on(b, "CH1")


def test_a_decision_made_before_an_off_does_not_follow_it(bench):
    a, b = bench.session("A"), bench.session("B")
    decided = bench.auth(a)
    bench.on(a)
    bench.off(b, "CH2")
    with pytest.raises((StaleDecision, ControlEnded)):
        bench.engine.apply(a, decided, "CH1", volts=1.0)


def test_a_programs_own_off_gives_it_a_new_authorization_for_what_it_decides_next(bench):
    s = bench.session()
    old = bench.auth(s)
    bench.on(s)
    result = bench.off(s)
    with pytest.raises(StaleDecision):
        bench.engine.apply(s, old, "CH1", on=True)
    bench.engine.apply(s, result.auth, "CH1", on=True)
    assert bench.sim.is_on("CH1")


def test_a_reader_coming_and_going_changes_nothing(bench):
    a, reader = bench.session("A"), bench.session("logger")
    bench.on(a)
    auth = bench.auth(a)
    bench.engine.status(reader)
    bench.engine.end_session(reader, clean=False)
    bench.engine.apply(a, auth, "CH1", volts=2.0)
    assert bench.sim.is_on("CH1")


# ---- Safe State -----------------------------------------------------------------------------------------------------
def test_safe_state_switches_everything_off_and_says_so_for_each(bench):
    s = bench.session()
    bench.on(s, "CH1")
    bench.on(s, "CH3")
    stop = bench.engine.safe_state(s)
    assert [(r.channel, r.outcome) for r in stop.results] == [
        ("CH1", "confirmed"), ("CH2", "confirmed"), ("CH3", "unconfirmed")]
    assert not any(bench.sim.is_on(ch) for ch in ("CH1", "CH2", "CH3"))
    assert bench.engine.view().output("CH3").state == "unknown"


def test_after_safe_state_nothing_is_switched_on_until_a_deliberate_rearm(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    stop = bench.engine.safe_state(b)
    for who in (a, b):
        with pytest.raises(SafeStateLatched):
            bench.on(who)
    with pytest.raises(StaleDecision):
        bench.engine.rearm(a, stop.revision - 1)
    auth = bench.engine.rearm(a, stop.revision)
    bench.engine.acknowledge_off(a, "CH3")          # OFF went to CH3, which cannot say so itself
    bench.engine.apply(a, auth, "CH1", on=True)
    assert bench.sim.is_on("CH1")


def test_what_was_decided_while_latched_is_refused_after_the_rearm(bench):
    s = bench.session()
    stop = bench.engine.safe_state(s)
    decided = bench.auth(s)
    bench.engine.rearm(s, stop.revision)
    bench.engine.acknowledge_off(s, "CH3")
    with pytest.raises(StaleDecision):
        bench.engine.apply(s, decided, "CH1", on=True)


def test_safe_state_stops_an_operation_before_its_on(bench):
    """An ON decided before the Safe State must not follow it, however far the operation had got."""
    s, desk = bench.session("A"), bench.session("desk")
    stops = []
    bench.at("CH1:VOLTage 3.0000", lambda: stops.append(bench.engine.request_safe_state(desk)))
    with pytest.raises(Interrupted):
        bench.apply(s, volts=3.0, on=True)
    assert stops[0].result(5).results[0].outcome == "confirmed"
    assert bench.writes(ON1) == 0 and not bench.sim.is_on("CH1")


def test_an_on_already_sent_is_followed_by_the_off(bench):
    s, desk = bench.session("A"), bench.session("desk")
    stops = []
    bench.at(ON1, lambda: stops.append(bench.engine.request_safe_state(desk)))
    with pytest.raises(Interrupted):
        bench.on(s)
    stop = stops[0].result(5)
    assert stop.results[0].outcome == "confirmed" and not bench.sim.is_on("CH1")
    on_at = [e.seq for e in bench.sim.trace if e.detail == ON1]
    off_at = [e.seq for e in bench.sim.trace if e.detail == OFF1]
    assert on_at and off_at and max(on_at) < min(off_at)


def test_safe_state_goes_ahead_of_queued_work(bench):
    s, desk = bench.session("A"), bench.session("desk")
    gate, futures = threading.Event(), []

    def block() -> None:
        futures.extend(bench.engine.submit_status(s) for _ in range(5))
        futures.append(bench.engine.request_safe_state(desk))
        gate.set()
    bench.at(STATE, block)
    first = bench.engine.submit_status(s)
    gate.wait(5)
    stop = futures[-1].result(5)
    first.result(5)
    statuses = [f.result(5) for f in futures[:-1]]
    assert stop.results[0].outcome == "confirmed"
    assert all(st.stop_revision == stop.revision for st in statuses)     # all of them ran after it


def test_overlapping_safe_states_keep_it_latched_until_both_are_done(bench):
    a, b = bench.session("A"), bench.session("B")
    later = []
    bench.at(OFF1, lambda: later.append(bench.engine.request_safe_state(b)))
    first = bench.engine.safe_state(a)
    with pytest.raises((SafeStateLatched, StaleDecision)):
        bench.engine.rearm(a, first.revision)
    second = later[0].result(5)
    bench.engine.rearm(a, second.revision)


def test_the_same_safe_state_request_twice_is_done_once(bench):
    s = bench.session()
    first = bench.engine.safe_state(s, request_id="r1")
    again = bench.engine.safe_state(s, request_id="r1")
    assert again.revision == first.revision and again.duplicate
    assert bench.writes(OFF1) == 1


def test_the_same_operation_twice_is_done_once(bench):
    s = bench.session()
    auth = bench.auth(s)
    first = bench.engine.apply(s, auth, "CH1", on=True, op_id="op-1")
    again = bench.engine.apply(s, auth, "CH1", on=True, op_id="op-1")
    assert again.duplicate and not first.duplicate and bench.writes(ON1) == 1


# ---- uncertain execution --------------------------------------------------------------------------------------------
def _uncertain_on(bench, session):
    bench.sim.delay(ON1)
    bench.sim.fail(ON1, when="after", exc=DsoError("connection reset"))
    with pytest.raises(UncertainExecution):
        bench.on(session)
    assert bench.writes(ON1) == 1


@pytest.mark.parametrize("what", ["Safe State", "its own OFF"])
def test_an_on_lost_on_the_wire_is_not_off_until_the_late_window_has_passed(bench, what):
    s = bench.session()
    _uncertain_on(bench, s)
    assert bench.engine.view().output("CH1").uncertain
    land_late(bench, 0)                     # the old ON takes effect after the fresh OFF reply
    if what == "Safe State":
        assert bench.engine.safe_state(s).results[0].outcome == "unconfirmed"
    else:
        bench.off(s)
    # OFF again once the ON could no longer land; but it read OFF while that ON may have gone out, so its
    # report was never seen to follow it: it is answered for until a person confirms that it is off
    assert not bench.sim.is_on("CH1") and bench.writes(ON1) == 1        # (never sent again)
    o = bench.engine.view().output("CH1")
    assert not o.uncertain and o.contradicted and o.needs_off and o.responsible == "script"
    bench.engine.acknowledge_off(s, "CH1", generation=o.off_generation)
    o = bench.engine.view().output("CH1")
    assert not o.needs_off and o.responsible is None


def test_an_on_lost_on_the_wire_is_never_retried(bench):
    s = bench.session()
    _uncertain_on(bench, s)
    bench.sim.run_delayed()
    status = bench.engine.status(s)
    assert status.output("CH1").state == "on" and status.output("CH1").responsible == "script"


# ---- identity -------------------------------------------------------------------------------------------------------
def test_another_unit_at_the_address_is_never_switched(bench):
    """A reconnect checks the identity again, and the old one is not kept for it."""
    s = bench.session()
    bench.on(s)
    bench.sim.fail(STATE, when="before", exc=DsoError("cable"))
    bench.engine.status(s)
    bench.sim.replace_unit(serial="SIM-999")
    stop = bench.engine.safe_state(s)
    assert all(r.outcome == "failed" for r in stop.results)
    assert "SIM-999" in stop.results[0].detail
    assert bench.writes(OFF1) == 0
    with pytest.raises(InstrumentMismatch):
        bench.engine.status(s, raise_errors=True)


# ---- ending ---------------------------------------------------------------------------------------------------------
def test_a_program_that_ends_abnormally_has_its_outputs_switched_off(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    results = bench.engine.end_session(a, clean=False)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]
    assert not bench.sim.is_on("CH1")


def test_a_clean_end_leaves_them_on_and_nobody_answers_for_them(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    bench.engine.end_session(a, clean=True)
    assert bench.sim.is_on("CH1") and bench.engine.view().output("CH1").responsible is None
    bench.on(b, "CH2")                      # control is free again


def test_an_output_that_would_not_go_off_blocks_others_until_it_is_off(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    bench.sim.ignore(OFF1, count=4)
    results = bench.engine.end_session(a, clean=False)
    assert results[0].outcome == "failed" and bench.sim.is_on("CH1")
    with pytest.raises(ControlDenied, match="CH1"):
        bench.on(b, "CH2")
    stop = bench.engine.safe_state(b)
    assert stop.results[0].outcome == "confirmed"
    bench.engine.rearm(b, stop.revision)
    bench.engine.acknowledge_off(b, "CH3")
    bench.on(b, "CH2")


def test_a_failed_off_survives_a_clean_end_and_the_keep_on_wish(bench):
    a = bench.session("A", keep_outputs_on=True)
    bench.on(a)
    bench.sim.ignore(OFF1, count=2)
    with pytest.raises(VerificationFailed):
        bench.off(a)
    results = bench.engine.end_session(a, clean=True)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]


# ---- override -------------------------------------------------------------------------------------------------------
def test_override_takes_over_exactly_the_program_it_names(bench):
    """The target is named, with the state it was seen in; a changed target is refused."""
    a, desk = bench.session("A"), bench.session("desk")
    bench.on(a)
    seen = bench.engine.view()
    with pytest.raises(StaleDecision):
        bench.engine.override(desk, expected_controller=a, expected_epoch=seen.epoch + 1)
    result = bench.engine.override(desk, expected_controller=a, expected_epoch=seen.epoch)
    assert result.revoked == "A" and [r.outcome for r in result.results] == ["confirmed"]
    assert not bench.sim.is_on("CH1")
    bench.engine.apply(desk, result.auth, "CH1", on=True)
    with pytest.raises(ControlEnded, match="desk"):
        bench.on(a)


def test_an_override_that_is_done_in_time_is_granted(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    result = bench.override(b, a, deadline=time.perf_counter() + 60)
    assert result.granted and bench.engine.view().controller == b


# ---- a load ---------------------------------------------------------------------------------------------------------
def test_a_live_load_changes_mode_with_its_input_off_and_comes_back_on(load):
    s = load.session()
    load.set_load(s, level=0.5, on=True)
    load.set_load(s, mode="CV", level=5.0)
    assert load.sim.is_on("input") and load.sim.load_mode == "CV" and load.sim.level("CV") == 5.0
    order = [e.detail for e in load.sim.trace if e.kind == "recv" and "?" not in e.detail][-4:]
    assert order == [LOAD_OFF, ":SOURce:FUNCtion VOLTage",
                     ":SOURce:VOLTage:LEVel:IMMediate 5.0000", LOAD_ON]


def test_a_mode_change_on_a_live_load_needs_its_level(load):
    s = load.session()
    load.set_load(s, on=True)
    with pytest.raises(ValueError, match="level"):
        load.set_load(s, mode="CV")
    assert load.sim.load_mode == "CC"


def test_a_level_that_is_not_a_number_is_refused_and_the_off_with_it_goes_out(load):
    s = load.session()
    with pytest.raises(ValueError, match="must be a number"):
        load.set_load(s, level="2")
    assert not load.sim.trace, "refused before anything is asked of the instrument"
    load.set_load(s, on=True)
    with pytest.raises(ValueError, match="must be a number"):
        load.set_load(s, level="2", on=False)
    assert not load.sim.is_on(LOAD_INPUT)


def test_the_loads_own_off_in_a_mode_change_does_not_end_anything(load):
    s = load.session()
    load.set_load(s, on=True)
    auth = load.auth(s)
    load.engine.apply_load(s, auth, mode="CR", level=50.0)
    load.engine.apply_load(s, auth, level=60.0)                 # the same authorization still holds


# ---- raw queries ----------------------------------------------------------------------------------------------------
def test_only_the_profile_own_queries_are_asked(bench):
    s = bench.session()
    assert bench.engine.query(s, VOLTS) == "5.0000"
    for cmd in (ON1, "*IDN?;OUTPut CH1,ON", "SYSTem:ERRor?"):
        with pytest.raises(DsoError, match="not one of"):
            bench.engine.query(s, cmd)
    assert bench.writes(ON1) == 0


# ---- outputs that cannot report themselves --------------------------------------------------------------------------
def test_an_unreportable_output_switched_off_stays_answered_for_until_acknowledged(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH3")
    bench.off(a, "CH3")
    assert bench.engine.view().output("CH3").needs_off
    bench.engine.end_session(a, clean=True)
    with pytest.raises(ControlDenied, match="CH3"):
        bench.apply(b, volts=1.0)
    bench.engine.acknowledge_off(b, "CH3")
    view = bench.engine.view().output("CH3")
    assert view.state == "unknown" and view.responsible is None and not view.needs_off
    bench.apply(b, volts=1.0)


def test_only_an_unreportable_output_that_was_sent_off_can_be_acknowledged(bench):
    a = bench.session("A")
    with pytest.raises(DsoError, match="reports its own state"):
        bench.engine.acknowledge_off(a, "CH1")
    bench.on(a, "CH3")
    with pytest.raises(DsoError, match="switch it off first"):
        bench.engine.acknowledge_off(a, "CH3")
    assert bench.engine.view().output("CH3").responsible == "A"


def test_a_program_that_ended_cannot_confirm_an_output_off(bench):
    a, gone = bench.session("A"), bench.session("gone")
    bench.on(a, "CH3")
    bench.off(a, "CH3")
    bench.engine.end_session(gone, clean=True)
    for session in (gone, "never-opened"):
        with pytest.raises(DsoError):
            bench.engine.acknowledge_off(session, "CH3")
    assert bench.engine.view().output("CH3").responsible == "A"


# ---- letting go while staying connected -----------------------------------------------------------------------------
def test_releasing_control_lets_another_program_in(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.apply(a, volts=1.0)
    assert bench.engine.release(a) is True
    assert bench.engine.view().controller is None
    bench.apply(b, volts=2.0)


def test_control_is_kept_while_something_the_program_switched_on_may_be_on(bench):
    a = bench.session("A")
    bench.on(a)
    assert bench.engine.release(a) is False
    assert bench.engine.view().controller == a


def test_keep_outputs_on_can_be_changed_after_opening(bench):
    a = bench.session("A")
    bench.on(a)
    bench.engine.set_keep_outputs_on(a, True)
    bench.engine.end_session(a, clean=False)
    assert bench.sim.is_on("CH1")


# ---- while it is being switched -------------------------------------------------------------------------------------
@pytest.mark.parametrize("on", [True, False])
def test_an_output_that_is_being_switched_is_neither_shown_on_nor_off(bench, on):
    s = bench.session()
    if not on:
        bench.on(s)
    seen = []
    bench.at(f"OUTPut CH1,{'ON' if on else 'OFF'}", lambda: seen.append(bench.engine.view().output("CH1")))
    bench.apply(s, on=on)
    assert seen[0].state == "unknown" and seen[0].uncertain is on     # (an ON on its way is in doubt)
    assert bench.engine.view().output("CH1").state == ("on" if on else "off")


# ---- the service is stopping ----------------------------------------------------------------------------------------
def test_a_service_that_is_stopping_switches_off_but_not_on(bench):
    s = bench.session()
    bench.on(s)
    told = []
    bench.engine.add_listener(told.append)
    bench.engine.stop_admitting("the service is stopping")
    assert told, "the programs are told"
    with pytest.raises(ControlDenied, match="stopping"):
        bench.on(s, "CH2")
    bench.off(s)
    assert not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")


def test_an_on_under_way_when_the_service_stops_is_not_told_to_its_program(bench):
    """So it is not left on for it, however its session ends."""
    s = bench.session()
    stop = threading.Thread(target=lambda: bench.engine.stop_admitting("the service is stopping"))

    def on_is_being_checked():          # (after the ON went out: stopping waits for a write)
        bench.at(STATE, lambda: (stop.start(), stop.join(5)))
    bench.at(ON1, on_is_being_checked)
    with pytest.raises(Interrupted, match="stopping"):
        bench.on(s)
    bench.engine.end_session(s, clean=True)
    assert bench.sim.on_history("CH1") == [True, False]


# ---- an ON goes out only at the settings that were shown ------------------------------------------------------------
@pytest.mark.parametrize("shown, now, goes", [
    ((5.0, 1.0), (5.0, 1.0), True), ((5.0, None), (5.0, 0.5), True),        # only what is given is checked
    ((0.0, 0.0004), (0.0, 0.0004), True),
    ((5.0, 1.0), (30.0, 1.0), False),
    ((5.0, 0.001), (5.0, 0.006), False),            # within the profile's tolerance, but the panel would show it
    ((5.0, 0.0004), (5.0, 0.0006), False), ((5.0, 0.0006), (5.0, 0.0004), False)])      # shown as 0.000 and 0.001 A
def test_an_on_goes_out_only_at_the_settings_that_were_shown(bench, shown, now, goes):
    a, ch1 = bench.session(), bench.sim.outputs["CH1"]
    ch1.v_set, ch1.i_set = shown[0], shown[1] or 1.0
    bench.engine.status(a)
    ch1.v_set, ch1.i_set = now                      # somebody else, not through the engine
    out = caught(lambda: bench.on(a, expect_volts=shown[0], expect_amps=shown[1]))
    assert bench.sim.is_on("CH1") is goes and bench.writes(ON1) == int(goes)
    if not goes:
        other, = (n for s, n in zip(shown, now) if n != s)
        assert isinstance(out, StaleDecision) and f"has {'voltage' if other == now[0] else 'current'} {other:g}" in \
            str(out)
        o = bench.engine.view().output("CH1")
        assert (o.v_set, o.i_set) == now            # what it shows is what was read
        assert o.responsible is None and not o.uncertain


@pytest.mark.parametrize("shown, now, goes", [
    (("CC", 2.0), ("CC", 2.0), True),
    (("CC", 0.5), ("CC", 2.0), False), (("CC", 0.5), ("CC", 0.505), False), (("CC", 0.0004), ("CC", 0.0006), False),
    (("CC", 0.0006), ("CC", 0.0004), False), (("CC", 1.0), ("CR", 50.0), False)])
def test_nor_does_that_of_a_load_in_another_mode_or_at_another_level(load, shown, now, goes):
    a, s = load.session(), load.sim
    s.load_mode, s.levels[shown[0]] = shown
    load.engine.status(a)
    s.load_mode, s.levels[now[0]] = now
    out = caught(lambda: load.set_load(a, on=True, expected_mode=shown[0], expect_level=shown[1]))
    o = load.engine.view().output(LOAD_INPUT)
    assert (o.mode, o.level) == now
    assert s.is_on(LOAD_INPUT) is goes and (goes or isinstance(out, StaleDecision)), out


def test_an_expectation_that_is_not_a_finite_number_is_refused_before_anything(bench):
    a = bench.session()
    out = caught(lambda: bench.on(a, expect_volts=float("nan")))
    assert isinstance(out, ValueError), out
    assert bench.writes(ON1) == 0


@pytest.mark.parametrize("model, ch, setting", [(SUPPLY, "CH1", "set_voltage"), (LOAD, LOAD_INPUT, "set_level_cc")])
def test_a_view_says_whether_an_on_can_be_checked(model, ch, setting):
    """An output whose settings cannot be read back says so, for the panel not to keep asking for a read."""
    b = Bench(model)
    try:
        assert b.engine.view().output(ch).on_checkable
        cmds = dict(b.profile.commands)
        cmds[setting] = replace(cmds[setting], query=None, readback_verify=False)
        b.engine.profile = compiled(replace(b.profile, commands=cmds))
        if ch == LOAD_INPUT:
            b.engine.status(b.session())         # its mode, read: the one whose level cannot be read back
        assert not b.engine.view().output(ch).on_checkable
    finally:
        b.engine.close()


def test_a_level_meant_for_another_mode_is_refused_and_shows_what_the_load_has(load):
    a, before = load.session(), dict(load.sim.levels)
    load.engine.status(a)
    load.sim.load_mode = "CV"                                   # changed on the front panel meanwhile
    with pytest.raises(StaleDecision, match="CV"):
        load.set_load(a, level=0.7, expected_mode="CC")
    now = load.engine.view().output(LOAD_INPUT)
    assert (now.mode, now.level) == ("CV", load.sim.level("CV")) and load.sim.levels == before


# ---- what is said is what is known ----------------------------------------------------------------------------------
def test_a_refused_setting_with_an_off_that_did_not_take_does_not_say_it_was_switched_off(bench):
    a = bench.session("A")
    bench.sim.lag("CH1", reads=30)
    bench.sim.ignore(OFF1, 10)
    caught(lambda: bench.on(a))
    out = caught(lambda: bench.apply(a, on=False, volts=10**400))
    assert isinstance(out, ValueError)
    assert "it was switched off" not in str(out) and "may still be ON" in str(out)
    assert bench.sim.is_on("CH1")


def test_a_verified_setting_is_in_the_result_and_its_view(bench):
    a = bench.session("A")
    bench.engine.status(a)
    r = bench.apply(a, volts=30, amps=0.5, on=True)
    assert bench.sim.setting("CH1") == (30.0, 0.5)
    assert (r.output.v_set, r.output.i_set) == (30.0, 0.5)
    assert r.view.output("CH1").v_set == 30.0
    assert r.output.v_meas is None          # measured before the change: not this moment's


def test_a_verified_mode_and_level_are_in_the_result(load):
    a = load.session("A")
    load.engine.status(a)
    r = load.set_load(a, mode="CR", level=80)
    assert (r.output.mode, r.output.level) == ("CR", 80.0)
    assert r.view.output(LOAD_INPUT).mode == "CR"


# ---- limits ---------------------------------------------------------------------------------------------------------
def test_the_limit_itself_is_allowed_and_nothing_above_it(bench):
    s = bench.session()
    for name, bound in (("volts", "v_max"), ("amps", "i_max")):
        limit = bench.engine.profile.limit("CH1", bound)
        bench.apply(s, **{name: limit})
        with pytest.raises(ValueError, match="exceeds the profile limit"):
            bench.apply(s, **{name: limit + 0.01})
    assert bench.sim.setting("CH1") == pytest.approx([bench.engine.profile.limit("CH1", b) for b in ("v_max", "i_max")])


def test_the_limit_of_a_load(load):
    s, limit = load.session(), load.engine.profile.limit("CC", "max")
    load.set_load(s, mode="CC", level=limit)
    with pytest.raises(ValueError, match="exceeds the profile limit"):
        load.set_load(s, mode="CC", level=limit + 0.01)
