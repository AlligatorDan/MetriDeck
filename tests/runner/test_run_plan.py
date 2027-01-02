"""`run_plan`: a test plan from Python and `pytest`."""
from __future__ import annotations

import json
import os
import signal

import pytest

from metrideck import CheckFailed, DsoError, PlanFailed
from metrideck.records.run_record import RunRecord, StepRecord
from metrideck.runner import run_plan
from metrideck.runner.fields import PlanError

from .bench import SMALL, states, statuses
from .conftest import BUCK, changed

GOOD = "metrideck_sim: 1\nreadings:\n  dmm.vdc: {is: 3.3, while: rail}   # a comment\n"


@pytest.fixture
def go(tmp_path):
    """`run_plan` with files of these texts."""
    def run(text: str = SMALL, *, sim: str | None = GOOD, **kw) -> RunRecord:
        path = tmp_path / "small.yaml"
        path.write_text(text, "utf-8")
        if sim is not None:
            (tmp_path / "good.yaml").write_text(sim, "utf-8")
            kw["sim"] = tmp_path / "good.yaml"
        return run_plan(path, fake=True, runs_dir=tmp_path / "runs", **kw)
    return run


def test_a_good_board(go, tmp_path):
    events = []
    run = go(uut="SN-1", operator="me", on_event=events.append)
    assert run.verdict == "PASS" and run.exit_code == 0 and run.simulated and run.sim == "good.yaml"
    assert (run.uut, run.operator) == ("SN-1", "me") and run.folder.parent == tmp_path / "runs"
    assert RunRecord.load(run.folder) == run
    assert [e["event"] for e in (events[0], events[-1])] == ["run_started", "run_ended"]
    assert run.assert_passed() is run


# ---- faults --------------------------------------------------------------------------------------------------------
def test_faults_besides_those_of_the_file(go, tmp_path):
    sim = GOOD + "faults:\n  - {at: load, rail.CH1.voltage: 5.01}\n"
    run = go(sim=sim, faults=[{"at": "vout", "dmm.vdc": 4.2}])
    assert run.verdict == "FAIL" and statuses(run)["vout"] == "failed"
    assert run.sim == "good.yaml + 1 fault from Python"
    assert [n for n in run.notes if n.startswith("simulated:")] == ["simulated: rail.CH1.voltage reads 5.01", "simulated: dmm.vdc reads 4.2"]
    # What is in the folder does the same again.
    again = run_plan(run.folder / "plan.yaml", fake=True, sim=run.folder / "sim.yaml", runs_dir=tmp_path / "again")
    assert (again.verdict, again.why, again.notes, statuses(again)) == (run.verdict, run.why, run.notes, statuses(run))


def test_faults_without_a_file(go):
    run = go(sim=None, faults=[{"after_s": 300, "dmm.vdc": 5.01}, {"after_s": 301.5, "run": "abort"}])
    assert run.verdict == "ABORTED" and run.sim == "2 faults from Python" and states(run)["rail.CH1"] == "off"
    assert (run.folder / "sim.yaml").is_file()


def test_the_file_stays_word_for_word_without_more_faults(go):
    assert (go().folder / "sim.yaml").read_text("utf-8") == GOOD
    assert (go(faults=[]).folder / "sim.yaml").read_text("utf-8") == GOOD


@pytest.mark.parametrize("fault, words", [
    ({"at": "vuot", "rail": "cable"}, "no step 'vuot'"), ({"rail": "cable"}, "needs to know when"),
    ({"at": "vout", "rail": "explodes"}, "no fault 'explodes'"), ({"at": "vout", "dmm.vdc": object()}, "object"),
    ({"at": "vout\n\nx", "rail": "cable"}, "no step"), ("cable", "a fault")])
def test_a_mistake_in_a_fault_says_which_one(go, tmp_path, fault, words):
    with pytest.raises(PlanError) as error:
        go(faults=[{"at": "vout", "rail": "cable"}, fault])
    assert "faults[1]" in str(error.value) and words in str(error.value)
    assert not (tmp_path / "runs").exists()


