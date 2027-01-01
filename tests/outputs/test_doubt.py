"""When an ON or a setting may still take effect, and what a read of the instrument can and cannot prove about it.
What was sent, but not seen to take effect, is answered for until it can no longer land (the profile's
`late_command_window_ms`).

* The window in which a late ON can land starts once ON has gone out, not when it was reserved.
* A read never ends the doubt about an ON that was not seen to land; only an OFF sent once it can no longer land does.
  An ON that the instrument's own report contradicted needs a person's word that it is off.
* A setting that may still take effect is on record before it is written, so a restart keeps the doubt. A setting that
  already has the value asked for is not written again: its readback could not show that the write took effect.
* An ON still in doubt counts as live: settings change in the safe order."""
from __future__ import annotations

import threading

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ControlDenied, DsoError, StaleDecision, UncertainExecution, VerificationFailed

from .rig import LOAD_ON, OFF1, OFF3, ON1, STATE, VOLTS, WINDOW, Bench, Pause, caught, in_thread, land_late
from .test_profile import _compile, _supply


# ---- an ON that may still land --------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["garbled reply", "reads OFF twice"])
def test_safe_state_does_not_confirm_off_while_an_unseen_on_may_still_land(bench, how):
    s = bench.session()
    bench.sim.delay(ON1)
    if how == "garbled reply":
        bench.at(ON1, lambda: bench.sim.reply(STATE, "ERR -113"))
    with pytest.raises(DsoError):
        bench.on(s)
    assert bench.engine.view().output("CH1").state == "unknown"
    land_late(bench, after=2.0)
    stop = bench.engine.safe_state(bench.session("panel"))
    bench.sim.run_delayed()                     # (if it had not landed yet, it would now)
    # It read OFF after the ON went out (or may have): from then on, only a person can say that it is off.
    assert {r.channel: r.outcome for r in stop.results}["CH1"] == "unconfirmed"
    assert not bench.sim.is_on("CH1") and bench.sim.on_history("CH1") == [True, False]


def test_a_slow_relay_that_fails_the_check_still_answers_for_the_output(bench):
    s = bench.session("A")
    bench.sim.lag("CH1", reads=4)       # (looked at twice, and asked twice each time)
    with pytest.raises(VerificationFailed, match="may still go on"):
        bench.on(s)
    assert bench.sim.is_on("CH1")
    assert bench.engine.view().output("CH1").state == "unknown"
    assert bench.engine.release(s) is False
    b = bench.session("B")
    with pytest.raises(ControlDenied):
        bench.on(b, "CH2")
    assert not bench.sim.is_on("CH2")


def test_an_on_seen_to_land_is_not_waited_for(bench):
    s = bench.session()
    bench.on(s)
    start = bench.clock.now
    stop = bench.engine.safe_state(s)
    assert stop.results[0].outcome == "confirmed" and bench.clock.now - start < 1.0


def test_on_to_an_output_already_on_sends_nothing(bench):
    s = bench.session()
    bench.on(s)
    bench.on(s)
    assert bench.writes(ON1) == 1


def test_ch3_after_an_unsure_on_can_be_confirmed_off_once_it_cannot_land(bench):
    s = bench.session()
    bench.sim.fail("OUTPut CH3,ON", when="after", exc=OSError("cable"))
    with pytest.raises(UncertainExecution):
        bench.on(s, "CH3")
    bench.engine.safe_state(s)
    bench.engine.acknowledge_off(s, "CH3")
    view = bench.engine.view().output("CH3")
    assert view.responsible is None and not view.needs_off and view.state == "unknown"
    assert bench.writes(OFF3) >= 2      # once at once, once after the window


def test_ch3_switched_off_right_after_on_is_sent_off_again_after_the_window(bench):
    s = bench.session()
    bench.on(s, "CH3")
    bench.off(s, "CH3")
    assert bench.writes(OFF3) == 2
    bench.engine.acknowledge_off(s, "CH3")
    assert bench.engine.view().output("CH3").responsible is None


