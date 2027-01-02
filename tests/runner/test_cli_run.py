"""`metrideck run --check`."""
from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from metrideck.cli import main

from .bench import SMALL
from .conftest import BUCK, changed


@pytest.fixture
def cli(tmp_path):
    def run(text: str, *args: str, before: tuple[str, ...] = ()):
        path = tmp_path / "buck.yaml"
        path.write_text(text, "utf-8")
        return CliRunner().invoke(main, [*before, "run", str(path), *args])
    return run


FAKE = ("--check", "--fake", "--bind", "fixture=bench-fixture")


def test_a_good_plan(cli):
    r = cli(BUCK, *FAKE)
    assert r.exit_code == 0, r.output
    assert "no mistakes found (on simulators)" in r.output and "Steps (15):" in r.output
    assert "load_regulation[i_out=500m].vout" in r.output and "(goes on if it fails)" in r.output
    data = json.loads(cli(BUCK, *FAKE, before=("--json",)).output)
    assert data["ok"] and data["roles"]["rail"]["channel"] == "CH1" and len(data["steps"]) == 15


def test_mistakes(cli):
    text = changed("volts: 12,", "volts: 24,", changed("dut_power: on}", "dut_power: maybe}"))
    r = cli(text, *FAKE)
    assert r.exit_code == 2 and r.stdout == ""
    assert "buck.yaml:14: set_output: volts: 24 V is above" in r.stderr and "buck.yaml:16: dut_power takes" in r.stderr
    r = cli(text, *FAKE, before=("--json",))
    data = json.loads(r.stdout)
    assert r.exit_code == 2 and not data["ok"] and [p["line"] for p in data["problems"]] == [14, 16]


def test_a_plan_that_can_never_pass_says_so(cli):
    text = "metrideck_plan: 1\nname: x\nsteps:\n  - wait: {seconds: 1}\n"
    assert "never passed" in cli(text, "--check").output


@pytest.mark.parametrize("args, words", [
    (("--check", "--yes"), "takes no --uut"), (("--check", "--bind", "rail"), "expected ROLE=INSTRUMENT"),
    (("--check", "--bind", "a=b", "--bind", "a=c"), "given twice"), (("--check", "--fake", "--bind", "rial=x"), "no role 'rial'")])
def test_wrong_options(cli, args, words):
    r = cli(BUCK, *args)
    assert r.exit_code == 2 and words in r.output


def test_bindings_from_a_file_and_from_the_command_line(cli, tmp_path):
    bench = tmp_path / "bench.yaml"
    bench.write_text("metrideck_bench: 1\nbind: {fixture: bench-fixture, rail: owon-spe6103, other: x}\n", "utf-8")
    assert "OWON SPE6103" in cli(BUCK, "--check", "--fake", "--bench", str(bench)).output
    r = cli(BUCK, "--check", "--fake", "--bench", str(bench), "--bind", "rail=siglent-spd3303x")
    assert "Siglent" in r.output and r.exit_code == 0


def test_an_operator_step_in_a_script(cli):
    text = "metrideck_plan: 1\nname: x\nsteps:\n  - operator: {ask: 'Green?'}\n"
    assert "nobody can answer" in cli(text, "--check").output
    assert cli(text, "--check", "--fake").exit_code == 0


# ---- carrying it out -------------------------------------------------------------------------------------------
@pytest.fixture
def go(cli, tmp_path):
    def run(text: str, *args: str, **kw):
        return cli(text, "--fake", "--out", str(tmp_path / "runs"), *args, **kw)
    return run


def folders(tmp_path):
    return sorted((tmp_path / "runs").glob("*")) if (tmp_path / "runs").exists() else []


def test_pass(go, tmp_path):
    r = go(SMALL, "--uut", "SN-1", "--operator", "me", "--junit", str(tmp_path / "out.xml"))
    assert r.exit_code == 0, r.output
    assert "PASS: small, SN-1" in r.output and "Outputs: rail.CH1 off, sink off" in r.output
    assert "the verdict means nothing" in r.output
    folder, = folders(tmp_path)
    assert str(folder) in r.output and json.loads((folder / "run.json").read_text("utf-8"))["operator"] == "me"
    assert 'errors="0"' in (tmp_path / "out.xml").read_text("utf-8")


def test_fail(go, tmp_path):
    text = changed("max: 3.6 V", "max: 3.1 V", SMALL)
    r = go(text, "--junit", str(tmp_path / "out.xml"))
    assert r.exit_code == 1 and "FAIL: small. vout: dmm.vdc 3.301 V (it has to be" in r.output
    assert 'failures="1"' in (tmp_path / "out.xml").read_text("utf-8")