def test_a_mistake_in_the_file_has_its_line(go):
    with pytest.raises(PlanError, match=r"good\.yaml:3: "):
        go(sim=GOOD.replace("dmm.vdc", "dmn.vdc"), faults=[{"at": "vout", "rail": "cable"}])


def test_numbers_and_switches_as_python_has_them(go):
    run = go(faults=[{"at": "vout", "dmm.vdc": {"ramp_to": 1e-5, "over_s": 1}, "for_s": 2.5}])
    assert "simulated: dmm.vdc ramps to 1e-05 over 1 s for 2.5 s" in run.notes


# ---- the plan and its instruments -----------------------------------------------------------------------------------
def test_mistakes_in_a_plan(go, tmp_path):
    with pytest.raises(PlanError, match=r"small\.yaml:9: .*above the ceiling") as error:
        go(SMALL.replace("volts: 5,", "volts: 50,"))
    assert len(error.value.problems) == 1 and not (tmp_path / "runs").exists()


def test_binding(go, tmp_path):
    bench = tmp_path / "bench.yaml"
    bench.write_text("metrideck_bench: 1\nbind: {rail: owon-spe6103, sink: siglent-sdl1020x, other: x}\n", "utf-8")
    run = go(bench=bench, bind={"sink": "owon-oel3015"})
    assert (run.roles["rail"].instrument, run.roles["sink"].instrument) == ("owon-spe6103", "owon-oel3015")
    with pytest.raises(PlanError, match="no role 'rial'"):
        go(bind={"rial": "x"})


def test_a_board(go):
    run = go(BUCK, bind={"fixture": "bench-fixture"}, sim="metrideck_sim: 1\nreadings: {dmm.primary: 5, fixture.t_board: 30}\n",
             faults=[{"at": "load_regulation[i_out=0.1]", "fixture.t_board": {"ramp_to": 95, "over_s": 0.2}}])
    assert run.verdict == "TRIPPED" and run.trip.reason == "THERMAL_TRIP" and states(run)["rail.CH1"] in ("off", "safe")


def test_without_fake_the_instruments_are_those_of_the_list(tmp_path):
    """A model will do only for a simulator."""
    path = tmp_path / "small.yaml"
    path.write_text(SMALL, "utf-8")
    with pytest.raises(PlanError, match="no instrument is called 'rail'"):
        run_plan(path, runs_dir=tmp_path / "runs")
    with pytest.raises(PlanError, match="no instrument is called 'owon-spe6103'"):
        run_plan(path, bind={"rail": "owon-spe6103"}, runs_dir=tmp_path / "runs")
    with pytest.raises(ValueError, match="simulated instruments"):
        run_plan(path, sim="good.yaml")
    assert not (tmp_path / "runs").exists()


def test_somebody_answers(go):
    text = changed("  - id: settle\n", "  - operator: {ask: 'Green?'}\n  - id: settle\n", SMALL)
    asked = []
    assert go(text).verdict == "PASS"                               # (simulated: it answers itself)
    run = go(text, ask=lambda text, question: asked.append((text, question)))
    assert asked == [("Green?", True)] and run.verdict == "ABORTED"
    assert go(text, ask=lambda *_: False).verdict == "FAIL"


def test_nobody_answers_on_a_real_bench(tmp_path):
    """Only a simulated run answers itself: nobody has looked whether the LED is green."""
    path = tmp_path / "small.yaml"
    path.write_text("metrideck_plan: 1\nname: x\nsteps:\n  - operator: {ask: 'Green?'}\n", "utf-8")
    with pytest.raises(PlanError, match="nobody can answer here.*`ask`"):
        run_plan(path, runs_dir=tmp_path / "runs")
    assert run_plan(path, runs_dir=tmp_path / "runs", ask=lambda *_: True).verdict == "PASS"


