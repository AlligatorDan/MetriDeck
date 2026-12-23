"""The output engine against the simulator: authorization, Safe State, responsibility and evidence.

Races are reproduced deterministically: `sim.hook` runs on the engine's executor thread at an exact command,
and from there asks for a Safe State (or anything else) the way another client would.
"""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import (ControlDenied, ControlEnded, DsoError, InstrumentMismatch, Interrupted,
                              SafeStateLatched, StaleDecision, UncertainExecution, VerificationFailed)
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument


class Clock:
    """Virtual time, shared by the engine and its link. `on_sleep` runs once per sleep (on that thread)."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.on_sleep = None
        self._lock = threading.Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        with self._lock:
            self.now += max(0.0, s)
        if self.on_sleep is not None:
            self.on_sleep(s)


class Receiving(OutputEngine):
    """The engine with its callers as its programs' own side, as `LocalBackend` and `OutputClient` are: what a call
    returns has been received, and the ONs it says are acknowledged. What is only submitted is not
    (`test_acknowledged.py` is about the engine alone)."""

    def _received(self, session: str, answer):
        if answer.on:
            self.acknowledge_on(session, answer.on)
        return answer

    def apply(self, session, *a, **kw):
        return self._received(session, super().apply(session, *a, **kw))

    def apply_load(self, session, *a, **kw):
        return self._received(session, super().apply_load(session, *a, **kw))

    def finish_preserve(self, session, *a, **kw):
        return self._received(session, super().finish_preserve(session, *a, **kw))


class Bench:
    def __init__(self, model: str = "siglent-spd3303x") -> None:
        self.profile = REGISTRY.get(model).profile
        self.sim = SimInstrument(self.profile)
        self.clock = Clock()
        self.engine = Receiving(compiled(self.profile), self.sim.connect, instrument_id="bench",
                                clock=self.clock, sleep=self.clock.sleep)

    def session(self, name: str = "script", **kw) -> str:
        return self.engine.open_session(name, pid=1, **kw)

    def auth(self, session: str):
        return self.engine.auth(session)

    def on(self, session: str, ch: str = "CH1", **kw):
        return self.engine.apply(session, self.auth(session), ch, on=True, **kw)

    def writes(self, text: str) -> int:
        return sum(1 for e in self.sim.trace if e.kind == "recv" and e.detail == text)

    def at(self, cmd: str, action) -> None:
        """Run `action()` once, on the executor thread, when `cmd` reaches the instrument."""
        def hook(received: str, _conn) -> None:
            if received == cmd and self.sim.hook is hook:
                self.sim.hook = None
                action()
        self.sim.hook = hook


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


# ---- reading --------------------------------------------------------------------------------------------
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
    bench.sim.reply("SYSTem:STATus?", "ERR -113")
    status = bench.engine.status(s)
    assert status.output("CH1").state == "unknown" and status.error
    assert bench.engine.status(s).output("CH1").state == "off"      # a new link, read properly


# ---- changing -------------------------------------------------------------------------------------------
def test_settings_are_written_and_verified(bench):
    s = bench.session()
    bench.engine.apply(s, bench.auth(s), "CH1", volts=3.3, amps=0.5)
    assert bench.sim.setting("CH1") == (3.3, 0.5)


def test_a_setting_over_the_limit_sends_nothing(bench):
    s = bench.session()
    with pytest.raises(ValueError, match="exceeds"):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=40.0)
    assert not [e for e in bench.sim.trace if e.kind == "recv" and "VOLT" in e.detail and "?" not in e.detail]


def test_a_setting_that_does_not_read_back_stops_the_operation_before_on(bench):
    s = bench.session()
    bench.sim.reply("CH1:VOLTage?", "4.0000", count=4)    # before the write, and its readback (each asked twice)
    with pytest.raises(VerificationFailed):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=3.3, on=True)
    assert not bench.sim.is_on("CH1") and bench.writes("OUTPut CH1,ON") == 0


@pytest.mark.parametrize("volts, first", [(8.0, "CH1:CURRent"), (2.0, "CH1:VOLTage")])
def test_a_live_output_gets_whatever_goes_down_first(bench, volts, first):
    s = bench.session()
    bench.on(s)
    bench.engine.apply(s, bench.auth(s), "CH1", volts=volts, amps=0.2)
    writes = [e.detail for e in bench.sim.trace if e.kind == "recv" and ("VOLTage " in e.detail
                                                                        or "CURRent " in e.detail)]
    assert writes[0].startswith(first)


def test_a_live_output_whose_settings_cannot_be_read_is_not_changed(bench):
    s = bench.session()
    bench.on(s)
    bench.sim.reply("CH1:CURRent?", "garbage")
    with pytest.raises(DsoError, match="safe order"):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=8.0, amps=0.2)
    assert bench.sim.setting("CH1") == (5.0, 1.0)


def test_on_is_confirmed_and_never_sent_twice(bench):
    s = bench.session()
    bench.sim.ignore("OUTPut CH1,ON")
    with pytest.raises(VerificationFailed):
        bench.on(s)
    assert bench.writes("OUTPut CH1,ON") == 1 and not bench.sim.is_on("CH1")
    assert bench.engine.view().output("CH1").responsible == "script"     # it may still have been on its way


def test_a_slow_relay_is_given_time(bench):
    s = bench.session()
    bench.sim.lag("CH1", reads=1)
    bench.on(s)
    assert bench.engine.view().output("CH1").state == "on"


def test_off_is_sent_again_if_it_was_lost(bench):
    s = bench.session()
    bench.on(s)
    bench.sim.ignore("OUTPut CH1,OFF")
    bench.engine.apply(s, bench.auth(s), "CH1", on=False)
    assert not bench.sim.is_on("CH1") and bench.writes("OUTPut CH1,OFF") == 2


# ---- control --------------------------------------------------------------------------------------------
def test_one_program_controls_others_read_and_switch_off(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH1")
    bench.on(a, "CH2")
    with pytest.raises(ControlDenied, match="A"):
        bench.on(b, "CH1")
    assert bench.engine.status(b).output("CH1").state == "on"
    bench.engine.apply(b, bench.auth(b), "CH1", on=False)       # anybody may
    assert not bench.sim.is_on("CH1") and bench.sim.is_on("CH2")    # and CH2 is not touched
    with pytest.raises(ControlEnded, match="B switched CH1 off"):
        bench.on(a, "CH1")
    with pytest.raises(ControlDenied):                          # A still answers for CH2
        bench.on(b, "CH1")


def test_a_decision_made_before_an_off_does_not_follow_it(bench):
    a, b = bench.session("A"), bench.session("B")
    decided = bench.auth(a)
    bench.on(a)
    bench.engine.apply(b, bench.auth(b), "CH2", on=False)
    with pytest.raises((StaleDecision, ControlEnded)):
        bench.engine.apply(a, decided, "CH1", volts=1.0)


def test_a_programs_own_off_gives_it_a_new_authorization_for_what_it_decides_next(bench):
    s = bench.session()
    old = bench.auth(s)
    bench.on(s)
    result = bench.engine.apply(s, bench.auth(s), "CH1", on=False)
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


# ---- Safe State -----------------------------------------------------------------------------------------
def test_safe_state_switches_everything_off_and_says_so_for_each(bench):
    s = bench.session()
    bench.on(s, "CH1")
    bench.engine.apply(s, bench.auth(s), "CH3", on=True)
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
    """N1/N2: an ON decided before the Safe State must not follow it, however far the operation had got."""
    s, desk = bench.session("A"), bench.session("desk")
    stops = []
    bench.at("CH1:VOLTage 3.0000", lambda: stops.append(bench.engine.request_safe_state(desk)))
    with pytest.raises(Interrupted):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=3.0, on=True)
    assert stops[0].result(5).results[0].outcome == "confirmed"
    assert bench.writes("OUTPut CH1,ON") == 0 and not bench.sim.is_on("CH1")


def test_an_on_already_sent_is_followed_by_the_off(bench):
    s, desk = bench.session("A"), bench.session("desk")
    stops = []
    bench.at("OUTPut CH1,ON", lambda: stops.append(bench.engine.request_safe_state(desk)))
    with pytest.raises(Interrupted):
        bench.on(s)
    stop = stops[0].result(5)
    assert stop.results[0].outcome == "confirmed" and not bench.sim.is_on("CH1")
    on_at = [e.seq for e in bench.sim.trace if e.detail == "OUTPut CH1,ON"]
    off_at = [e.seq for e in bench.sim.trace if e.detail == "OUTPut CH1,OFF"]
    assert on_at and off_at and max(on_at) < min(off_at)


def test_safe_state_goes_ahead_of_queued_work(bench):
    s, desk = bench.session("A"), bench.session("desk")
    gate, futures = threading.Event(), []

    def block() -> None:
        futures.extend(bench.engine.submit_status(s) for _ in range(5))
        futures.append(bench.engine.request_safe_state(desk))
        gate.set()
    bench.at("SYSTem:STATus?", block)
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
    bench.at("OUTPut CH1,OFF", lambda: later.append(bench.engine.request_safe_state(b)))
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
    assert bench.writes("OUTPut CH1,OFF") == 1


def test_the_same_operation_twice_is_done_once(bench):
    s = bench.session()
    auth = bench.auth(s)
    first = bench.engine.apply(s, auth, "CH1", on=True, op_id="op-1")
    again = bench.engine.apply(s, auth, "CH1", on=True, op_id="op-1")
    assert again.duplicate and not first.duplicate and bench.writes("OUTPut CH1,ON") == 1


# ---- uncertain execution --------------------------------------------------------------------------------
def _uncertain_on(bench, session):
    bench.sim.delay("OUTPut CH1,ON")
    bench.sim.fail("OUTPut CH1,ON", when="after", exc=DsoError("connection reset"))
    with pytest.raises(UncertainExecution):
        bench.on(session)
    assert bench.writes("OUTPut CH1,ON") == 1


def test_an_on_lost_on_the_wire_is_not_off_until_the_late_window_has_passed(bench):
    s = bench.session()
    _uncertain_on(bench, s)
    assert bench.engine.view().output("CH1").uncertain
    landed = []

    def late(_s: float) -> None:
        if not landed:
            landed.append(True)
            bench.sim.run_delayed()         # the old ON takes effect after the fresh OFF reply
    bench.clock.on_sleep = late
    stop = bench.engine.safe_state(s)
    # OFF again once the ON could no longer land; but it read OFF while that ON may have gone out, so its
    # report was never seen to follow it: only a person can confirm it is off
    assert stop.results[0].outcome == "unconfirmed" and not bench.sim.is_on("CH1")
    assert bench.writes("OUTPut CH1,ON") == 1   # never sent again
    o = bench.engine.view().output("CH1")
    assert not o.uncertain and o.contradicted and o.needs_off
    bench.engine.acknowledge_off(s, "CH1", generation=o.off_generation)
    assert not bench.engine.view().output("CH1").needs_off


def test_an_on_lost_on_the_wire_is_never_retried(bench):
    s = bench.session()
    _uncertain_on(bench, s)
    bench.sim.run_delayed()
    status = bench.engine.status(s)
    assert status.output("CH1").state == "on" and status.output("CH1").responsible == "script"


# ---- identity -------------------------------------------------------------------------------------------
def test_another_unit_at_the_address_is_never_switched(bench):
    """N19: a reconnect checks the identity again, and the old one is not kept for it."""
    s = bench.session()
    bench.on(s)
    bench.sim.fail("SYSTem:STATus?", when="before", exc=DsoError("cable"))
    bench.engine.status(s)
    bench.sim.replace_unit(serial="SIM-999")
    stop = bench.engine.safe_state(s)
    assert all(r.outcome == "failed" for r in stop.results)
    assert "SIM-999" in stop.results[0].detail
    assert bench.writes("OUTPut CH1,OFF") == 0
    with pytest.raises(InstrumentMismatch):
        bench.engine.status(s, raise_errors=True)


# ---- ending ---------------------------------------------------------------------------------------------
def test_a_program_that_ends_abnormally_has_its_outputs_switched_off(bench):
    a = bench.session("A")
    bench.on(a, "CH1")
    results = bench.engine.end_session(a, clean=False)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]
    assert not bench.sim.is_on("CH1")


def test_unless_it_asked_to_keep_them_on(bench):
    a = bench.session("A", keep_outputs_on=True)
    bench.on(a)
    assert bench.engine.end_session(a, clean=False) == []
    assert bench.sim.is_on("CH1")


def test_a_clean_end_leaves_them_on_and_nobody_answers_for_them(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    bench.engine.end_session(a, clean=True)
    assert bench.sim.is_on("CH1") and bench.engine.view().output("CH1").responsible is None
    bench.on(b, "CH2")                      # control is free again


def test_an_output_that_would_not_go_off_blocks_others_until_it_is_off(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    bench.sim.ignore("OUTPut CH1,OFF", count=4)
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
    bench.sim.ignore("OUTPut CH1,OFF", count=2)
    with pytest.raises(VerificationFailed):
        bench.engine.apply(a, bench.auth(a), "CH1", on=False)
    results = bench.engine.end_session(a, clean=True)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]


# ---- override -------------------------------------------------------------------------------------------
def test_override_takes_over_exactly_the_program_it_names(bench):
    """N11: the target is named, with the state it was seen in; a changed target is refused."""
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


# ---- a load ---------------------------------------------------------------------------------------------
def test_a_live_load_changes_mode_with_its_input_off_and_comes_back_on(load):
    s = load.session()
    load.engine.apply_load(s, load.auth(s), level=0.5, on=True)
    load.engine.apply_load(s, load.auth(s), mode="CV", level=5.0)
    assert load.sim.is_on("input") and load.sim.load_mode == "CV" and load.sim.level("CV") == 5.0
    order = [e.detail for e in load.sim.trace if e.kind == "recv" and "?" not in e.detail][-4:]
    assert order == [":SOURce:INPut:STATe 0", ":SOURce:FUNCtion VOLTage",
                     ":SOURce:VOLTage:LEVel:IMMediate 5.0000", ":SOURce:INPut:STATe 1"]


def test_a_mode_change_on_a_live_load_needs_its_level(load):
    s = load.session()
    load.engine.apply_load(s, load.auth(s), on=True)
    with pytest.raises(ValueError, match="level"):
        load.engine.apply_load(s, load.auth(s), mode="CV")
    assert load.sim.load_mode == "CC"


def test_a_level_meant_for_another_mode_is_refused(load):
    s = load.session()
    load.sim.connect().write(":SOURce:FUNCtion VOLTage")        # changed on the front panel meanwhile
    with pytest.raises(StaleDecision, match="CV"):
        load.engine.apply_load(s, load.auth(s), level=2.0, expected_mode="CC")
    assert load.sim.level("CV") == 12.0


def test_the_loads_own_off_in_a_mode_change_does_not_end_anything(load):
    s = load.session()
    load.engine.apply_load(s, load.auth(s), on=True)
    auth = load.auth(s)
    load.engine.apply_load(s, auth, mode="CR", level=50.0)
    load.engine.apply_load(s, auth, level=60.0)                 # the same authorization still holds


def test_an_output_switched_off_while_an_earlier_on_may_land_is_still_answered_for(bench):
    """Found by the stateful test: a confirmed OFF must not end the responsibility for a late ON."""
    s = bench.session()
    _uncertain_on(bench, s)
    landed = []

    def late(_s: float) -> None:
        if not landed:
            landed.append(True)
            bench.sim.run_delayed()
    bench.clock.on_sleep = late
    bench.engine.apply(s, bench.auth(s), "CH1", on=False)
    o = bench.engine.view().output("CH1")
    assert not bench.sim.is_on("CH1") and not o.uncertain
    # it read OFF while that ON may have gone out: still answered for, until a person confirms it is off
    assert o.responsible == "script" and o.contradicted and o.needs_off
    bench.engine.acknowledge_off(s, "CH1", generation=o.off_generation)
    assert bench.engine.view().output("CH1").responsible is None



# ---- raw queries ------------------------------------------------------------------------------------------
def test_only_the_profile_own_queries_are_asked(bench):
    s = bench.session()
    assert bench.engine.query(s, "CH1:VOLTage?") == "5.0000"
    for cmd in ("OUTPut CH1,ON", "*IDN?;OUTPut CH1,ON", "SYSTem:ERRor?"):
        with pytest.raises(DsoError, match="not one of"):
            bench.engine.query(s, cmd)
    assert bench.writes("OUTPut CH1,ON") == 0


# ---- outputs that cannot report themselves ----------------------------------------------------------------
def test_an_unreportable_output_switched_off_stays_answered_for_until_acknowledged(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.engine.apply(a, bench.auth(a), "CH3", on=True)
    bench.engine.apply(a, bench.auth(a), "CH3", on=False)
    assert bench.engine.view().output("CH3").needs_off
    bench.engine.end_session(a, clean=True)
    with pytest.raises(ControlDenied, match="CH3"):
        bench.engine.apply(b, bench.auth(b), "CH1", volts=1.0)
    bench.engine.acknowledge_off(b, "CH3")
    view = bench.engine.view().output("CH3")
    assert view.state == "unknown" and view.responsible is None and not view.needs_off
    bench.engine.apply(b, bench.auth(b), "CH1", volts=1.0)


def test_only_an_unreportable_output_that_was_sent_off_can_be_acknowledged(bench):
    a = bench.session("A")
    with pytest.raises(DsoError, match="reports its own state"):
        bench.engine.acknowledge_off(a, "CH1")
    bench.engine.apply(a, bench.auth(a), "CH3", on=True)
    with pytest.raises(DsoError, match="switch it off first"):
        bench.engine.acknowledge_off(a, "CH3")
    assert bench.engine.view().output("CH3").responsible == "A"


# ---- letting go while staying connected -------------------------------------------------------------------
def test_releasing_control_lets_another_program_in(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.engine.apply(a, bench.auth(a), "CH1", volts=1.0)
    assert bench.engine.release(a) is True
    assert bench.engine.view().controller is None
    bench.engine.apply(b, bench.auth(b), "CH1", volts=2.0)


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


# ---- while it is being switched ----------------------------------------------------------------------------
@pytest.mark.parametrize("on", [True, False])
def test_an_output_that_is_being_switched_is_neither_shown_on_nor_off(bench, on):
    s = bench.session()
    if not on:
        bench.on(s)
    seen = []
    bench.at(f"OUTPut CH1,{'ON' if on else 'OFF'}", lambda: seen.append(bench.engine.view().output("CH1")))
    bench.engine.apply(s, bench.auth(s), "CH1", on=on)
    assert seen[0].state == "unknown" and seen[0].uncertain is on     # (an ON on its way is in doubt)
    assert bench.engine.view().output("CH1").state == ("on" if on else "off")


def test_a_program_that_ended_cannot_confirm_an_output_off(bench):
    a, gone = bench.session("A"), bench.session("gone")
    bench.on(a, "CH3")
    bench.engine.apply(a, bench.auth(a), "CH3", on=False)
    bench.engine.end_session(gone, clean=True)
    for session in (gone, "never-opened"):
        with pytest.raises(DsoError):
            bench.engine.acknowledge_off(session, "CH3")
    assert bench.engine.view().output("CH3").responsible == "A"


def test_an_override_that_is_done_in_time_is_granted(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    result = bench.engine.override(b, expected_controller=a, expected_epoch=bench.engine.view().epoch,
                                   deadline=time.perf_counter() + 60)
    assert result.granted and bench.engine.view().controller == b


# ---- the service is stopping ---------------------------------------------------------------------------------
def test_a_service_that_is_stopping_switches_off_but_not_on(bench):
    s = bench.session()
    bench.on(s)
    told = []
    bench.engine.add_listener(told.append)
    bench.engine.stop_admitting("the service is stopping")
    assert told, "the programs are told"
    with pytest.raises(ControlDenied, match="stopping"):
        bench.on(s, "CH2")
    bench.engine.apply(s, None, "CH1", on=False)
    assert not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")


def test_an_on_under_way_when_the_service_stops_is_not_told_to_its_program(bench):
    """So it is not left on for it, however its session ends."""
    s = bench.session()
    stop = threading.Thread(target=lambda: bench.engine.stop_admitting("the service is stopping"))

    def on_is_being_checked():          # (after the ON went out: stopping waits for a write)
        bench.at("SYSTem:STATus?", lambda: (stop.start(), stop.join(5)))
    bench.at("OUTPut CH1,ON", on_is_being_checked)
    with pytest.raises(Interrupted, match="stopping"):
        bench.on(s)
    bench.engine.end_session(s, clean=True)
    assert bench.sim.on_history("CH1") == [True, False]


def test_a_level_that_is_not_a_number_is_refused_and_the_off_with_it_goes_out(load):
    s = load.session()
    with pytest.raises(ValueError, match="must be a number"):
        load.engine.apply_load(s, load.auth(s), level="2")
    assert not load.sim.trace, "refused before anything is asked of the instrument"
    load.engine.apply_load(s, load.auth(s), on=True)
    with pytest.raises(ValueError, match="must be a number"):
        load.engine.apply_load(s, load.auth(s), level="2", on=False)
    assert not load.sim.is_on(LOAD_INPUT)