def test_a_slow_look_before_on_does_not_use_up_the_window(bench):
    s = bench.session()
    bench.engine.status(s)
    sent: list[float] = []
    bench.once({STATE: lambda: bench.clock.sleep(1.5),         # the look just before ON
                ON1: lambda: sent.append(bench.clock.now)})
    bench.sim.delay(ON1)
    with pytest.raises(VerificationFailed):
        bench.on(s)
    land_late(bench, WINDOW - 0.1, start=sent[0])          # it lands late, but within the window after it went out
    stop = bench.engine.safe_state(s)
    assert not bench.sim.is_on("CH1")
    assert stop.results[0].outcome != "confirmed" or bench.clock.now - sent[0] >= WINDOW


def test_a_slow_record_before_on_does_not_let_the_session_go(bench):
    s = bench.session()
    bench.engine._on_state = lambda *_: bench.clock.sleep(WINDOW + 0.1)
    bench.on(s)
    assert bench.sim.is_on("CH1")
    view = bench.engine.view().output("CH1")
    assert view.state == "on" and view.responsible_session == s
    assert bench.engine.release(s) is False


# ---- what a read can prove ------------------------------------------------------------------------------------------
def test_a_late_report_of_off_does_not_end_the_doubt_about_an_on(bench):
    s = bench.session()
    bench.sim.lag("CH1", reads=3)                       # it went on; it says so only on the fourth look
    with pytest.raises(VerificationFailed):
        bench.on(s)
    assert bench.sim.is_on("CH1")
    bench.clock.sleep(WINDOW + 0.1)
    bench.engine.status(s)                              # the third look still says OFF
    assert bench.engine.view().output("CH1").uncertain
    assert bench.engine.release(s) is False


def test_an_on_that_was_contradicted_and_then_switched_off_waits_for_a_persons_word(bench):
    s = bench.session()
    bench.sim.delay(ON1)                    # not executed: it reads OFF, which contradicts the ON
    with pytest.raises(VerificationFailed):
        bench.on(s)
    stop = bench.engine.safe_state(s)
    assert stop.results[0].outcome == "unconfirmed"
    bench.engine.acknowledge_off(s, "CH1")
    view = bench.engine.view().output("CH1")
    assert not view.needs_off and view.responsible is None
    assert bench.writes(OFF1) >= 2, "OFF went out again once the ON could no longer land"


@pytest.mark.parametrize("cut", [False, True], ids=["read back", "the link failed"])
def test_an_on_that_the_instruments_report_contradicts_is_not_confirmed_off_by_that_report(bench, cut):
    a = bench.session("A")
    bench.sim.lag("CH1", reads=10)
    bench.sim.ignore(OFF1, count=10)
    if cut:
        bench.sim.fail(ON1, when="after", exc=OSError("cut"))
    assert isinstance(caught(lambda: bench.on(a)), UncertainExecution if cut else VerificationFailed)
    assert bench.sim.is_on("CH1")
    assert bench.engine.safe_state(a).results[0].outcome != "confirmed"
    view = bench.engine.view().output("CH1")
    assert view.state != "off" and view.needs_off and view.contradicted


def test_a_late_on_inside_the_window_does_not_make_a_confirmed_safe_state(bench):
    a = bench.session("A")
    bench.engine.status(a)
    bench.sim.delay(ON1)
    bench.sim.fail(ON1, when="after", exc=OSError("cut"))
    assert isinstance(caught(lambda: bench.on(a)), UncertainExecution)
    bench.sim.lag("CH1", reads=10)
    bench.sim.ignore(OFF1, count=10)
    bench.at(OFF1, bench.sim.run_delayed)
    result = bench.engine.safe_state(a).results[0]
    assert bench.sim.is_on("CH1")
    assert result.outcome != "confirmed"
    assert bench.engine.view().output("CH1").state != "off"


def test_a_lost_on_that_did_not_land_needs_a_persons_word_after_its_off(bench):
    """The report was never seen to follow that ON, so its OFF is no proof: a person confirms it."""
    a = bench.session("A")
    bench.engine.status(a)
    bench.sim.fail(ON1, when="before", exc=OSError("cut"))
    assert isinstance(caught(lambda: bench.on(a)), UncertainExecution)
    result = bench.engine.safe_state(a).results[0]
    assert result.outcome == "unconfirmed"
    bench.engine.acknowledge_off(a, "CH1", generation=bench.generation("CH1"))
    assert not bench.engine.view().output("CH1").needs_off


