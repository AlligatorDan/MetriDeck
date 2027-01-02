"""Simulation files, and every fault at every step: whatever happens, every output is off, or the record says that it may not be."""
from __future__ import annotations

import pytest

from metrideck.runner.faults import parse_simulation
from metrideck.runner.fields import PlanError

from .bench import SMALL, Bench, states, statuses
from .conftest import BUCK, check, plan

GOOD_BOARD = """\
readings:
  dmm.primary: {is: 5.02, while: rail}
  scope.ch1.vpp: 0.012
  fixture.t_board: 31
"""


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path / "runs")


@pytest.fixture
def buck(bench):
    def run(faults: str = "", *, readings: str = GOOD_BOARD, **kw):
        return bench.go(BUCK, sim=readings + (f"faults:\n{faults}" if faults else ""), fixture="bench-fixture", **kw)
    return run


def wrong(text: str, of: str = BUCK) -> list[tuple[int | None, str]]:
    with pytest.raises(PlanError) as error:
        parse_simulation("metrideck_sim: 1\n" + text, check(of), source="sim.yaml")
    return [(p.line, p.text) for p in error.value.problems]


# ---- readings -------------------------------------------------------------------------------------------------
def test_a_good_board_passes(buck):
    record = buck()
    assert record.verdict == "PASS", record.why
    assert record.sim == "sim.yaml" and (record.folder / "sim.yaml").read_text("utf-8") == "metrideck_sim: 1\n" + GOOD_BOARD
    ripple = record.step("load_regulation[i_out=1.0].ripple").values[0]
    assert (ripple.value, ripple.unit, ripple.ok) == (0.012, "V", True)


def test_without_it_the_simulators_know_nothing_of_the_board(bench):
    record = bench.go(BUCK, fixture="bench-fixture")
    assert record.verdict == "ERROR" and "warm_up" in record.why and record.sim == ""


def test_readings_that_follow(bench):
    text = plan("""
- {id: off, measure: {read: dmm.primary}}
- {set_output: {role: rail, volts: 4, amps: 1, on: true}}
- {id: on, measure: {read: dmm.primary}}
- {set_load: {role: sink, mode: CC, level: 0.7, on: true}}
- {id: amps, measure: {read: rail.CH1.current}}
- {set_io: {role: fixture, fan: 40}}
- {id: hot, measure: {read: fixture.t_board}}""", """
rail: {is: supply, max_volts: 13, max_amps: 1.5}
sink: {is: load, max_amps: 1.2}
dmm: {is: meter}
fixture: {is: io, uses: [fan, t_board]}""")
    record = bench.go(text, fixture="bench-fixture", sim="readings:\n  dmm.primary: {follows: rail.volts}\n"
                      "  rail.CH1.current: {follows: sink.level, while: rail}\n  fixture.t_board: {follows: fixture.fan}\n")
    assert {name: record.step(name).values[0].value for name in ("off", "on", "amps", "hot")} == {
        "off": 0.0, "on": 4.0, "amps": 0.7, "hot": 40.0}


def test_a_value_with_a_unit(bench):
    record = bench.go(SMALL, sim="readings: {dmm.vdc: 3200 mV}\n")
    assert record.verdict == "PASS" and record.step("vout").values[0].value == 3.2


@pytest.mark.parametrize("value, verdict", [("2.5", "FAIL"), ("no_value", "FAIL"), ("3.3", "PASS")])
def test_a_wrong_reading(bench, value, verdict):
    record = bench.go(SMALL, sim=f"faults: [{{at: vout, dmm.vdc: {value}}}]\n")
    assert record.verdict == verdict and states(record) == {"rail.CH1": "off", "sink": "off"}
    assert record.notes[0].startswith("simulated: dmm.vdc ")


def test_a_reading_that_is_wrong_for_a_while(bench):
    text = SMALL.replace("max: 3.6 V}", "max: 3.6 V}\n  - wait: {seconds: 2}\n  - id: again\n    measure: {read: dmm.vdc, min: 3 V, max: 3.6 V}"
                         "\n    on_fail: continue").replace("  - id: vout\n", "  - id: vout\n    on_fail: continue\n")
    record = bench.go(text, sim="faults: [{at: vout, dmm.vdc: 9, for_s: 1}]\n")
    assert statuses(record)["vout"] == "failed" and statuses(record)["again"] == "passed"


# ---- time -----------------------------------------------------------------------------------------------------
def test_everything_shares_one_time(bench):
    """Ten minutes, and the board is still in contact: its timer of 2 s would have made it safe."""
    text = plan("""
- {set_io: {role: fixture, dut_power: on}}
- {set_output: {role: rail, volts: 4, amps: 1, on: true}}
- {wait: {seconds: 600}}
- {id: relay, measure: {read: fixture.dut_power, must_be: on}}""", """
rail: {is: supply, max_volts: 13, max_amps: 1.5}
fixture: {is: io, uses: [dut_power]}""")
    clocks = {}

    def look(runner):
        fixture, rail = (runner.bench.opened[name].driver for name in ("fixture", "rail"))
        clocks.update(run=runner._clock, board=fixture.sim.clock, supply=rail._backend.engine._clock._clock)
    record = bench.go(text, {"relay": look}, fixture="bench-fixture")
    assert record.verdict == "PASS", record.why
    assert clocks["run"] is clocks["board"] is clocks["supply"]


