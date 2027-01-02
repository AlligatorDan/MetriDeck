"""Carrying out a plan that has been checked: the steps in order, the end with everything off, the verdict, the record."""
from __future__ import annotations

import contextlib
import logging
import socket
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from ..auxio.sim import VirtualClock
from ..config import DeskConfig
from ..errors import DsoError
from ..records.library import Library
from ..records.run_record import (BENCH, EXIT_CODES, JOURNAL, PLAN, SIM, Journal, OutputRecord, RunRecord, TripRecord, Value,
                                  new_run_folder)
from ..waveform import Capture
from .actions import WaitUntil
from .awake import awake
from .check import CheckedPlan, CheckedStep
from .faults import Scene, Simulation
from .guards import Guards
from .opened import NAME, Board, OpenBench, Opening, SupplyOrLoad
from .steps import Outcome, StepError, carry_out

log = logging.getLogger(__name__)

_LOOK_EVERY_S = 0.5                         # while it waits: has somebody stopped it, or used Safe State?
_STILL_ON_EVERY_S = 1.0                     # so often: is what the run has switched on still on?
_LEAST_S = 1e-6
_SAFE_WAIT_S = 60.0                         # for the answer to a Safe State
Ask = Callable[[str, bool], "bool | None"]
Confirm = Callable[[list[str]], bool]
Event = Mapping[str, Any]


class _RealClock:
    """It goes on while the PC sleeps, so that a guard that was not read meanwhile is noticed."""

    def __call__(self) -> float:
        if sys.platform == "linux":                         # (there `monotonic` stands still)
            return time.clock_gettime(time.CLOCK_BOOTTIME)
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class _Ends(Exception):
    """The run ends here. `safe`: a Safe State has been done, so the teardown of the plan is not."""

    def __init__(self, verdict: str, why: str, *, code: int | None = None, safe: bool = False) -> None:
        super().__init__(why)
        self.verdict, self.why, self.safe = verdict, why, safe
        self.code = EXIT_CODES[verdict] if code is None else code


class NotStarted(DsoError):
    """A person has stopped the run before it began: nothing was switched, and there is no record."""

    def __init__(self) -> None:
        super().__init__("the run was not started: nothing was switched")