def test_as_json(go):
    r = go(changed("max: 3.6 V", "max: 3.1 V", SMALL), before=("--json",))
    data = json.loads(r.stdout)
    assert r.exit_code == 1 and data["verdict"] == "FAIL" and data["simulated"] is True and data["exit_code"] == 1


SIM = """\
metrideck_sim: 1
readings:
  dmm.primary: {is: 5.02, while: rail}
  scope.ch1.vpp: 0.012
  fixture.t_board: 31
"""
TOO_HOT = SIM + "faults:\n  - {at: relay, fixture.t_board: 95}\n"


@pytest.fixture
def sim(go, tmp_path):
    def run(text: str, *args: str, **kw):
        path = tmp_path / "good_board.yaml"
        path.write_text(text, "utf-8")
        return go(BUCK, "--bind", "fixture=bench-fixture", "--sim", str(path), *args, **kw)
    return run


def test_a_simulated_board(sim):
    r = sim(SIM)
    assert r.exit_code == 0 and "PASS: 5 V buck board" in r.output, r.output
    assert "which read what good_board.yaml says: the result says nothing about a board" in r.output
    assert "Guards: fixture.t_board 31 to 31 degC, fixture.lid closed" in r.output


def test_a_guard_trips(sim, tmp_path):
    r = sim(TOO_HOT, "--junit", str(tmp_path / "out.xml"))
    assert r.exit_code == 2 and "TRIPPED: 5 V buck board. THERMAL_TRIP: fixture.t_board 95 degC (it has to be at most 80)" in r.output
    assert "TRIP  THERMAL_TRIP" in r.output and "locked until each is enabled again" in r.output
    xml = (tmp_path / "out.xml").read_text("utf-8")
    assert 'name="trip" value="THERMAL_TRIP"' in xml and "TRIPPED: THERMAL_TRIP" in xml and "guard: fixture.t_board 31 to 95" in xml
    data = json.loads(sim(TOO_HOT, before=("--json",)).stdout)
    assert data["trip"]["reason"] == "THERMAL_TRIP" and data["guards"][0]["highest"] == 95 and data["sim"] == "good_board.yaml"


def test_a_mistake_in_a_simulation_file(sim, tmp_path):
    r = sim(SIM.replace("dmm.primary", "dmm.primry"))
    assert r.exit_code == 2 and "good_board.yaml:3: " in r.output and "did you mean 'primary'" in r.output
    assert not folders(tmp_path)


def test_a_simulation_file_is_checked_with_the_plan(cli, tmp_path):
    path = tmp_path / "sim.yaml"
    path.write_text(SIM.replace("t_board: 31", "t_board: 900"), "utf-8")
    r = cli(BUCK, *FAKE, "--sim", str(path))
    assert r.exit_code == 2 and "sim.yaml:5: " in r.output
    path.write_text(SIM, "utf-8")
    assert cli(BUCK, *FAKE, "--sim", str(path)).exit_code == 0
    r = cli(BUCK, "--check", "--sim", str(path))
    assert r.exit_code == 2 and "it needs --fake" in r.output


def test_a_run_that_does_not_start(sim, tmp_path):
    r = sim(SIM.replace("t_board: 31", "t_board: 95"))
    assert r.exit_code == 2 and "does not start: a guard would end it at once" in r.output and not folders(tmp_path)


def test_a_mistake_carries_nothing_out(go, tmp_path):
    r = go(changed("volts: 5", "volts: 24", SMALL))
    assert r.exit_code == 2 and "is above" in r.output and not folders(tmp_path)


def test_it_cannot_start(go, tmp_path):
    (tmp_path / "runs").write_text("a file")
    r = go(SMALL)
    assert r.exit_code == 2 and "Traceback" not in r.output and "PASS" not in r.output


def test_a_junit_file_that_cannot_be_written(go, tmp_path):
    (tmp_path / "taken").write_text("a file")
    r = go(SMALL, "--junit", str(tmp_path / "taken" / "out.xml"))
    assert r.exit_code == 2 and "PASS: small" in r.output


@pytest.mark.parametrize("option", [("--uut", "x"), ("--operator", "x"), ("--junit", "x.xml"), ("--out", "x")])
def test_options_that_a_check_does_not_take(cli, option):
    r = cli(SMALL, "--check", "--fake", *option)
    assert r.exit_code == 2 and "--check carries nothing out" in r.output


def test_ctrl_c(monkeypatch):
    """Once: stop. Twice: Emergency Abort. While a person is asked, the question ends, too."""
    import signal
    import threading

    from metrideck.runner.api import stopped_by_ctrl_c

    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals need the main thread")

    class FakeRunner:
        stopping, asking = False, False
        did: list[str] = []

        def stop(self):
            self.stopping = True
            self.did.append("stop")

        def emergency_abort(self):
            self.did.append("emergency")
    runner, before = FakeRunner(), signal.getsignal(signal.SIGINT)
    with stopped_by_ctrl_c(runner):
        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGINT)
        assert runner.did == ["stop", "emergency"]
        runner.stopping, runner.asking = False, True
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGINT)
    assert signal.getsignal(signal.SIGINT) is before