def test_an_off_after_a_lost_on_that_was_then_seen_on_is_confirmed(bench):
    a = bench.session("A")
    bench.sim.fail(ON1, when="after", exc=OSError("lost"))
    assert isinstance(caught(lambda: bench.on(a)), UncertainExecution)
    assert bench.engine.status(a).output("CH1").state == "on"
    result = bench.engine.safe_state(a).results[0]
    assert result.outcome == "confirmed"
    assert not bench.engine.view().output("CH1").contradicted


# ---- a setting that may still land ----------------------------------------------------------------------------------
def test_a_setting_that_may_still_land_blocks_changes_until_it_cannot(bench):
    s = bench.session()
    bench.sim.delay("CH1:VOLTage 30.0000")
    bench.sim.fail("CH1:VOLTage 30.0000", when="after", exc=OSError("cable"))
    with pytest.raises(DsoError):
        bench.apply(s, volts=30.0)
    with pytest.raises(UncertainExecution, match="setting"):
        bench.apply(s, volts=1.0, on=True)
    assert not bench.sim.is_on("CH1") and bench.writes(ON1) == 0
    bench.sim.run_delayed()                     # it lands, inside the window
    bench.clock.now += WINDOW
    seen = bench.auth(s)
    bench.engine.status(s)                      # the settings are looked at again: what was seen is stale
    with pytest.raises(StaleDecision):
        bench.engine.apply(s, seen, "CH1", on=True)
    assert bench.engine.view().output("CH1").v_set == 30.0
    bench.apply(s, volts=1.0, on=True)
    assert bench.sim.setting("CH1")[0] == 1.0 and bench.sim.is_on("CH1")


def test_a_small_change_that_the_readback_cannot_show_stays_in_doubt(bench):
    """Within the tolerance of what was asked for, and just as it was before: the write may still take effect."""
    s = bench.session()
    bench.sim.ignore("CH1:VOLTage 5.0004")
    bench.apply(s, volts=5.0004)
    with pytest.raises(UncertainExecution, match="setting"):
        bench.on(s)
    assert bench.writes(ON1) == 0


def test_a_mode_that_did_not_change_when_asked_stays_in_doubt(load):
    s = load.session()
    write = load.engine.profile.mode_write("CR")
    load.sim.ignore(write)
    with pytest.raises(VerificationFailed, match="mode readback mismatch"):
        load.set_load(s, mode="CR")
    assert load.writes(write) == 1
    with pytest.raises(UncertainExecution, match="setting"):
        load.set_load(s, on=True)
    assert not load.sim.is_on(LOAD_INPUT)


def test_a_setting_in_doubt_is_on_record_before_it_is_written(bench):
    s, cmd, at_write = bench.session(), "CH1:VOLTage 30.0000", []
    bench.apply(s, volts=1)
    bench.at(cmd, lambda: at_write.append(bench.records[-1]))
    bench.sim.delay(cmd)
    bench.sim.fail(cmd, when="after", exc=OSError("cable"))
    with pytest.raises(DsoError):
        bench.apply(s, volts=30)
    for records in (at_write[0], bench.records[-1]):
        assert [(r["channel"], r["settings_uncertain"]) for r in records] == [("CH1", True)]


def test_a_setting_in_doubt_is_still_in_doubt_after_a_restart(bench):
    s, cmd = bench.session(), "CH1:VOLTage 30.0000"
    bench.sim.delay(cmd)
    bench.sim.fail(cmd, when="after", exc=OSError("cable"))
    with pytest.raises(DsoError):
        bench.apply(s, volts=30)
    bench.engine.end_session(s, clean=True)
    bench.engine.close()
    with bench.restarted(bench.records[-1]) as e:
        b = e.open_session("after", pid=2)
        e.status(b)
        with pytest.raises(UncertainExecution):
            e.apply(b, e.auth(b), "CH1", volts=1, on=True)
        assert not bench.sim.is_on("CH1")
        bench.sim.run_delayed()                         # it lands, within the window after the restart
        bench.clock.sleep(WINDOW + 0.1)
        with pytest.raises(StaleDecision):
            e.apply(b, e.auth(b), "CH1", volts=1, on=True)
        e.status(b)
        e.apply(b, e.auth(b), "CH1", volts=1, on=True)
        assert bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 1.0


