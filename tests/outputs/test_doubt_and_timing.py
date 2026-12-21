"""Second review (Astra, 2026-12-20), group 1: when an ON or a setting may still take effect, and what a read of
the instrument can and cannot prove about it.

- The window in which a late ON can land starts once ON has gone out, not when it was reserved (C1).
- A read never ends the doubt about an ON that was not seen to land; only an OFF sent once it can no longer land
  does (C6). An ON that the instrument's own report contradicted needs a person's word that it is off.
- A setting that may still take effect is on record before it is written, so a restart keeps the doubt, and
  `preserved()` waits it out before it restores and switches on again (C5). A setting that already has the value
  asked for is not written again: its readback could not show that the write took effect.
- An ON still in doubt counts as live: settings change in the safe order (C7)."""
from __future__ import annotations

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError, StaleDecision, UncertainExecution, VerificationFailed
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled

from .test_engine import Bench

WINDOW = 3.0


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


def _hooks(bench, **actions) -> None:
    """Run `actions[cmd]()` once (on the executor thread) when `cmd` reaches the instrument."""
    pending = dict(actions)

    def hook(received: str, _conn) -> None:
        action = pending.pop(received, None)
        if action is not None:
            action()
    bench.sim.hook = hook


def _land_within(bench, start: float, after: float) -> None:
    """Delayed commands take effect once `after` seconds have passed since `start` (inside the window)."""
    def maybe(_s):
        if bench.clock.now - start >= after:
            bench.clock.on_sleep = None
            bench.sim.run_delayed()
    bench.clock.on_sleep = maybe


# ---- C1: the window starts once ON has gone out ------------------------------------------------------------
def test_a_slow_look_before_on_does_not_use_up_the_window(bench):
    s = bench.session()
    bench.engine.status(s)
    sent: list[float] = []
    _hooks(bench, **{"SYSTem:STATus?": lambda: bench.clock.sleep(1.5),        # the look just before ON
                     "OUTPut CH1,ON": lambda: sent.append(bench.clock.now)})
    bench.sim.delay("OUTPut CH1,ON")
    with pytest.raises(VerificationFailed):
        bench.on(s)
    _land_within(bench, sent[0], WINDOW - 0.1)          # it lands late, but within the window after it went out
    stop = bench.engine.safe_state(s)
    assert not bench.sim.is_on("CH1")
    assert stop.results[0].outcome != "confirmed" or bench.clock.now - sent[0] >= WINDOW


def test_a_slow_record_before_on_does_not_let_the_session_go(bench):
    s = bench.session()
    bench.engine._on_obligations = lambda _records: bench.clock.sleep(WINDOW + 0.1)
    bench.on(s)
    assert bench.sim.is_on("CH1")
    view = bench.engine.view().output("CH1")
    assert view.state == "on" and view.responsible_session == s
    assert bench.engine.release(s) is False


# ---- C6: what a read can prove -----------------------------------------------------------------------------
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


def test_an_on_its_own_report_contradicted_is_not_confirmed_off_by_that_report(bench):
    s = bench.session()
    bench.sim.lag("CH1", reads=10)
    bench.sim.ignore("OUTPut CH1,OFF", count=10)
    with pytest.raises(VerificationFailed):
        bench.on(s)
    assert bench.sim.is_on("CH1")
    stop = bench.engine.safe_state(s)
    assert stop.results[0].outcome != "confirmed"
    assert bench.engine.view().output("CH1").needs_off


def test_an_on_that_was_contradicted_and_then_switched_off_waits_for_a_persons_word(bench):
    s = bench.session()
    bench.sim.delay("OUTPut CH1,ON")                    # not executed: it reads OFF, which contradicts the ON
    with pytest.raises(VerificationFailed):
        bench.on(s)
    stop = bench.engine.safe_state(s)
    assert stop.results[0].outcome == "unconfirmed"
    bench.engine.acknowledge_off(s, "CH1")
    view = bench.engine.view().output("CH1")
    assert not view.needs_off and view.responsible is None
    assert bench.writes("OUTPut CH1,OFF") >= 2, "OFF went out again once the ON could no longer land"


# ---- C5: settings that may still take effect --------------------------------------------------------------
def _late_setting(bench, s, volts: float = 30.0) -> float:
    cmd = f"CH1:VOLTage {volts:.4f}"
    sent: list[float] = []
    _hooks(bench, **{cmd: lambda: sent.append(bench.clock.now)})
    bench.sim.delay(cmd)
    bench.sim.fail(cmd, when="after", exc=OSError("cable"))
    with pytest.raises((UncertainExecution, DsoError)):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=volts)
    return sent[0]


