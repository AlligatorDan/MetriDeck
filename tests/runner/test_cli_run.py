"""`metrideck run --check`."""
from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from metrideck.cli import main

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
    ((), "add --check"), (("--check", "--bind", "rail"), "expected ROLE=INSTRUMENT"),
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
