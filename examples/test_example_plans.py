"""The two example test plans on simulated boards, a good one and bad ones.

    python -m pytest examples/test_example_plans.py -v

This is what you can do with your own plans, on your own PC or in CI: see that a good board passes, and that the plan notices
what it is there for. `run_plan` carries the plan out and returns its record. Ten simulated minutes take a moment.
The guide: docs/guides/test-plans.md
"""
from pathlib import Path

import pytest

from metrideck import PlanFailed
from metrideck.drivers.loader import REGISTRY
from metrideck.runner import run_plan

HERE = Path(__file__).parent


@pytest.fixture(autouse=True)
def boards(monkeypatch):
    """The description file of the example's I/O board is in `boards`. Your own is in your profile folder, and needs none of this."""
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(HERE / "boards"))
    REGISTRY.reload()
    yield
    monkeypatch.undo()
    REGISTRY.reload()


@pytest.fixture
def buck(tmp_path):
    def run(*faults):
        return run_plan(HERE / "buck_board.yaml", uut="SIM", fake=True, bind={"fixture": "buck-fixture"},
                        sim=HERE / "buck_board.sim.yaml", faults=faults, runs_dir=tmp_path)
    return run


@pytest.fixture
def rc_filter(tmp_path):
    def run(*faults):
        return run_plan(HERE / "rc_filter.yaml", uut="SIM", fake=True, sim=HERE / "rc_filter.sim.yaml", faults=faults,
                        runs_dir=tmp_path)
    return run


# ---- the buck converter ---------------------------------------------------------------------------------------
def test_a_good_buck_board_passes(buck):
    run = buck().assert_passed()                            # raises PlanFailed with the steps that failed
    assert run.step("efficiency").values[0].value == pytest.approx(0.90, abs=0.01)
    assert {out.state for out in run.outputs.values()} == {"off", "safe"}


def test_a_board_that_sags_under_load_fails(buck):
    run = buck({"at": "load_regulation[i_out=1.0]", "dmm.vdc": 4.7})
    assert run.verdict == "FAIL"
    assert [step.name for step in run.failed][0] == "load_regulation[i_out=1.0].vout"
    with pytest.raises(PlanFailed, match="4.7 V"):
        run.assert_passed()


def test_a_board_that_does_not_start_fails_at_once(buck):
    run = buck({"at": "power", "dmm.vdc": 0})
    assert run.verdict == "FAIL" and run.step("load_regulation[i_out=0.1].vout").status == "not_run"


def test_a_board_that_gets_too_hot_is_switched_off(buck):
    run = buck({"after_s": 300, "fixture.t_board": {"ramp_to": 95, "over_s": 20}})
    assert run.verdict == "TRIPPED" and run.trip.reason == "THERMAL_TRIP"
    assert 300 < run.trip.t < 320 and run.trip.value < 86          # (two readings of the board, a second apart)
    assert run.outputs["rail.CH1"].state == "off" and run.outputs["sink"].state == "off"


@pytest.mark.parametrize("fault", [{"fixture.lid": "open"}, {"fixture.t_board": "open"}, {"rail": "ocp_trip"}, {"fixture": "restart"},
                                   {"dmm": "no_answer"}])
def test_whatever_goes_wrong_it_does_not_pass_and_everything_is_off(buck, fault):
    run = buck({"at": "soak", **fault})
    assert run.verdict in ("FAIL", "ERROR", "TRIPPED")
    assert {out.state for out in run.outputs.values()} <= {"off", "safe"}


# ---- the filter -----------------------------------------------------------------------------------------------
def test_a_good_filter_passes(rc_filter):
    run = rc_filter().assert_passed()
    assert run.step("corner").values[0].value == pytest.approx(0.711, abs=0.001)
    assert run.outputs["gen.generator"].state == "off"


def test_a_capacitor_of_the_wrong_value_fails(rc_filter):
    run = rc_filter({"at": "response[freq=1.59k].shot", "scope.ch2.vpp": 3.8})      # what 33 nF instead of 100 nF gives there
    assert run.verdict == "FAIL" and [step.name for step in run.failed] == ["corner"]


def test_a_probe_that_has_come_off_fails(rc_filter):
    assert rc_filter({"at": "response[freq=1.59k]", "scope.ch1.vpp": "no_value"}).verdict == "FAIL"