def test_a_setting_in_doubt_is_on_record_before_it_is_written(bench):
    records: list[list[dict]] = []
    bench.engine._on_obligations = lambda r: records.append(r)
    s = bench.session()
    bench.engine.apply(s, bench.auth(s), "CH1", volts=1)
    seen_at_write: list[list[dict]] = []
    _hooks(bench, **{"CH1:VOLTage 30.0000": lambda: seen_at_write.append(records[-1] if records else [])})
    bench.sim.delay("CH1:VOLTage 30.0000")
    bench.sim.fail("CH1:VOLTage 30.0000", when="after", exc=OSError("cable"))
    with pytest.raises((UncertainExecution, DsoError)):
        bench.engine.apply(s, bench.auth(s), "CH1", volts=30)
    assert any(r["channel"] == "CH1" and r.get("settings_uncertain") for r in seen_at_write[0])
    assert any(r["channel"] == "CH1" and r.get("settings_uncertain") for r in records[-1])


def test_a_setting_in_doubt_is_still_in_doubt_after_a_restart(bench):
    records: list[list[dict]] = []
    bench.engine._on_obligations = lambda r: records.append(r)
    s = bench.session()
    _late_setting(bench, s)
    bench.engine.end_session(s, clean=True)
    bench.engine.close()
    restarted = OutputEngine(compiled(bench.profile), bench.sim.connect, instrument_id="bench",
                             clock=bench.clock, sleep=bench.clock.sleep, inherited=records[-1])
    try:
        b = restarted.open_session("after", pid=2)
        restarted.status(b)
        with pytest.raises(UncertainExecution):
            restarted.apply(b, restarted.auth(b), "CH1", volts=1, on=True)
        assert not bench.sim.is_on("CH1")
        bench.sim.run_delayed()                         # it lands, within the window after the restart
        bench.clock.sleep(WINDOW + 0.1)
        with pytest.raises(StaleDecision):
            restarted.apply(b, restarted.auth(b), "CH1", volts=1, on=True)
        restarted.status(b)
        restarted.apply(b, restarted.auth(b), "CH1", volts=1, on=True)
        assert bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 1.0
    finally:
        restarted.close()


def test_preserved_waits_out_a_setting_in_doubt_before_it_switches_back_on(bench):
    s = bench.session()
    bench.engine.apply(s, bench.auth(s), "CH1", volts=5, on=True)
    handle = bench.engine.begin_preserve(s, bench.auth(s))
    bench.engine.apply(s, bench.auth(s), "CH2", volts=6)
    _late_setting(bench, s)
    # the 30 V write takes effect late, inside its window: once the block's end has looked at the settings
    _hooks(bench, **{"OUTPut CH1,OFF": bench.sim.run_delayed})
    report = bench.engine.finish_preserve(s, handle, normal=True)
    assert not report.errors, report.errors
    assert bench.sim.is_on("CH1")
    assert bench.sim.setting("CH1")[0] == 5.0, "the late 30 V was seen and undone before CH1 went on again"


def test_a_setting_that_already_has_the_value_is_not_written_again(bench):
    s = bench.session()
    bench.engine.apply(s, bench.auth(s), "CH1", volts=30)
    bench.sim.delay("CH1:VOLTage 30.0000")
    bench.engine.apply(s, bench.auth(s), "CH1", volts=30)   # nothing to change: nothing that could land late
    bench.engine.apply(s, bench.auth(s), "CH1", volts=1, on=True)
    bench.sim.run_delayed()
    assert bench.sim.setting("CH1")[0] == 1.0
    assert bench.writes("CH1:VOLTage 30.0000") == 1


# ---- C7: an ON in doubt is live -----------------------------------------------------------------------------
def test_an_on_in_doubt_changes_settings_in_the_live_order(bench):
    s = bench.session()
    bench.sim.delay("OUTPut CH1,ON")
    with pytest.raises(VerificationFailed):
        bench.on(s)
    bench.engine.apply(s, bench.auth(s), "CH1", volts=5, amps=0.006)
    _hooks(bench, **{"CH1:VOLTage 20.0000": bench.sim.run_delayed})    # the ON lands as the voltage goes up
    bench.engine.apply(s, bench.auth(s), "CH1", volts=20, amps=0.001)
    sent = [e.detail for e in bench.sim.trace if e.kind == "recv"]
    assert sent.index("CH1:CURRent 0.0010") < sent.index("CH1:VOLTage 20.0000")


def test_a_load_input_on_in_doubt_changes_mode_only_once_it_is_off_and_confirmed():
    b = Bench("siglent-sdl1020x")
    try:
        s = b.session()
        p = b.engine.profile
        b.sim.delay(p.switch_command(LOAD_INPUT, True))
        with pytest.raises(VerificationFailed):
            b.engine.apply_load(s, b.auth(s), on=True)
        with pytest.raises(UncertainExecution, match="mode was not changed"):
            b.engine.apply_load(s, b.auth(s), mode="CR", level=50)
        assert b.writes(p.mode_write("CR")) == 0
        b.engine.apply_load(s, b.auth(s), on=False)
        b.sim.run_delayed()                         # (the late ON lands: so a person looks)
        b.engine.apply_load(s, b.auth(s), on=False)
        b.engine.acknowledge_off(s, LOAD_INPUT, generation=b.engine.view().output(LOAD_INPUT).off_generation)
        b.engine.apply_load(s, b.auth(s), mode="CR", level=50)
        assert b.sim.load_mode == "CR" and not b.sim.load_on
    finally:
        b.engine.close()