def test_a_setting_that_already_has_the_value_is_not_written_again(bench):
    s = bench.session()
    bench.apply(s, volts=30)
    bench.sim.delay("CH1:VOLTage 30.0000")
    bench.apply(s, volts=30)   # nothing to change: nothing that could land late
    bench.apply(s, volts=1, on=True)
    bench.sim.run_delayed()
    assert bench.sim.setting("CH1")[0] == 1.0
    assert bench.writes("CH1:VOLTage 30.0000") == 1


@pytest.mark.parametrize("model, kw, cmd", [
    ("kiprim-dc310s", {"volts": 5, "amps": 5 / 3}, "CURRent 1.667"),
    ("owon-oel3015", {"mode": "CC", "level": 2 / 3}, "CURRent 0.667")])
@pytest.mark.parametrize("live", [False, True])
def test_nor_is_one_that_was_asked_for_with_more_decimals_than_are_sent(model, kw, cmd, live):
    """1.6667 A goes out as 1.667 A: the output that has 1.667 A already has what was asked for."""
    b = Bench(model)
    change = b.apply if "volts" in kw else b.set_load
    try:
        s = b.session()
        change(s, on=True, **kw)
        if not live:
            change(s, on=False)
        result = change(s, on=True, **kw)
        assert result.output.state == "on" and b.writes(cmd) == 1
        assert not b.engine._outputs[result.channel].settings_doubt()
    finally:
        b.engine.close()


def test_a_setting_that_the_instrument_gets_too_coarsely_is_refused_each_time():
    """That it already has what would be sent does not make that what was asked for."""
    data = _supply()
    data["commands"]["set_current"]["write"] = "{ch}:CURRent {value:.1f}"
    b = Bench(profile=_compile(data).profile)
    try:
        s = b.session()
        for _ in range(2):
            with pytest.raises(VerificationFailed, match="asked 1.26, got 1.3"):
                b.apply(s, amps=1.26, on=True)
            b.clock.now += WINDOW
            b.engine.status(s)
        assert not b.sim.is_on("CH1") and b.writes("CH1:CURRent 1.3") == 1
    finally:
        b.engine.close()


def test_a_setting_that_cannot_be_read_back_stays_in_doubt():
    data = _supply()
    del data["commands"]["set_voltage"]["query"]
    data["commands"]["set_voltage"]["readback_verify"] = False
    b = Bench(profile=_compile(data).profile)
    try:
        a = b.session("A")
        b.sim.delay("CH1:VOLTage 30.0000")
        b.apply(a, volts=30)
        assert b.engine.view().output("CH1").responsible is None
        assert isinstance(caught(lambda: b.apply(a, volts=1, on=True)), UncertainExecution)
        assert not b.sim.is_on("CH1")
    finally:
        b.engine.close()


# ---- what is changed while an ON is in doubt ------------------------------------------------------------------------
def test_an_on_in_doubt_changes_settings_in_the_live_order(bench):
    s = bench.session()
    bench.sim.delay(ON1)
    with pytest.raises(VerificationFailed):
        bench.on(s)
    bench.apply(s, volts=5, amps=0.006)
    bench.once({"CH1:VOLTage 20.0000": bench.sim.run_delayed})    # the ON lands as the voltage goes up
    bench.apply(s, volts=20, amps=0.001)
    sent = [e.detail for e in bench.sim.trace if e.kind == "recv"]
    assert sent.index("CH1:CURRent 0.0010") < sent.index("CH1:VOLTage 20.0000")


def test_a_load_input_on_in_doubt_changes_mode_only_once_it_is_off_and_confirmed(load):
    s, to_cr = load.session(), load.engine.profile.mode_write("CR")
    load.sim.delay(LOAD_ON)
    with pytest.raises(VerificationFailed):
        load.set_load(s, on=True)
    with pytest.raises(UncertainExecution, match="mode was not changed"):
        load.set_load(s, mode="CR", level=50)
    assert load.writes(to_cr) == 0
    load.set_load(s, on=False)
    load.sim.run_delayed()                      # (the late ON lands: so a person looks)
    load.set_load(s, on=False)
    load.engine.acknowledge_off(s, LOAD_INPUT, generation=load.generation(LOAD_INPUT))
    load.set_load(s, mode="CR", level=50)
    assert load.sim.load_mode == "CR" and not load.sim.load_on


