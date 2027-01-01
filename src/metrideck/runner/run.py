"""Carrying out a plan that has been checked: the steps in order, the end with everything off, the verdict, the record."""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from ..auxio.sim import VirtualClock
from ..config import DeskConfig
from ..records.library import Library
from ..records.run_record import (BENCH, EXIT_CODES, JOURNAL, PLAN, Journal, OutputRecord, RunRecord, Value, new_run_folder)
from ..waveform import Capture
from .check import CheckedPlan, CheckedStep
from .opened import NAME, OpenBench
from .steps import Outcome, StepError, carry_out

log = logging.getLogger(__name__)

_LOOK_EVERY_S = 0.5                         # while it waits: has somebody stopped it, or used Safe State?
_SAFE_WAIT_S = 60.0                         # for the answer to an Emergency Abort
Ask = Callable[[str, bool], "bool | None"]
Event = Mapping[str, Any]


class _RealClock:
    def __call__(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class _Ends(Exception):
    """The run ends here. `safe`: a Safe State has been done, so the teardown of the plan is not."""

    def __init__(self, verdict: str, why: str, *, code: int | None = None, safe: bool = False) -> None:
        super().__init__(why)
        self.verdict, self.why, self.safe = verdict, why, safe
        self.code = EXIT_CODES[verdict] if code is None else code


class Runner:
    """One run. `run` does it all in the thread that calls it; `stop` and `emergency_abort` can be called from any."""

    def __init__(self, checked: CheckedPlan, *, uut: str = "", operator: str = "", runs_dir: Path | None = None,
                 ask: Ask | None = None, on_event: Callable[[Event], None] | None = None) -> None:
        """`ask(text, question)`: a person has done it, or says that it is good; None: they want to stop. Without it, a
        simulated run answers itself. `on_event`: the lines of the journal as they are written."""
        self.checked, self.uut, self.operator = checked, uut.strip(), operator.strip()
        self._config = DeskConfig.load()
        self._runs_dir = Path(runs_dir) if runs_dir is not None else self._config.runs_dir
        self._answer, self._on_event = ask, on_event
        self.record = RunRecord()
        self.results: dict[str, float | None] = {}
        self.generator: dict[str, dict[str, Any]] = {}
        self._clock: Any = VirtualClock() if checked.simulated else _RealClock()
        self._began = self._clock()
        self._stop, self._emergency = threading.Event(), threading.Event()
        self._safe: threading.Thread | None = None
        self._ending = False                                # the teardown: a stop does not cut it short
        self.asking = False                                 # a person is being asked
        self.bench: OpenBench

    # ---- from outside -----------------------------------------------------------------------------------------
    def stop(self) -> None:
        """The run ends after what it is doing just now, and switches everything off as at any other end."""
        self._stop.set()

    @property
    def stopping(self) -> bool:
        """It has been told to stop, or is at its end already."""
        return self._stop.is_set() or self._ending

    def emergency_abort(self) -> None:
        """The Safe State of the whole bench, now, whatever the run is doing."""
        if self._emergency.is_set():
            return
        self._emergency.set()
        self._safe = threading.Thread(target=self._make_safe, name="run-emergency-abort", daemon=True)
        self._safe.start()

    def _make_safe(self) -> None:
        if left := self.bench.safe_state():
            log.error("after the Emergency Abort: %s", left)

    # ---- the run ----------------------------------------------------------------------------------------------
    def run(self) -> RunRecord:
        """Raises `DsoError` or `OSError` if it cannot start: nothing has been switched then. From then on it does not
        raise: what went wrong is in the record."""
        self.bench = OpenBench(self.checked.roles, simulated=self.checked.simulated)
        try:
            self._begin_record()
        except BaseException:
            list(self.bench.close(clean=True))
            raise
        end = self._ends_with(self._steps)
        try:
            self._ending = True
            if not end.safe:
                self._shielded(self._teardown)
            self._shielded(self._switch_off)
            if not end.safe and (made_safe := self._made_safe()) is not None:       # (only now, while it switched off)
                before = f"{end.verdict}{f', {end.why}' if end.why else ''}"
                end = _Ends(made_safe.verdict, f"{made_safe.why}. Before that: {before}", code=made_safe.code, safe=True)
            if left := self.record.not_off:
                end = _Ends("ERROR", "may still be on: " + "; ".join(f"{o.name} ({o.detail})" for o in left)
                            + (f". Before that: {end.verdict}{f', {end.why}' if end.why else ''}"), safe=end.safe)
        finally:
            self._shielded(self._let_go)
        self._tell("run_ended", verdict=end.verdict, why=end.why, exit_code=end.code)
        self._journal.close()
        if self._journal.error:
            self.record.notes.append(self._journal.error)
        try:
            self.record.save()
        except OSError as exc:
            self.record.verdict, self.record.exit_code = "ERROR", EXIT_CODES["ERROR"]
            self.record.why = f"the record cannot be written: {exc}. Before that: {end.verdict}"
        return self.record

    def _begin_record(self) -> None:
        plan, started = self.checked.plan, datetime.now().astimezone()
        folder = new_run_folder(self._runs_dir, started, plan.name, self.uut)
        (folder / PLAN).write_text(plan.text, "utf-8", newline="\n")
        bindings = "".join(f"  {name}: {bound.instrument}\n" for name, bound in self.checked.roles.items())
        (folder / BENCH).write_text("metrideck_bench: 1\nbind:" + (f"\n{bindings}" if bindings else " {}\n"), "utf-8", newline="\n")
        self.record.folder = folder
        self._journal = Journal(folder / JOURNAL)
        from ..records.report import app_version

        self._tell("run_started", id=folder.name, plan=plan.name, source=plan.source, sha256=plan.sha256, uut=self.uut,
                   operator=self.operator, version=app_version(), simulated=self.checked.simulated,
                   roles=[asdict(role) for role in self.bench.records],
                   steps=[{"name": s.name, "action": s.action.name, "what": str(s.action), "line": s.planned.line,
                           "teardown": s.planned.teardown} for s in (*self.checked.steps, *self.checked.teardown)])
        if self.checked.guards:
            self._tell("note", text="the guards of the plan were not watched: this version of MetriDeck cannot do that yet")

    def _ends_with(self, what: Callable[[], None]) -> _Ends:
        try:
            what()
        except _Ends as end:
            return end
        except KeyboardInterrupt:
            self.stop()
            return self._stopped()
        except Exception as exc:  # noqa: BLE001 - whatever it is, the run ends with everything off
            log.exception("the run failed")
            return _Ends("ERROR", f"{type(exc).__name__}: {exc}")
        if failed := self.record.failed:
            more = f", and {len(failed) - 1} more" if len(failed) > 1 else ""
            return _Ends("FAIL", f"{failed[0].name}: {failed[0].why}{more}")
        if any(step.status == "passed" for step in self.record.steps):
            return _Ends("PASS", "")
        return _Ends("DONE", "nothing was checked: no step has a limit")

    def _steps(self) -> None:
        for step in self.checked.steps:
            self._look()
            outcome = self._carry_out(step)
            if outcome.failed and step.planned.on_fail == "stop":
                break
        self._look()                                        # (a run that somebody has made safe did not pass)

    def _teardown(self) -> None:
        for step in self.checked.teardown:
            if self._emergency.is_set():
                return
            try:
                self._carry_out(step)
            except _Ends as end:
                self._tell("note", text=f"{step.name} did not work: {end.why}")

    def _carry_out(self, step: CheckedStep) -> Outcome:
        """One step with its retries. Raises `_Ends` if the run ends with it."""
        def ended(status: str, why: str = "", values: list[Value] | None = None, files: list[str] | None = None) -> None:
            self._tell("step_ended", step=step.name, status=status, why=why, values=[asdict(v) for v in values or ()],
                       files=files or [])

        self._tell("step_started", step=step.name)
        outcome = Outcome()
        try:
            for attempt in range(1, step.planned.retries + 2):
                if attempt > 1:
                    self._tell("retry", step=step.name, attempt=attempt, why=outcome.failed)
                    self._look()
                outcome = carry_out(step.action, step.planned, self)
                if not outcome.failed:
                    break
            if outcome.failed:
                self._look()                                # (switched off by somebody: that is no fault of the board)
        except _Ends as end:
            ended("aborted", end.why)
            raise
        except KeyboardInterrupt:
            self.stop()
            ended("aborted", self._stopped().why)
            raise self._stopped() from None
        except Exception as exc:  # noqa: BLE001 - as above
            why = str(exc) or type(exc).__name__
            if (end := self._made_safe()) is not None:
                ended("aborted", end.why)
                raise end from exc
            if not isinstance(exc, (ValueError, OSError)) and type(exc).__module__.partition(".")[0] != "metrideck":
                log.exception("%s failed", step.name)
                why = f"{type(exc).__name__}: {why}"
            ended("error", why, exc.values if isinstance(exc, StepError) else None)
            raise _Ends("ERROR", f"{step.name}: {why}") from exc
        ended("failed" if outcome.failed else "passed" if step.action.can_fail else "done", outcome.failed, outcome.values,
              outcome.files)
        return outcome

    # ---- stopping ---------------------------------------------------------------------------------------------
    def _stopped(self) -> _Ends:
        return _Ends("ABORTED", "Emergency Abort", safe=True) if self._emergency.is_set() else _Ends("ABORTED", "stopped by a person")

    def _made_safe(self) -> _Ends | None:
        if self._emergency.is_set():
            return self._stopped()
        try:
            why = self.bench.locked()
        except Exception:  # noqa: BLE001 - it cannot be asked: what has happened to the step says more
            return None
        return _Ends("ABORTED", f"a Safe State that this run has not asked for: {why}", code=2, safe=True) if why else None

    def _look(self) -> None:
        """Raises `_Ends` if the run is to end now."""
        if self._emergency.is_set() or self._stop.is_set() and not self._ending:
            raise self._stopped()
        if not self._ending and self.bench.locked() and (end := self._made_safe()) is not None:
            raise end

    # ---- the end ----------------------------------------------------------------------------------------------
    def _shielded(self, what: Callable[[], None]) -> None:
        """Ctrl-C at the end of the run is an Emergency Abort, and what has to be done is done all the same."""
        for _again in range(3):
            try:
                return what()
            except KeyboardInterrupt:
                self.emergency_abort()
            except Exception as exc:  # noqa: BLE001 - it is said, and the end goes on
                log.exception("at the end of the run")
                self._tell("note", text=f"at the end of the run: {type(exc).__name__}: {exc}")
                return None
        return None

    def _switch_off(self) -> None:
        if self._safe is not None:
            self._safe.join(_SAFE_WAIT_S)
        results = {out.name: out for out in self.bench.switch_off()}
        for name, out in self.record.outputs.items():
            if out.state == "may_be_on" and name not in results:
                results[name] = OutputRecord(name, "off", "it was refused before anything was sent")
        for out in results.values():
            self._tell("output", name=out.name, state=out.state, detail=out.detail)

    def _let_go(self) -> None:
        for note in (*self.bench.restore(), *self.bench.close(clean=not self.record.not_off)):
            self._tell("note", text=note)

    # ---- what the steps use -----------------------------------------------------------------------------------
    def elapsed(self) -> float:
        return self._clock() - self._began

    def pause(self, seconds: float) -> None:
        until = self.elapsed() + seconds
        while True:
            self._look()
            if (left := until - self.elapsed()) <= 1e-9:
                return
            self._clock.sleep(min(left, _LOOK_EVERY_S))

    def ask(self, text: str, question: bool) -> bool:
        if self._answer is None:
            return True                                     # (the check has seen to it that this is a simulated run)
        self.asking = True
        try:
            answer = self._answer(text, question)
        finally:
            self.asking = False
        if answer is None:
            self.stop()
        self._look()
        return bool(answer)

    def may_be_on(self, name: str) -> None:
        self._tell("output", name=name, state="may_be_on", detail="")

    def _library(self) -> tuple[Library, dict[str, Any]]:
        """Real captures go into the Library, as a group. Made-up ones do not belong there: they stay in the run's folder."""
        folder = self.record.folder
        assert folder is not None
        group = {"id": self.record.id, "started": self.record.started, "run": str(folder),
                 "instruments": list(dict.fromkeys(role.instrument for role in self.record.roles.values()))}
        return Library(folder / "captures" if self.record.simulated else self._config.captures_dir), group

    def save_capture(self, capture: Capture, settings: dict[str, str], step: str) -> str:
        library, group = self._library()
        saved = library.save_capture(capture, name=self._title(step), settings=settings, client=NAME, group=group)
        if saved.warning:
            self._tell("note", text=f"{step}: {saved.warning}")
        return self._path(saved.npz)

    def save_sweep(self, sweep: Any, step: str, instrument: str) -> str:
        library, group = self._library()
        return self._path(library.save_lcr_sweep(sweep, name=self._title(step), instrument=instrument, group=group).path)

    def _title(self, step: str) -> str:
        return " ".join(word for word in (self.uut or self.record.plan, step) if word)

    def _path(self, file: Path) -> str:
        """Within the run's folder: from there on, so that the folder can be moved."""
        folder = self.record.folder
        return file.relative_to(folder).as_posix() if folder is not None and file.is_relative_to(folder) else str(file)

    def _tell(self, kind: str, **more: Any) -> None:
        event = {"event": kind, "t": round(self.elapsed(), 6), "at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                 **more}
        self.record.take(event)
        self._journal.add(event)
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:  # noqa: BLE001 - a fault of who looks on is none of the run
                log.exception("showing the progress of the run failed")


__all__ = ["Runner"]
