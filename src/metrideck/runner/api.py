"""A test plan from Python: `run_plan` does in one call what `metrideck run` does, which shares its parts."""
from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .bind import load_bench
from .check import CheckedPlan, check_plan
from .faults import load_simulation, with_faults
from .fields import PlanError, Problem
from .plan import load_plan
from .run import NotStarted, Runner

if TYPE_CHECKING:
    from ..records.run_record import RunRecord

only_simulated = False                      # `pytest --metrideck-fake`: no plan gets to a real instrument, whatever a test says


def run_plan(plan: str | Path, *, uut: str = "", operator: str = "", bind: Mapping[str, str] | None = None,
             bench: str | Path | None = None, fake: bool = False, sim: str | Path | None = None,
             faults: Iterable[Mapping[str, Any]] = (), runs_dir: str | Path | None = None,
             ask: Callable[[str, bool], bool | None] | None = None,
             on_event: Callable[[Mapping[str, Any]], None] | None = None) -> RunRecord:
    """Carry out a test plan and return its record: on the instruments of your bench, or with `fake=True` on simulators. It
    does not ask before it switches something, unlike `metrideck run`. Under `pytest --metrideck-fake` every plan is simulated.

    `bind`: role to instrument, before those of the file `bench`. `sim`: a simulation file, and `faults`: more entries for
    its list of faults, like `{"at": "load", "rail": "ocp_trip"}`. `runs_dir`: where the folder of the run goes (default:
    MetriDeck\\runs in the documents folder). `ask(text, question)` answers the plan's `operator` steps: True, False, or None
    to stop the run. A plan with such steps needs it, but a simulated run can answer itself. `on_event`: gets each line of the journal as it is written.

    However the run ends, it returns (`RunRecord.assert_passed` raises if it did not pass). It raises `PlanError` for mistakes
    in a file and `DsoError` if it cannot start: nothing has been switched then. Ctrl-C ends the run with everything
    switched off, and then raises `KeyboardInterrupt`; a second one is an Emergency Abort."""
    faults, fake = list(faults), fake or only_simulated
    if (sim is not None or faults) and not fake:
        raise ValueError("sim and faults are for simulated instruments: they need fake=True")
    checked = prepare(plan, bind=bind, bench=bench, fake=fake, can_answer=ask is not None)
    simulation = None if sim is None else load_simulation(sim, checked)
    if faults:
        simulation = with_faults(simulation, faults, checked)
    runner = Runner(checked, uut=uut, operator=operator, runs_dir=None if runs_dir is None else Path(runs_dir), ask=ask,
                    on_event=on_event, simulation=simulation)
    with stopped_by_ctrl_c(runner) as pressed:
        try:
            record = runner.run()
        except NotStarted as exc:
            if pressed.is_set():
                raise KeyboardInterrupt(str(exc)) from exc
            raise
    if pressed.is_set():
        raise KeyboardInterrupt(f"{record.verdict}: {record.why}. Record: {record.folder}")
    return record


def prepare(plan: str | Path, *, bind: Mapping[str, str] | None = None, bench: str | Path | None = None, fake: bool = False,
            can_answer: bool = True) -> CheckedPlan:
    """A plan with its instruments, checked. Nothing is opened. Raises `PlanError` with everything that is wrong."""
    loaded, bind = load_plan(plan), dict(bind or {})
    if unknown := [role for role in bind if role not in loaded.roles]:
        raise PlanError(str(plan), [Problem(None, f"bind: the plan has no role {role!r} (it has: "
                                                  f"{', '.join(loaded.roles) or 'none'})") for role in unknown])
    return check_plan(loaded, {**(load_bench(bench) if bench is not None else {}), **bind}, fake=fake, can_answer=can_answer)


@contextlib.contextmanager
def stopped_by_ctrl_c(runner: Runner) -> Iterator[threading.Event]:
    """The first one stops the run once the request to the instrument that is under way has its answer: cut off in the middle,
    the connection would be of no more use, and it is needed to switch off. The second one is an Emergency Abort. The event
    is set if there was one."""
    was_pressed = threading.Event()

    def pressed(_signal: int, _frame: object) -> None:
        was_pressed.set()
        if runner.stopping:
            runner.emergency_abort()
            return
        runner.stop()
        if runner.asking:
            raise KeyboardInterrupt

    if threading.current_thread() is not threading.main_thread():
        yield was_pressed
        return
    before = signal.signal(signal.SIGINT, pressed)
    try:
        yield was_pressed
    finally:
        signal.signal(signal.SIGINT, before)


__all__ = ["prepare", "run_plan", "stopped_by_ctrl_c"]