def test_a_mode_change_waits_for_no_on_in_doubt(load):
    a = load.session("A")
    to_cr = load.engine.profile.mode_write("CR")
    load.sim.delay(LOAD_ON)
    caught(lambda: load.set_load(a, on=True))
    assert load.engine.view().output(LOAD_INPUT).contradicted
    load.at(to_cr, load.sim.run_delayed)
    out = caught(lambda: load.set_load(a, mode="CR", level=50))
    assert isinstance(out, UncertainExecution)
    assert load.sim.load_mode == "CC"
    assert load.writes(to_cr) == 0


def test_off_with_settings_on_an_output_that_may_be_on_changes_no_setting(bench):
    """An OFF that is not proven is no OFF to change settings behind."""
    a = bench.session("A")
    bench.apply(a, amps=0.006)
    bench.sim.lag("CH1", reads=20)
    bench.sim.ignore(OFF1, count=10)
    caught(lambda: bench.on(a))
    out = caught(lambda: bench.apply(a, on=False, volts=20, amps=0.001))
    assert isinstance(out, UncertainExecution)
    assert bench.sim.setting("CH1") == (5.0, pytest.approx(0.006))


def test_a_live_change_stops_if_the_setting_that_must_go_down_does_not(bench):
    s = bench.session()
    bench.apply(s, volts=5.0, amps=0.006, on=True)
    bench.sim.ignore("CH1:CURRent 0.0010")
    with pytest.raises(VerificationFailed, match="did not go down"):
        bench.apply(s, volts=20.0, amps=0.001)
    assert bench.sim.setting("CH1") == (5.0, 0.006)


# ---- what is read while a setting may land is not kept --------------------------------------------------------------
def test_a_reading_taken_while_a_setting_may_land_is_not_kept(bench):
    a = bench.session("A")
    bench.engine.status(a)
    bench.sim.delay("CH1:VOLTage 30.0000")
    caught(lambda: bench.apply(a, volts=30))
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
    caught(lambda: load.set_load(a, level=2))
    assert load.engine.status(a).output(LOAD_INPUT).level is None
    load.sim.run_delayed()
    load.clock.sleep(10)
    assert load.engine.status(a, measure=False).output(LOAD_INPUT).level is None
    assert load.engine.status(a).output(LOAD_INPUT).level == 2.0


def _being_verified(bench, a):
    """A setting of 30 V that has arrived, and is just being read back."""
    pause = Pause()
    bench.sim.hook = lambda cmd, _conn: pause() if cmd == VOLTS and bench.sim.setting("CH1")[0] == 30 else None
    t, _ = in_thread(lambda: bench.apply(a, volts=30))
    assert pause.inside.wait(5)
    return t, pause


def test_a_view_while_a_setting_is_being_verified_shows_no_settings(bench):
    a = bench.session()
    bench.engine.status(a)
    t, pause = _being_verified(bench, a)
    meanwhile = bench.engine.view().output("CH1").v_set
    pause.go.set()
    t.join(5)
    assert meanwhile is None and bench.engine.view().output("CH1").v_set == 30.0


def test_a_setting_that_lands_after_control_moved_makes_earlier_decisions_stale(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.engine.status(a)
    t, pause = _being_verified(bench, a)
    f = bench.engine.submit_apply(b, None, "CH2", on=False)     # moves control and the epoch
    seen = bench.engine.view().epoch
    pause.go.set()
    t.join(5)
    f.result(5)
    assert bench.engine.view().epoch != seen


# ---- a restart ------------------------------------------------------------------------------------------------------
def test_a_restart_with_a_pending_safe_state_knows_the_inherited_on_before_it_switches_off(bench):
    """The Safe State that was under way is done again only once what was inherited is known: its first record
    still has the ON that may land, and it does not confirm OFF while that ON could."""
    bench.engine.close()
    writes, wrote = [], threading.Event()

    def on_state(records, _latch):
        writes.append([r["channel"] for r in records])
        wrote.set()

    def inherited():
        wrote.wait(1.0)             # (a Safe State that runs before this is read has written by now)
        yield {"channel": "CH1", "session": "A", "pid": 1, "needs_off": False, "uncertain": True, "contradicted": False,
               "settings_uncertain": False}
    with bench.restarted(inherited(), on_state=on_state,
                         latch={"revision": 1, "pending": True, "by": "A", "at": 0.0}) as e:
        e.status(e.open_session("B"))
        assert writes and "CH1" in writes[0]
        assert e.view().last_stop.results[0].outcome != "confirmed"