# ---- Ctrl-C ---------------------------------------------------------------------------------------------------------
def test_ctrl_c_ends_the_run_first_and_then_the_script(go, tmp_path):
    """Otherwise `pytest` would go on with the next test."""
    before = signal.getsignal(signal.SIGINT)

    def press(event) -> None:
        if event["event"] == "step_started" and event["step"] == "settle":
            signal.raise_signal(signal.SIGINT)

    with pytest.raises(KeyboardInterrupt):
        go(on_event=press)
    folder, = (tmp_path / "runs").iterdir()
    run = RunRecord.load(folder)
    assert run.verdict == "ABORTED" and set(states(run).values()) == {"off"}
    assert signal.getsignal(signal.SIGINT) is before


# ---- assert_passed --------------------------------------------------------------------------------------------------
def test_what_has_failed_is_in_the_message(go):
    text = SMALL.replace("    measure: {read: dmm.vdc, min: 3 V, max: 3.6 V}\n",
                         "    measure: {read: dmm.vdc, min: 3 V, max: 3.6 V}\n    on_fail: continue\n")
    run = go(text, sim=GOOD.replace("3.3,", "4.2,") + "  rail.CH1.voltage: 4.1\n")
    with pytest.raises(PlanFailed) as error:
        run.assert_passed()
    said = str(error.value)
    assert said.startswith("FAIL: small") and "vout: dmm.vdc 4.2 V" in said and "after: rail.CH1.voltage 4.1 V" in said
    assert str(run.folder) in said and error.value.run is run
    assert isinstance(error.value, CheckFailed) and isinstance(error.value, DsoError)


@pytest.mark.parametrize("fault, words", [
    ({"at": "vout", "dmm": "no_answer"}, ("ERROR", "vout: ")), ({"at": "vout", "run": "abort"}, ("ABORTED", "stopped by a person")),
    ({"at": "vout", "run": "emergency_abort"}, ("ABORTED", "Emergency Abort"))])
def test_whatever_is_not_a_pass_raises(go, fault, words):
    with pytest.raises(PlanFailed) as error:
        go(faults=[fault]).assert_passed()
    assert all(word in str(error.value) for word in words)


def test_a_run_that_checked_nothing_has_not_passed(go):
    run = go("metrideck_plan: 1\nname: x\nsteps:\n  - wait: {seconds: 1}\n", sim=None)
    assert run.verdict == "DONE"
    with pytest.raises(PlanFailed, match="nothing was checked"):
        run.assert_passed()


@pytest.mark.parametrize("verdict", ["UNFINISHED", "", "pass", "SOMETHING_LATER"])
def test_only_pass_is_a_pass(verdict):
    with pytest.raises(PlanFailed):
        RunRecord(plan="x", verdict=verdict).assert_passed()


def test_a_long_list_of_failures_is_cut():
    run = RunRecord(plan="x", verdict="FAIL", why="s0: bad, and 49 more",
                    steps=[StepRecord(f"s{i}", "measure", status="failed", why="bad") for i in range(50)])
    with pytest.raises(PlanFailed) as error:
        run.assert_passed()
    assert "s19: bad" in str(error.value) and "s20: bad" not in str(error.value) and "and 30 more" in str(error.value)


# ---- the same as the command -----------------------------------------------------------------------------------------
def test_the_command_says_the_same(go, tmp_path):
    from click.testing import CliRunner

    from metrideck.cli import main

    run = go()
    r = CliRunner().invoke(main, ["--json", "run", str(tmp_path / "small.yaml"), "--fake", "--sim", str(tmp_path / "good.yaml"),
                                  "--out", str(tmp_path / "cli")])
    said, mine = json.loads(r.stdout), run.to_json()
    differ = {key for key in mine if said[key] != mine[key]}
    assert r.exit_code == 0 and differ <= {"id", "started", "ended", "folder"}, differ


def test_importing_it_needs_no_qt():
    import subprocess
    import sys

    code = "import sys; from metrideck.runner import run_plan; sys.exit(any(m.startswith('PySide6') for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], env={**os.environ}).returncode == 0
