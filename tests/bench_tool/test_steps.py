"""The steps of the bench test, as they should go."""
from __future__ import annotations

import sys

import pytest

from .helpers import bad, run, switched_on

OWON = "owon-spe6103"
SDL = "siglent-sdl1020x"
SPD = "siglent-spd3303x"


# ---- as it should be --------------------------------------------------------------------------------------------------
def test_the_rehearsal_finds_everything_as_expected(tool, bench):
    b = bench()
    code, results = run(tool, b, "look", "killed")
    assert code == 0 and list(results) == ["look", "off_first", "first_on", "killed", "the_end"]
    assert not [w for r in results.values() for w in bad(r)]
    assert switched_on(b) == {"CH1"} and not b.sim.is_on("CH1")


def test_a_serial_supply_is_rehearsed_on_a_simulated_port(tool, bench):
    """Z16."""
    b = bench(OWON)
    code, results = run(tool, b, "look", "on_off")
    assert code == 0 and "on_off" in results and b.sim.on_history("CH1")[:2] == [True, False]


@pytest.mark.parametrize("model", [SPD, SDL])
def test_an_off_that_could_not_arrive_is_expected_to_go_out_once_the_cable_is_back(tool, bench, model):
    b = bench(model)
    code, results = run(tool, b, "cable")
    assert code == 0, bad(results["cable"])
    assert "OFF went out by itself" in " ".join(c["what"] for c in results["cable"]["checks"])


@pytest.mark.parametrize("args", [["--volts", "12"], ["--amps", "3"]])
def test_it_refuses_more_than_a_bench_test_needs(tool, monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["bench_outputs.py", "run", "--model", SPD, "--at", "x", *args])
    with pytest.raises(SystemExit):
        tool.main()
