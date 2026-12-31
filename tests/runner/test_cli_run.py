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
    ((), "add --fake, or --check"), (("--check", "--bind", "rail"), "expected ROLE=INSTRUMENT"),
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
    assert "says nothing about a board" in r.output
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

    from metrideck.cli_run import _ctrl_c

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
    with _ctrl_c(runner):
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
