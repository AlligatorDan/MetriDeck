"""What a run has switched on is made safe without it: then it does not go on as if nothing had happened, and never passes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from metrideck.auxio.sim import VirtualClock
from metrideck.errors import DsoError
from metrideck.runner.opened import OpenBench, _EngineTime

from .bench import Bench, states
from .conftest import changed, plan

ROLES = """
rail: {is: supply, max_volts: 13, max_amps: 1.5}
sink: {is: load, max_amps: 1.2}
dmm: {is: meter}
fixture: {is: io, uses: [dut_power, t_board, lid]}"""
STEPS = """
- {id: relay, set_io: {role: fixture, dut_power: on}}
- {id: power, set_output: {role: rail, volts: 5, amps: 1, on: true}}
- {id: soak, wait: {seconds: 600}}
- {id: vout, measure: {read: dmm.vdc, min: 3 V}}"""
PLAN = plan(STEPS, ROLES)
GUARDED = PLAN + "guards:\n  - {read: fixture.t_board, max: 80, trip: THERMAL_TRIP, every_s: 300}\n"
GOOD = "readings: {dmm.vdc: 3.3, fixture.t_board: 25}\n"


@pytest.fixture
def go(tmp_path):
    bench = Bench(tmp_path / "runs")

    def run(text: str = PLAN, faults: str = "", at=None):
        return bench.go(text, at, sim=GOOD + (f"faults: [{faults}]\n" if faults else ""), fixture="bench-fixture")
    return run


@pytest.mark.parametrize("fault", ["cable", "hang", "restart"])
def test_a_board_that_nobody_guards(go, fault):
    """Its relay has dropped. The multimeter goes on showing what it did, as far as the simulation knows."""
    record = go(faults=f"{{after_s: 50, fixture: {fault}}}")
    assert record.verdict == "ERROR" and "fixture" in record.why, record.why
    assert record.step("vout").status == "not_run" and record.step("soak").status == "aborted"
    assert states(record)["rail.CH1"] == "off"


def test_it_ends_soon(go):
    soak = go(faults="{after_s: 50, fixture: hang}").step("soak")
    assert 50 < soak.started + soak.seconds < 64             # (it is tried for 10 s whether the board answers again)


def test_a_cable_that_is_only_loose_for_a_moment(go):
    assert go(faults="{after_s: 50, fixture: cable, for_s: 0.3}").verdict == "PASS"


def test_a_guard_on_that_board_comes_first(go):
    """Even one that looks only every five minutes: lost contact is its business, and that is a trip."""
    record = go(GUARDED, "{after_s: 50, fixture: cable}")
    assert record.trip.reason == "SENSOR_FAULT" and 50 < record.trip.t < 64 and "TRIPPED, SENSOR_FAULT" in record.why
    assert record.verdict == "ERROR" and states(record)["fixture.dut_power"] == "may_be_on"     # (without its cable, who knows)


def test_somebody_takes_the_supply_over(go):
    def take(runner) -> None:
        engine = runner.bench.opened["rail"].driver._backend.engine
        view = engine.view()
        engine.override(engine.open_session("somebody", pid=1), expected_controller=view.controller, expected_epoch=view.epoch)
    record = go(at={"soak": take})
    assert record.verdict == "ERROR" and "rail" in record.why and record.step("vout").status == "not_run"
    assert set(states(record).values()) <= {"off", "safe"}


def test_a_supply_that_goes_off_by_itself(go):
    """Nobody reads the supply, and the multimeter goes on showing what it did."""
    record = go(faults="{after_s: 50, rail: ocp_trip}")
    soak = record.step("soak")
    assert record.verdict == "ERROR" and "rail.CH1 is off" in record.why and record.step("vout").status == "not_run"
    assert 50 < soak.started + soak.seconds < 52 and states(record)["rail.CH1"] == "off"


def test_a_generator_that_goes_off_by_itself(go):
    text = plan("""
- {id: gen, set_generator: {role: gen, shape: sine, freq: 1000, amplitude: 1, on: true}}
- {id: soak, wait: {seconds: 600}}
- {id: vout, measure: {read: dmm.vdc, min: 3 V}}""", "gen: {is: generator}\ndmm: {is: meter}\nfixture: {is: io, uses: [t_board]}")
    off = {"soak": lambda runner: runner.bench.opened["gen"].driver.transport.state.update({"DDS:SWIT": False})}
    record = go(text, at=off)
    assert record.verdict == "ERROR" and "gen.generator is off" in record.why and record.step("vout").status == "not_run"
    assert go(text).verdict == "PASS"


def test_a_supply_that_does_not_answer_once(go):
    """One lost reply does not end an hour of testing. Nobody knows what a supply does that stays silent."""
    def silent(times: int):
        def change(runner) -> None:
            driver, left = runner.bench.opened["rail"].driver, [None] * times
            real = driver.status

            def status(**kw):
                if left:
                    left.pop()
                    raise DsoError("no answer")
                return real(**kw)
            driver.status = status
        return change
    assert go(at={"soak": silent(1)}).verdict == "PASS"
    record = go(at={"soak": silent(2)})
    assert record.verdict == "ERROR" and "rail does not say whether it is still on: no answer" in record.why


def test_a_safe_state_that_comes_between_the_two_looks(go, monkeypatch):
    """It was not there yet when the run looked for one, and has taken the control away when it looks for that."""
    real, missed = OpenBench.locked, []

    def locked(self):
        why = real(self)
        if why and not missed:
            missed.append(why)
            return ""
        return why
    monkeypatch.setattr(OpenBench, "locked", locked)
    record = go(faults="{after_s: 50, run: safe_state}")
    assert missed and (record.verdict, record.exit_code) == ("ABORTED", 2) and "has not asked for" in record.why


def test_a_board_that_is_only_read_was_never_controlled(go):
    text = changed("- {id: relay, set_io: {role: fixture, dut_power: on}}", "- {id: t, measure: {read: fixture.t_board, max: 50}}", PLAN)
    assert go(text).verdict == "PASS"


def test_many_short_waits_of_the_others_do_not_starve_a_board():
    """A load that is set takes two seconds of short waits. In reality the service gives the board its signs of life meanwhile."""
    clock, heard = VirtualClock(), [0.0]
    board = SimpleNamespace(driver=SimpleNamespace(view=lambda: heard.append(clock())))
    time = _EngineTime(clock, lambda: [board])
    for seconds in [0.08] * 50 + [0.25] * 4 + [3.0] + [0.001] * 2000:
        time.sleep(seconds)
    assert clock() == pytest.approx(10.0)
    assert max(later - before for before, later in zip(heard, [*heard[1:], clock()])) < 0.5
