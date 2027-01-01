"""Carrying out plans on simulators, with something happening at a given step."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from metrideck.records.run_record import RunRecord
from metrideck.runner.faults import parse_simulation
from metrideck.runner.opened import Got
from metrideck.runner.run import Runner

from .conftest import check

At = dict[str, Callable[[Runner], Any]]

SMALL = """\
metrideck_plan: 1
name: small
roles:
  rail: {is: supply, max_volts: 13, max_amps: 1.5}
  sink: {is: load, max_amps: 1.2}
  dmm:  {is: meter}
steps:
  - id: power
    set_output: {role: rail, volts: 5, amps: 1, on: true}
  - id: load
    set_load: {role: sink, mode: CC, level: 0.5, on: true}
  - id: settle
    wait: {seconds: 600}
  - id: vout
    measure: {read: dmm.vdc, min: 3 V, max: 3.6 V}
  - id: after
    measure: {read: rail.CH1.voltage, min: 4.9, max: 5.1}
teardown:
  - id: load_off
    set_load: {role: sink, on: false}
"""


class Bench:
    """`go` carries a plan out. `at`: what happens when a step starts, before it does anything."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.events: list[dict[str, Any]] = []
        self.runner: Runner

    def go(self, text: str = SMALL, at: At | None = None, *, uut: str = "", ask=None, on_event=None, sim: str = "", clock=None,
           **binding: str) -> RunRecord:
        """`sim`: the text of a simulation file, without its first line. `clock`: a real one, so that guards have threads."""
        happens = dict(at or {})

        def heard(event) -> None:
            self.events.append(event)
            if event["event"] == "step_started" and event["step"] in happens:
                happens.pop(event["step"])(self.runner)
            if on_event is not None:
                on_event(event)

        checked = check(text, **binding)
        simulation = parse_simulation(f"metrideck_sim: 1\n{sim}", checked, source="sim.yaml") if sim else None
        self.runner = Runner(checked, uut=uut, runs_dir=self.folder, ask=ask, on_event=heard, simulation=simulation, clock=clock)
        record = self.runner.run()
        assert not happens, f"never came to {list(happens)}"
        assert RunRecord.load(record.folder) == record          # what is on the disk is what was returned
        return record


def says(role: str, *values: Any) -> Callable[[Runner], None]:
    """The instrument of a role gives these readings from now on, the last one for ever. An exception is raised."""
    def change(runner: Runner) -> None:
        left = list(values)

        def read(*_args: Any) -> Got:
            value = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(value, Exception):
                raise value
            return value if isinstance(value, Got) else Got(value, "V")
        runner.bench.opened[role].read = read                   # type: ignore[method-assign]
    return change


def statuses(record: RunRecord) -> dict[str, str]:
    return {step.name: step.status for step in record.steps}


def states(record: RunRecord) -> dict[str, str]:
    return {name: out.state for name, out in record.outputs.items()}
