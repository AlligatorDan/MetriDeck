"""Commands whose effect may come late: an ON or a setting that was sent, but not seen to take effect, is
answered for until it can no longer land (the profile's `late_command_window_ms`)."""
from __future__ import annotations

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ControlDenied, DsoError, StaleDecision, UncertainExecution, VerificationFailed

from .test_engine import Bench

WINDOW = 3.0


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


def _land_late(bench, after: float) -> None:
    """The delayed command takes effect once `after` seconds have passed (still inside the window)."""
    start = bench.clock.now

    def maybe(_s):
        if bench.clock.now - start >= after:
            bench.clock.on_sleep = None
            bench.sim.run_delayed()
    bench.clock.on_sleep = maybe


@pytest.mark.parametrize("how", ["garbled reply", "reads OFF twice"])
def test_safe_state_does_not_confirm_off_while_an_unseen_on_may_still_land(bench, how):
    s = bench.session()
    bench.sim.delay("OUTPut CH1,ON")
    if how == "garbled reply":
        bench.at("OUTPut CH1,ON", lambda: bench.sim.reply("SYSTem:STATus?", "ERR -113"))
    with pytest.raises(DsoError):
        bench.on(s)
    assert bench.engine.view().output("CH1").state == "unknown"
    _land_late(bench, after=2.0)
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
        bench.engine.apply(b, bench.auth(b), "CH2", on=True)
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
    assert bench.writes("OUTPut CH1,ON") == 1


def test_a_setting_that_may_still_land_blocks_changes_until_it_cannot(bench):
    s = bench.session()
    bench.sim.delay("CH1:VOLTage 30.0000")
    bench.sim.fail("CH1:VOLTage 30.0000", when="after", exc=OSError("cable"))
    with pytest.raises(DsoError):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=30.0)
    with pytest.raises(UncertainExecution, match="setting"):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=1.0, on=True)
    assert not bench.sim.is_on("CH1") and bench.writes("OUTPut CH1,ON") == 0
    bench.sim.run_delayed()                     # it lands, inside the window
    bench.clock.now += WINDOW
    seen = bench.auth(s)
    bench.engine.status(s)                      # the settings are looked at again: what was seen is stale
    with pytest.raises(StaleDecision):
        bench.engine.apply(s, seen, "CH1", on=True)
    assert bench.engine.view().output("CH1").v_set == 30.0
    bench.engine.apply(s, bench.auth(s), "CH1", volts=1.0, on=True)
    assert bench.sim.setting("CH1")[0] == 1.0 and bench.sim.is_on("CH1")


def test_ch3_after_an_unsure_on_can_be_confirmed_off_once_it_cannot_land(bench):
    s = bench.session()
    bench.sim.fail("OUTPut CH3,ON", when="after", exc=OSError("cable"))
    with pytest.raises(UncertainExecution):
        bench.on(s, "CH3")
    bench.engine.safe_state(s)
    bench.engine.acknowledge_off(s, "CH3")
    view = bench.engine.view().output("CH3")
    assert view.responsible is None and not view.needs_off and view.state == "unknown"
    assert bench.writes("OUTPut CH3,OFF") >= 2      # once at once, once after the window


def test_ch3_switched_off_right_after_on_is_sent_off_again_after_the_window(bench):
    s = bench.session()
    bench.on(s, "CH3")
    bench.engine.apply(s, bench.auth(s), "CH3", on=False)
    assert bench.writes("OUTPut CH3,OFF") == 2
    bench.engine.acknowledge_off(s, "CH3")
    assert bench.engine.view().output("CH3").responsible is None


def test_a_small_change_that_the_readback_cannot_show_stays_in_doubt(bench):
    """Within the tolerance of what was asked for, and just as it was before: the write may still take effect."""
    s = bench.session()
    bench.sim.ignore("CH1:VOLTage 5.0004")
    bench.engine.apply(s, bench.auth(s), "CH1", volts=5.0004)
    with pytest.raises(UncertainExecution, match="setting"):
        bench.on(s)
    assert bench.writes("OUTPut CH1,ON") == 0


def test_a_mode_that_did_not_change_when_asked_stays_in_doubt(load):
    s = load.session()
    write = load.engine.profile.mode_write("CR")
    load.sim.ignore(write)
    with pytest.raises(VerificationFailed, match="mode readback mismatch"):
        load.engine.apply_load(s, load.auth(s), mode="CR")
    assert load.writes(write) == 1
    with pytest.raises(UncertainExecution, match="setting"):
        load.engine.apply_load(s, load.auth(s), on=True)
    assert not load.sim.is_on(LOAD_INPUT)