def test_it_happens_when_it_should(bench):
    record = bench.go(SMALL, sim="faults: [{after_s: 312, run: abort}]\n")
    settle = record.step("settle")
    assert record.verdict == "ABORTED" and settle.started + settle.seconds == pytest.approx(312, abs=1e-3)


def test_a_fault_of_a_round_happens_once_in_its_first_step(buck):
    record = buck("  - {at: 'load_regulation[i_out=500m]', dmm.primary: 4.2}\n")
    assert {n: s for n, s in statuses(record).items() if n.endswith("vout")} == {
        "load_regulation[i_out=0.1].vout": "passed", "load_regulation[i_out=500m].vout": "failed",
        "load_regulation[i_out=1.0].vout": "failed"}
    assert record.verdict == "FAIL" and sum(note.startswith("simulated:") for note in record.notes) == 1


# ---- every row of "How a run ends" -----------------------------------------------------------------------------
@pytest.mark.parametrize("faults, verdict, code, why, teardown", [
    ("", "PASS", 0, "", True),
    ("  - {at: 'load_regulation[i_out=1.0].vout', dmm.primary: 4.2}\n", "FAIL", 1, "4.2", True),
    ("  - {at: warm_up, dmm: no_answer}\n", "ERROR", 2, "does not answer", True),
    ("  - {at: warm_up, dmm.primary: 1}\n", "ERROR", 2, "not within 5 s", True),
    ("  - {at: warm_up, run: abort}\n", "ABORTED", 130, "stopped by a person", True),
    ("  - {at: warm_up, fixture.t_board: 95}\n  - {at: warm_up, dmm.primary: 1}\n", "TRIPPED", 2, "THERMAL_TRIP", False),
    ("  - {at: warm_up, run: emergency_abort}\n", "ABORTED", 130, "Emergency Abort", False),
    ("  - {at: warm_up, run: safe_state}\n", "ABORTED", 2, "has not asked for", False)])
def test_how_a_run_ends(buck, faults, verdict, code, why, teardown):
    record = buck(faults)
    assert (record.verdict, record.exit_code) == (verdict, code) and why in record.why, record.why
    assert {s.status for s in record.steps if s.teardown} == ({"done"} if teardown else {"not_run"})
    assert set(states(record).values()) <= {"off", "safe"}


def test_a_supply_that_trips(buck):
    """The output voltage goes with it. Without its supply, what the board does means nothing: an `ERROR`, not a `FAIL`."""
    record = buck("  - {at: 'load_regulation[i_out=1.0]', rail: ocp_trip}\n")
    assert record.verdict == "ERROR" and "rail.CH1 is off, and this run has not switched it off" in record.why
    assert states(record)["rail.CH1"] == "off"


def test_a_supply_that_trips_when_it_is_switched_on(buck):
    record = buck("  - {at: power, rail: ovp_trip}\n")
    assert record.verdict == "ERROR" and record.step("power").status == "error"
    # (it says that it is off, and said the same after the ON: that is not believed any more)
    assert states(record) == {"rail.CH1": "unconfirmed"} and "look at it" in record.outputs["rail.CH1"].detail


def test_a_relay_that_is_welded(buck):
    record = buck("  - {at: 'load_regulation[i_out=1.0]', fixture.dut_power: on}\n")
    assert record.verdict == "ERROR" and states(record)["fixture.dut_power"] == "may_be_on" and states(record)["rail.CH1"] == "off"


# ---- every fault at every step ---------------------------------------------------------------------------------
STEPS = ["power", "relay", "warm_up", "load_regulation[i_out=0.1]", "'load_regulation[i_out=500m].vout'", "teardown.#1", "teardown.#2"]
CANNOT_BE_SWITCHED = {"rail: no_answer", "rail: cable", "rail: ignores", "sink: no_answer", "sink: cable", "sink: ignores",
                      "fixture: cable", "fixture: hang", "fixture.dut_power: on"}