@pytest.mark.parametrize("typed, question, answer", [
    ("y\n", True, True), ("n\n", True, False), ("\nmaybe\ny\n", True, True), ("", True, None), ("\n", False, True), ("", False, None)])
def test_what_a_person_answers(typed, question, answer):
    import click

    from metrideck.cli_run import _ask

    got = []
    CliRunner().invoke(click.command()(lambda: got.append(_ask("Green?", question))), input=typed)
    assert got == [answer]


# ---- an output that has no Ω, as a pipe on Windows -------------------------------------------------------------
OHMS = changed("measure: {read: dmm.vdc, min: 3 V, max: 3.6 V}", "measure: {read: dmm.res, min: 1 Ω, max: 2 Ω}", SMALL)


@pytest.mark.parametrize("before", [(), ("--json",)])
def test_an_output_without_the_ohm_sign(tmp_path, before):
    path = tmp_path / "ohms.yaml"
    path.write_text(OHMS, "utf-8")
    xml = tmp_path / "out.xml"
    pipe = CliRunner(charset="cp1252")
    r = pipe.invoke(main, [*before, "run", str(path), "--fake", "--out", str(tmp_path / "runs"), "--junit", str(xml)])
    assert r.exit_code == 1 and "Ω" in xml.read_text("utf-8"), r.output
    if before:
        data = json.loads(r.stdout)
        assert data["verdict"] == "FAIL" and "Ω" in data["why"]
    else:
        assert "FAIL: small. vout: dmm.res" in r.stdout and "ohm" in r.stdout and "Outputs: rail.CH1 off" in r.stdout
    checked = pipe.invoke(main, [*before, "run", str(path), "--fake", "--check"])
    assert checked.exit_code == 0, checked.output
    path.write_text(changed("max: 2 Ω", "max: 2 A", OHMS), "utf-8")             # the mistake names Ω
    wrong = pipe.invoke(main, [*before, "run", str(path), "--fake", "--check"])
    assert wrong.exit_code == 2 and (json.loads(wrong.stdout)["ok"] is False if before else "error: " in wrong.stderr)


def test_the_junit_file_is_there_before_the_result_is_printed(go, tmp_path, monkeypatch):
    from metrideck import cli_run

    def broken(_record):
        raise OSError("nobody reads stdout")
    monkeypatch.setattr(cli_run, "_result", broken)
    r = go(SMALL, "--junit", str(tmp_path / "out.xml"))
    assert r.exit_code == 2 and (tmp_path / "out.xml").exists()


# ---- the report of the run -------------------------------------------------------------------------------------
TOO_LOW = changed("max: 3.6 V", "max: 3.1 V", SMALL)


@pytest.mark.parametrize("text, args, files", [
    (SMALL, (), {"report.html"}), (TOO_LOW, (), {"report.html"}), (SMALL, ("--excel",), {"report.html", "report.xlsx"}),
    (SMALL, ("--report", "failed"), set()), (TOO_LOW, ("--report", "failed", "--excel"), {"report.html", "report.xlsx"}),
    (TOO_LOW, ("--report", "never"), set())])
def test_when_there_is_a_report(go, tmp_path, text, args, files):
    r = go(text, *args)
    assert r.exit_code == (1 if text is TOO_LOW else 0), r.output
    [folder] = folders(tmp_path)
    assert {p.name for p in folder.glob("report.*")} == files
    assert all(f"Report: {folder / name}" in r.stdout for name in files)


@pytest.mark.parametrize("trouble", [OSError("the disk is full"), RuntimeError("a mistake"), KeyboardInterrupt()])
@pytest.mark.parametrize("text, code", [(SMALL, 0), (TOO_LOW, 1)])
def test_a_report_that_cannot_be_written_changes_nothing_about_the_result(go, monkeypatch, trouble, text, code):
    from metrideck.records import run_report

    def broken(_record):
        raise trouble
    monkeypatch.setattr(run_report, "write_html", broken)
    r = go(text)
    assert r.exit_code == code and "the report could not be written" in r.stderr and "metrideck report" in r.stderr


def test_json_stays_json_with_a_report(go, tmp_path):
    r = go(SMALL, "--excel", before=("--json",))
    assert json.loads(r.stdout)["verdict"] == "PASS" and len(list(folders(tmp_path)[0].glob("report.*"))) == 2


def test_wrong_report_options(cli, go):
    assert "leave out --report never" in go(SMALL, "--report", "never", "--excel").output
    assert "takes no --uut" in cli(SMALL, "--check", "--excel").output
