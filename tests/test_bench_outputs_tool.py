"""`tools/bench_outputs.py`, the guided bench test: its rehearsal on a simulated instrument, and what it does when the
person at the bench sees something else than it expects."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parent.parent / "tools" / "bench_outputs.py"


@pytest.fixture
def tool(monkeypatch):
    spec = importlib.util.spec_from_file_location("bench_outputs", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("METRIDECK_SERVICE_DIR", "METRIDECK_INSTRUMENTS", "METRIDECK_DESK_CONFIG"):
        monkeypatch.setenv(name, "")            # the tool sets them: put back afterwards
    return module


def _rehearse(tool, folder, person_type, *steps):
    sims = {"dut1": tool.SimServer("siglent-spd3303x")}
    bench = tool.Bench(folder, [("siglent-spd3303x", sims["dut1"].address)], person_type(sims), 0.1, 3.3)
    code = tool.run(bench, list(steps))
    return code, sims["dut1"].sim, json.loads((folder / "results.json").read_text("utf-8"))


def test_the_rehearsal_finds_everything_as_expected(tool, tmp_path):
    code, sim, results = _rehearse(tool, tmp_path, tool.Person, "look", "killed")
    assert code == 0 and [r["step"] for r in results] == ["look", "killed"]
    assert all(c["ok"] is True for r in results for c in r["checks"])
    assert True in sim.on_history("CH1") and not sim.is_on("CH1")


def test_looking_sends_nothing_but_questions(tool, tmp_path):
    code, sim, _results = _rehearse(tool, tmp_path, tool.Person, "look")
    assert code == 0
    assert not [e.detail for e in sim.trace if e.kind == "recv" and "?" not in e.detail]


def test_it_stops_and_switches_off_when_the_person_sees_it_on(tool, tmp_path):
    class Sees(tool.Person):
        def ask(self, text, sim=None):
            return False if "is CH1 OFF" in text else super().ask(text, sim)

    code, sim, results = _rehearse(tool, tmp_path, Sees, "killed", "left_on")
    assert code == 1 and [r["step"] for r in results] == ["killed"] and "ON where it has to be off" in results[0]["stopped"]
    assert [e.detail for e in sim.trace if e.kind == "recv" and "OFF" in e.detail][-1] == "OUTPut CH3,OFF"     # Safe State


def test_ctrl_c_ends_with_everything_off(tool, tmp_path):
    class Leaves(tool.Person):
        def ask(self, text, sim=None):
            if "is CH1 ON" in text:
                raise KeyboardInterrupt
            return super().ask(text, sim)

    code, sim, _results = _rehearse(tool, tmp_path, Leaves, "killed")
    assert code == 1 and sim.on_history("CH1") == [True, False]


@pytest.mark.parametrize("args", [["--volts", "12"], ["--amps", "3"]])
def test_it_refuses_more_than_a_bench_test_needs(tool, monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["bench_outputs.py", "run", "--model", "siglent-spd3303x", "--at", "x", *args])
    with pytest.raises(SystemExit):
        tool.main()