class Runner:
    """One run. `run` does it all in the thread that calls it; `stop` and `emergency_abort` can be called from any."""

    def __init__(self, checked: CheckedPlan, *, uut: str = "", operator: str = "", runs_dir: Path | None = None,
                 ask: Ask | None = None, on_event: Callable[[Event], None] | None = None, simulation: Simulation | None = None,
                 clock: Any = None, confirm: Confirm | None = None) -> None:
        """`ask(text, question)`: a person has done it, or says that it is good; None: they want to stop. Without it, a
        simulated run answers itself. `confirm(what)`: may a run on real instruments switch this, a line for each? It is
        asked last, and not if the plan only measures. `on_event`: the lines of the journal as they are written, one at a
        time, but not all in the same thread. `simulation`: what simulated instruments read, and what goes wrong. `clock`: to
        carry out a simulated run in real time."""
        if simulation is not None and not checked.simulated:
            raise ValueError("a simulation file is for simulated instruments")
        self._confirm = None if checked.simulated else confirm
        self.checked, self.uut, self.operator = checked, uut.strip(), operator.strip()
        self._config = DeskConfig.load()
        self._runs_dir = Path(runs_dir) if runs_dir is not None else self._config.runs_dir
        self._answer, self._on_event = ask, on_event
        self.record = RunRecord()
        self.results: dict[str, float | None] = {}
        self.generator: dict[str, dict[str, Any]] = {}
        self._clock: Any = clock or (VirtualClock() if checked.simulated else _RealClock())
        self._began = self._clock()
        self._stop, self._emergency = threading.Event(), threading.Event()
        self._opening = threading.RLock()                   # (again in its own thread: a signal handler)
        self._give_up = threading.Event()                   # opening the instruments
        self._sockets: list[socket.socket] | None = None    # those of the connections that are being made
        self._begun = False                                 # from here on there is a record
        self._looked_at = float("-inf")                     # when what is on was last asked whether it is
        self._simulation, self._scene = simulation, None
        self._tripped: TripRecord | None = None
        self._safe: list[threading.Thread] = []             # those that ask for the Safe State
        self._waited_for: list[threading.Thread] = []       # of those
        self._deciding, self._telling = threading.Lock(), threading.RLock()
        self._ending = False                                # the teardown: a stop does not cut it short
        self.asking = False                                 # a person is being asked
        self._not_met: list[_Ends] = []                     # `wait_until` of the teardown
        self.bench: OpenBench
        self.guards: Guards

    # ---- from outside -----------------------------------------------------------------------------------------
    def stop(self) -> None:
        """The run ends after what it is doing just now, and switches everything off as at any other end. A wait for a trigger,
        or for another program to finish with an instrument, ends at once."""
        self._stop.set()
        with self._opening:
            if self._sockets is not None:
                self._give_up.set()                         # (before they are closed, see `RemoteTransport.connect`)
                for sock in self._sockets:
                    with contextlib.suppress(OSError):
                        sock.shutdown(socket.SHUT_RDWR)
                    sock.close()

    @property
    def stopping(self) -> bool:
        """It has been told to stop, or is at its end already."""
        return self._stop.is_set() or self._ending

    def emergency_abort(self) -> None:
        """The Safe State of the whole bench, now, whatever the run is doing. Before it has begun, it is only stopped."""
        if not self._begun:
            return self.stop()
        with self._deciding:
            if self._emergency.is_set():
                return
            self._emergency.set()
        self._ask_for_safe_state()

    def _trip(self, trip: TripRecord) -> None:
        """A guard has seen something, in whatever thread that was. The Safe State waits for no step."""
        with self._deciding:
            if self._tripped is not None or self._emergency.is_set():
                return
            trip.t = round(self.elapsed(), 6)
            self._tripped = trip                            # (before the Safe State: from now on it is known who asked for it)
        self._ask_for_safe_state()
        self._tell("trip", **{key: value for key, value in asdict(trip).items() if key != "t"})

    def _ask_for_safe_state(self) -> None:
        thread = threading.Thread(target=self._make_safe, name="run-safe-state", daemon=True)
        self._safe.append(thread)
        thread.start()

    def _make_safe(self) -> None:
        try:
            left = self.bench.safe_state()
        except Exception as exc:  # noqa: BLE001 - this thread must not end without a word
            log.exception("the Safe State")
            left = f"{type(exc).__name__}: {exc}"
        if left:
            log.error("after the Safe State: %s", left)
            self._tell("not_safe", text=left)

    # ---- the run ----------------------------------------------------------------------------------------------
    def run(self) -> RunRecord:
        """Raises `DsoError` or `OSError` if it cannot start, `NotStarted` if a person does not want it to: nothing has been
        switched then. From then on it does not raise: what went wrong is in the record."""
        with contextlib.nullcontext() if self.checked.simulated else awake():
            return self._run()

    def _run(self) -> RunRecord:
        self.bench = self._open()
        try:
            self._get_ready()
            self._begin_record()
            self._begun = True
        except BaseException:
            list(self.bench.close(clean=True))
            raise
        end = self._ends_with(self._steps)
        made_safe: _Ends | None = None                      # only after the steps
        try:
            self._ending = True
            if not end.safe:
                self._shielded(self._teardown)
                end = self._with_the_teardown(end)
            if self._safe:
                self._shielded(self.bench.generators_off)
            self._shielded(self._end_guards)
            self._shielded(self._switch_off)
            made_safe = None if end.safe else self._made_safe()
        finally:
            self._shielded(self._let_go)
        self._shielded(self._wait_for_safe_state)           # (one that came while the instruments were closed)
        so_far, waited_for = end, len(self._safe)
        end = self._judge(so_far, made_safe)
        self._tell("run_ended", verdict=end.verdict, why=end.why, exit_code=end.code)
        self._journal.close()
        if self._journal.error:
            self.record.notes.append(self._journal.error)
        if len(self._safe) > waited_for:                    # while the disk took the journal: too late for that, not for the record
            self._shielded(self._wait_for_safe_state)
            end = self._judge(so_far, made_safe)
            self.record.verdict, self.record.why, self.record.exit_code = end.verdict, end.why, end.code
        try:
            self.record.save()
        except OSError as exc:
            self.record.verdict, self.record.exit_code = "ERROR", EXIT_CODES["ERROR"]
            self.record.why = f"the record cannot be written: {exc}. Before that: {end.verdict}"
        return self.record

    def _judge(self, end: _Ends, made_safe: _Ends | None) -> _Ends:
        """What the end of the run adds to what its steps came to. It never makes a verdict better."""
        if self._safe:
            made_safe = self._stopped()
        if not end.safe and made_safe is not None:
            before = f"{end.verdict}{f', {end.why}' if end.why else ''}"
            end = _Ends(made_safe.verdict, f"{made_safe.why}. Before that: {before}", code=made_safe.code, safe=True)
        if self.record.not_safe:
            why = f"{end.why}. " if end.why else ""
            end = _Ends(end.verdict, f"{why}The Safe State was not confirmed: {self.record.not_safe}", code=end.code, safe=end.safe)
        if left := self.record.not_off:
            end = _Ends("ERROR", "may still be on: " + "; ".join(f"{o.name} ({o.detail})" for o in left)
                        + (f". Before that: {end.verdict}{f', {end.why}' if end.why else ''}"), safe=end.safe)
        return end

    def _open(self) -> OpenBench:
        if self.checked.simulated:
            return OpenBench(self.checked.roles, simulated=True, clock=self._clock)
        with self._opening:
            self._sockets = []
        try:
            return OpenBench(self.checked.roles, simulated=False,
                             way=Opening(self._give_up, self._sockets.append, lambda text: self._say("waiting", text)))
        except Exception as exc:
            if self._stop.is_set():
                raise NotStarted from exc
            raise
        finally:
            with self._opening:
                self._sockets = None                        # from here on they are the run's, which ends them properly

    def _before_it_begins(self, seconds: float) -> None:
        """Waits, and raises if a person has stopped it."""
        if not self.checked.simulated and self._stop.is_set():
            raise NotStarted
        self._clock.sleep(seconds)

    def _get_ready(self) -> None:
        """Raises `DsoError` if a guard would end the run at once, or if a person does not want it to start."""
        if self._simulation is not None:
            self.bench.scene = self._scene = Scene(
                self._simulation, self.checked, self.bench, elapsed=self.elapsed,
                tell=lambda text: self._tell("note", text=f"simulated: {text}"),
                to_the_run={"abort": self.stop, "emergency_abort": self.emergency_abort, "safe_state": self._foreign_safe_state})
        self.guards = Guards(self.checked.guards, self.bench, self._clock, self._trip,
                             threads=not isinstance(self._clock, VirtualClock))
        self.guards.first_look(self._before_it_begins)
        if self._confirm is not None and (what := self._would_switch()):
            self.asking = True
            try:
                good = self._confirm(what)
            finally:
                self.asking = False
            if not good:
                raise NotStarted
            self.guards.first_look(self._before_it_begins)  # (the answer may have taken its time)
        self._before_it_begins(0.0)
        self._began = self._clock()

    def _would_switch(self) -> list[str]:
        """A line for each role: what, on which instrument, and the highest values."""
        records = {record.name: record for record in self.bench.records}
        rows = []
        for role, what in self.checked.switches().items():
            bound = self.checked.roles[role]
            rows.append((role, f"{bound.instrument}, {bound.model.display_name}"
                               f"{f' {records[role].serial}' if records[role].serial else ''}",
                         what + (" (untested model)" if bound.tested is False else "")))
        wide = [max((len(row[n]) for row in rows), default=0) for n in (0, 1)]
        return [f"{role:<{wide[0]}}  {instrument:<{wide[1]}}  {what}" for role, instrument, what in rows]

    def _foreign_safe_state(self) -> None:
        """Simulated: somebody else makes the bench safe."""
        for each in self.bench.units:
            if isinstance(each, (SupplyOrLoad, Board)):
                each.safe_state()

    def _end_guards(self) -> None:
        if late := self.guards.stop():
            self._tell("note", text=late)
        if self.checked.guards:
            self._tell("guards", guards=self.guards.to_json())

    def _begin_record(self) -> None:
        plan, started = self.checked.plan, datetime.now().astimezone()
        folder = new_run_folder(self._runs_dir, started, plan.name, self.uut)
        (folder / PLAN).write_text(plan.text, "utf-8", newline="\n")
        bindings = "".join(f"  {name}: {bound.instrument}\n" for name, bound in self.checked.roles.items())
        (folder / BENCH).write_text("metrideck_bench: 1\nbind:" + (f"\n{bindings}" if bindings else " {}\n"), "utf-8", newline="\n")
        if self._simulation is not None:
            (folder / SIM).write_text(self._simulation.text, "utf-8", newline="\n")
        self.record.folder = folder
        self._journal = Journal(folder / JOURNAL)
        from ..records.report import app_version

        self._tell("run_started", id=folder.name, plan=plan.name, source=plan.source, sha256=plan.sha256, uut=self.uut,
                   operator=self.operator, version=app_version(), simulated=self.checked.simulated,
                   sim="" if self._simulation is None else Path(self._simulation.source).name,
                   roles=[asdict(role) for role in self.bench.records],
                   steps=[{"name": s.name, "action": s.action.name, "what": str(s.action), "line": s.planned.line,
                           "teardown": s.planned.teardown} for s in (*self.checked.steps, *self.checked.teardown)])
        if self.checked.guards:                             # (if the PC dies, the journal shows what was watched)
            self._tell("guards", guards=self.guards.to_json())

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
        self.guards.start()
        for step in self.checked.steps:
            self._look()
            outcome = self._carry_out(step)
            self._look(ask=True)                            # (without its supply, what a step has read means nothing)
            if outcome.failed and step.planned.on_fail == "stop":
                break
        self._look()                                        # (a run that somebody has made safe did not pass)

    def _teardown(self) -> None:
        for step in self.checked.teardown:
            if self._safe:
                return
            check = isinstance(step.action, WaitUntil)
            try:
                if (failed := self._carry_out(step).failed) and check:
                    self._not_met.append(_Ends("FAIL", f"{step.name}: {failed}"))
                    self._tell("note", text=f"{step.name} failed: {failed}")
            except _Ends as end:
                self._tell("note", text=f"{step.name} did not work: {end.why}")
                if check and end.verdict == "ERROR":
                    self._not_met.append(end)

    def _with_the_teardown(self, end: _Ends) -> _Ends:
        """A switch-off of the teardown that does not work is made up for afterwards, but a `wait_until` that is not met
        there counts as one in the steps. It never makes a verdict better."""
        rank = {"DONE": 0, "PASS": 0, "FAIL": 1, "ERROR": 2}
        worst = max(self._not_met, key=lambda each: rank[each.verdict], default=None)
        if worst is None or end.verdict not in rank or rank[worst.verdict] <= rank[end.verdict]:
            return end
        before = f"{end.verdict}{f', {end.why}' if end.why else ''}"
        return _Ends(worst.verdict, f"{worst.why}. Before that: {before}")

    def _carry_out(self, step: CheckedStep) -> Outcome:
        """One step with its retries. Raises `_Ends` if the run ends with it."""
        def ended(status: str, why: str = "", values: list[Value] | None = None, files: list[str] | None = None) -> None:
            self._tell("step_ended", step=step.name, status=status, why=why, values=[asdict(v) for v in values or ()],
                       files=files or [])

        self._tell("step_started", step=step.name)
        outcome = Outcome()
        try:
            if self._scene is not None:
                self._scene.at_step(step.name, step.planned.within)
            self._look()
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
            end = self._made_safe() or (self._stopped() if self._stop.is_set() and not self._ending else None)
            if end is not None:                             # (whatever a step says that was broken off)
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
        if self._tripped is not None:                       # (an Emergency Abort after that changes nothing about it)
            return _Ends("TRIPPED", f"{self._tripped.reason}: {self._tripped.why}", safe=True)
        return _Ends("ABORTED", "Emergency Abort", safe=True) if self._emergency.is_set() else _Ends("ABORTED", "stopped by a person")

    def _made_safe(self) -> _Ends | None:
        if self._safe:
            return self._stopped()
        try:
            why = self.bench.locked()
        except Exception:  # noqa: BLE001 - it cannot be asked: what has happened to the step says more
            return None
        return _Ends("ABORTED", f"a Safe State that this run has not asked for: {why}", code=2, safe=True) if why else None

    def _look(self, *, ask: bool = False) -> None:
        """Raises `_Ends` if the run is to end now. `ask`: whether what is on is still on, even if that was asked just now."""
        if self._scene is not None:
            self._scene.run_due()
        self.guards.look_if_due()
        if self._safe or self._stop.is_set() and not self._ending:
            raise self._stopped()
        if self._ending:
            return
        if self.bench.locked() and (end := self._made_safe()) is not None:
            raise end
        if (lost := self.bench.lost()) is not None:
            self.guards.look_at(lost[0])                    # (if that is what they are for, it is a trip)
            raise self._made_safe() or _Ends("ERROR", lost[1])      # (a Safe State from elsewhere may have come just now)
        if ask or self._clock() - self._looked_at >= _STILL_ON_EVERY_S:
            gone = self.bench.gone_off()
            self._looked_at = self._clock()
            if gone is not None:
                self.guards.look_at(gone[0])
                raise self._made_safe() or _Ends("ERROR", gone[1])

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

    def _wait_for_safe_state(self) -> None:
        while late := [thread for thread in self._safe if thread not in self._waited_for]:
            for thread in late:
                thread.join(_SAFE_WAIT_S)
                self._waited_for.append(thread)
                if thread.is_alive():
                    self._tell("not_safe", text=f"it did not answer within {_SAFE_WAIT_S:g} s")

    def _switch_off(self) -> None:
        self._wait_for_safe_state()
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
            next_at = min(self.guards.next_at() - self._clock(),
                          float("inf") if self._scene is None else self._scene.next_at() - self.elapsed())
            self._clock.sleep(min(left, _LOOK_EVERY_S, max(next_at, _LEAST_S)))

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
        with self._telling:                                 # (a guard can have something to say while a step has)
            event = {"event": kind, "t": round(self.elapsed(), 6),
                     "at": datetime.now().astimezone().isoformat(timespec="milliseconds"), **more}
            self.record.take(event)
            self._journal.add(event)
            self._show(event)

    def _say(self, kind: str, text: str) -> None:
        """Before there is a record."""
        self._show({"event": kind, "text": text})

    def _show(self, event: Event) -> None:
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:  # noqa: BLE001 - a fault of who looks on is none of the run
                log.exception("showing the progress of the run failed")


__all__ = ["NotStarted", "Runner"]
