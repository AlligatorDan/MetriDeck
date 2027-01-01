"""The plans for the bench (`tools/bench_plans`) are right before somebody stands there with them."""
from __future__ import annotations

from pathlib import Path

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.runner import run_plan
from metrideck.runner.api import prepare

TOOLS = Path(__file__).resolve().parents[2] / "tools"
PLANS = sorted((TOOLS / "bench_plans").glob("*.yaml"))


@pytest.fixture(autouse=True)
def board(monkeypatch):
    """The Nucleo with its test program."""
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(TOOLS / "io_boards"))
    REGISTRY.reload()
    yield
    monkeypatch.undo()
    REGISTRY.reload()


def test_they_are_there():
    readme = (TOOLS / "bench_plans" / "README.md").read_text("utf-8")
    assert len(PLANS) == 7 and all(path.name in readme for path in PLANS)


@pytest.mark.parametrize("path", PLANS, ids=lambda p: p.stem)
def test_it_runs_on_simulators(path, tmp_path):
    """Everything in it works. What the simulators read fits no limit in particular."""
    bind = {"box": "nucleo-text"} if "{is: io" in path.read_text("utf-8") else {}
    checked = prepare(path, bind=bind, fake=True)
    assert not {"set_output", "set_load"} & {step.action.name for step in checked.steps}
    faults = [{"at": step.name, "scope.ch1.vpp": 2.0} for step in checked.steps[:1] if "scope" in checked.roles]
    record = run_plan(path, bind=bind, fake=True, faults=faults, runs_dir=tmp_path)
    assert record.verdict == {"measure_only": "DONE", "generator_fails": "FAIL", "filter_parts": "DONE", "stop_me": "DONE",
                              "interlock": "DONE"}.get(path.stem, "PASS"), record.why