OTHERS = ["rail: ovp_trip", "rail: ocp_trip", "sink: ocp_trip", "dmm: no_answer", "dmm: cable", "scope: no_answer",
          "fixture: restart", "fixture: lost_command", "fixture: lost_reply", "fixture: late_reply", "fixture: garbled_reply",
          "fixture: wrong_reply", "fixture: ignored", "fixture.t_board: open", "fixture.t_board: nan", "fixture.lid: open",
          "fixture.t_board: {ramp_to: 95, over_s: 1}", "dmm.primary: no_value", "dmm.primary: 9", "run: abort",
          "run: emergency_abort", "run: safe_state"]


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("fault", [*sorted(CANNOT_BE_SWITCHED), *OTHERS])
def test_every_fault_at_every_step(buck, bench, step, fault):
    step = step if step.startswith("'") else f"'{step}'"
    really = {}

    def look(event):                                            # what the simulated instruments really do at the end
        if event["event"] == "run_ended":
            opened = bench.runner.bench.opened
            really.update({"rail.CH1": opened["rail"].driver.sim.is_on("CH1"), "sink": opened["sink"].driver.sim.is_on("input"),
                           "fixture.dut_power": opened["fixture"].driver.sim.outputs["dut_power"] != "off"})
    record = buck(f"  - {{at: {step}, {fault}}}\n", on_event=look)
    assert record.verdict != "UNFINISHED" and len(really) == 3
    for name, on in really.items():
        if on:
            assert states(record)[name] == "may_be_on", f"{name} is on, and the record says {states(record).get(name)}"
    left = [name for name, state in states(record).items() if state == "may_be_on"]
    if left:
        assert fault in CANNOT_BE_SWITCHED and record.verdict == "ERROR" and left[0] in record.why
    if fault not in CANNOT_BE_SWITCHED:
        assert not any(really.values())


# ---- mistakes -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, line, words", [
    ("reading: {}", 2, "has no 'reading'; did you mean 'readings'"),
    ("readings: {dmm.primry: 5}", 2, "did you mean 'primary'"),
    ("readings: {dmn.primary: 5}", 2, "did you mean 'dmm'"),
    ("readings: {dmm: 5}", 2, "ROLE.READING"),
    ("readings: {dmm.primary: 5 V}", 2, "does not say which unit"),
    ("readings: {dmm.vdc: 5 A}", 2, "is in V, not A"),
    ("readings: {dmm.primary: high}", 2, "not a number"),
    ("readings: {fixture.lid: ajar}", 2, "takes"),
    ("readings: {fixture.t_board: 900}", 2, "takes"),
    ("readings: {scope.ch9.vpp: 1}", 2, "no channel"),
    ("readings: {scope.ch1.vpp: 1, scope.1.vpp: 2}", 2, "given twice"),
    ("readings: {dmm.primary: {while: rail}}", 2, "either is or follows"),
    ("readings: {dmm.primary: {is: 5, while: dmm}}", 2, "goes on and off"),
    ("readings: {dmm.primary: {follows: rail.volt}}", 2, "did you mean 'volts'"),
    ("readings: {dmm.primary: {follows: fixture.dut_power}}", 2, "no setting 'dut_power'"),
    ("faults: [{rail: ocp_trip}]", 2, "needs to know when"),
    ("faults: [{at: power, after_s: 3, rail: ocp_trip}]", 2, "needs to know when"),
    ("faults: [{at: powr, rail: ocp_trip}]", 2, "did you mean 'power'"),
    ("faults: [{at: power}]", 2, "about one thing"),
    ("faults: [{at: power, rail: ocp_trip, sink: ocp_trip}]", 2, "not rail and sink"),
    ("faults: [{at: power, rail: ocp}]", 2, "no fault 'ocp'"),
    ("faults: [{at: power, dmm: ocp_trip}]", 2, "dmm has no fault 'ocp_trip'"),
    ("faults: [{at: power, run: stop}]", 2, "no fault 'stop'"),
    ("faults: [{at: power, rail: ocp_trip, for_s: 3}]", 2, "nothing that passes"),
    ("faults: [{at: power, fixture.t_board: {ramp_to: 95}}]", 2, "needs 'over_s'"),
    ("faults: [{at: power, fixture.lid: {ramp_to: open, over_s: 2}}]", 2, "needs a number")])
def test_mistakes(text, line, words):
    text = text.replace("{scope.ch1", "{scope.ch1")
    (found,) = wrong(text) if "{}" not in text else wrong(text.replace("{}", "{dmm.primary: 1}"))
    assert found[0] == line and words in found[1]


def test_all_mistakes_at_once():
    found = wrong("readings:\n  dmm.primry: 5\nfaults:\n  - {at: power, rail: nothing}\n  - {at: nowhere, rail: ocp_trip}\n")
    assert [line for line, _text in found] == [3, 5, 6]


def test_another_version():
    with pytest.raises(PlanError, match="version 1, not '2'"):
        parse_simulation("metrideck_sim: 2\n", check(BUCK))


def test_only_for_simulated_instruments(tmp_path):
    from dataclasses import replace

    from metrideck.runner.run import Runner

    checked = check(BUCK)
    with pytest.raises(ValueError, match="for simulated instruments"):
        Runner(replace(checked, simulated=False), runs_dir=tmp_path, simulation=parse_simulation("metrideck_sim: 1\n", checked))


@pytest.mark.parametrize("text", [
    "faults: [{at: power, fixture.fan: {ramp_to: 50, over_s: 2}}]",
    "faults: [{at: power, fixture.fan: {follows: rail.volts}}]",
    "readings: {fixture.fan: {is: 50, while: rail}}"])
def test_what_an_output_of_a_board_cannot_do(text):
    (found,) = wrong(text)
    assert found[0] == 2 and "fan is an output of the board" in found[1]
