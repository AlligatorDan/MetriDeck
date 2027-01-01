"""What a run of a test plan leaves behind. One folder for each run, without Qt:

- `journal.jsonl`: a line for each event, written through at once. If the PC dies, this is what there is.
- `run.json`: the whole record, written when the run has ended. Without it the run did not end properly.

The record is made from the same events that go into the journal (`RunRecord.take`), so both always say the same."""
from __future__ import annotations

import json
import math
import os
import queue
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import MISSING, asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from ..config import atomic_write_text
from ..errors import PlanFailed
from .library import safe_name

FORMAT = 1
JOURNAL, RECORD, PLAN, BENCH, SIM = "journal.jsonl", "run.json", "plan.yaml", "bench.yaml", "sim.yaml"
UNFINISHED = "UNFINISHED"
EXIT_CODES = {"PASS": 0, "DONE": 0, "FAIL": 1, "ERROR": 2, "TRIPPED": 2, "ABORTED": 130, UNFINISHED: 2}
_SHOWN = 20                                 # steps in a message
_WRITE_WAIT_S = 90.0                        # a disk can stall for longer than a minute
T = TypeVar("T")


@dataclass
class Value:
    """One reading, and what it had to be. `ok`: None if it had no limits. Never True without a value."""

    name: str
    value: float | str | None
    unit: str | None = None
    min: float | None = None
    max: float | None = None
    must_be: str | None = None
    ok: bool | None = None
    why: str = ""                           # there is no value, or the limits are not met

    def __str__(self) -> str:
        shown = "no value" if self.value is None else f"{self.value:.6g}" if isinstance(self.value, float) else self.value
        unit = f" {self.unit}" if self.unit and self.value is not None else ""
        return f"{self.name} {shown}{unit}" + (f" ({self.why})" if self.why else "")


@dataclass
class StepRecord:
    """`status`: `not_run`, `running` (then the run did not end properly), `done` (nothing was checked), `passed`,
    `failed`, `error` or `aborted`."""

    name: str
    action: str
    what: str = ""
    line: int | None = None
    teardown: bool = False
    status: str = "not_run"
    why: str = ""
    attempts: int = 0
    started: float | None = None            # s after the start of the run
    seconds: float | None = None
    values: list[Value] = field(default_factory=list)       # of the last attempt
    files: list[str] = field(default_factory=list)

    @property
    def passed_on_retry(self) -> bool:
        return self.status == "passed" and self.attempts > 1


@dataclass
class RoleRecord:
    name: str
    kind: str
    instrument: str
    model: str
    channel: str | None = None
    identity: str = ""
    serial: str = ""
    firmware: str = ""
    tested: bool | None = None              # has this model been tried with MetriDeck? None: a board of somebody's own, or simulated


@dataclass
class OutputRecord:
    """What became of an output that the run has switched on or set. `state`: `off` or `safe` (it says so itself),
    `unconfirmed` (it was told, and cannot report itself: look at it), or `may_be_on`."""

    name: str
    state: str
    detail: str = ""


@dataclass
class GuardRecord:
    """A guard, and what it has read. `readings`: so many in a row that are not good count as one. `lowest` and `highest` only
    of numbers; `shown_in`: their unit."""

    read: str
    trip: str
    min: float | None = None
    max: float | None = None
    must_be: str | None = None
    unit: str | None = None                 # of the limits
    every_s: float = 0.5
    readings: int = 2
    count: int = 0
    first: float | str | None = None
    last: float | str | None = None
    lowest: float | None = None
    highest: float | None = None
    shown_in: str | None = None
    longest_gap_s: float = 0.0              # between two readings

    def __str__(self) -> str:
        unit = f" {self.shown_in}" if self.shown_in else ""
        if self.lowest is not None:
            return f"{self.read} {self.lowest:.6g} to {self.highest:.6g}{unit}"
        return f"{self.read} {'no value' if self.last is None else self.last}"


@dataclass
class TripRecord:
    """Why a guard has made the bench safe. `reason`: the plan's own word for it, or `SENSOR_FAULT` if there was no value."""

    reason: str
    read: str
    why: str
    value: float | str | None = None
    unit: str | None = None
    t: float | None = None                  # s after the start of the run


@dataclass
class RunRecord:
    id: str = ""
    plan: str = ""
    source: str = ""
    sha256: str = ""
    uut: str = ""
    operator: str = ""
    started: str = ""                       # ISO, with the UTC offset
    ended: str = ""
    seconds: float | None = None
    version: str = ""
    simulated: bool = False
    sim: str = ""                           # the simulation file. Without one, simulated instruments know nothing of a board
    verdict: str = UNFINISHED
    why: str = ""
    exit_code: int = EXIT_CODES[UNFINISHED]
    roles: dict[str, RoleRecord] = field(default_factory=dict)
    steps: list[StepRecord] = field(default_factory=list)       # all of the plan, its teardown last
    outputs: dict[str, OutputRecord] = field(default_factory=dict)
    guards: list[GuardRecord] = field(default_factory=list)
    trip: TripRecord | None = None
    notes: list[str] = field(default_factory=list)
    not_safe: str = ""                      # a Safe State of the run that was not confirmed: for what
    folder: Path | None = field(default=None, compare=False)

    # ---- from events ------------------------------------------------------------------------------------------
    def take(self, event: Mapping[str, Any]) -> None:
        """One event of the journal. One that is not known (of a later version) changes nothing."""
        kind = event.get("event")
        if kind == "run_started":
            for key in ("id", "plan", "source", "sha256", "uut", "operator", "version", "simulated"):
                setattr(self, key, event[key])
            self.sim = event.get("sim", "")
            self.started = event["at"]
            self.roles = {r["name"]: _made(RoleRecord, r) for r in event["roles"]}
            self.steps = [_made(StepRecord, s) for s in event["steps"]]
        elif kind == "step_started":
            step = self.step(event["step"])
            step.status, step.started, step.attempts = "running", event["t"], 1
        elif kind == "retry":
            self.step(event["step"]).attempts = event["attempt"]
        elif kind == "step_ended":
            step = self.step(event["step"])
            step.status, step.why, step.files = event["status"], event["why"], list(event["files"])
            step.values = [_made(Value, v) for v in event["values"]]
            step.seconds = round(event["t"] - (step.started or 0.0), 6)
        elif kind == "output":
            self.outputs[event["name"]] = OutputRecord(event["name"], event["state"], event["detail"])
        elif kind == "guards":
            self.guards = [_made(GuardRecord, g) for g in event["guards"]]
        elif kind == "trip":
            self.trip = _made(TripRecord, event)
        elif kind == "not_safe":
            self.not_safe = "; ".join(filter(None, (self.not_safe, event["text"])))
            self.notes.append(f"the Safe State was not confirmed: {event['text']}")
        elif kind == "note":
            self.notes.append(event["text"])
        elif kind == "run_ended":
            self.verdict, self.why, self.exit_code = event["verdict"], event["why"], event["exit_code"]
            self.ended, self.seconds = event["at"], event["t"]

    def step(self, name: str) -> StepRecord:
        by_name = self.__dict__.get("_by_name", {})
        if len(by_name) != len(self.steps):                 # (a plan can have thousands)
            by_name = self.__dict__["_by_name"] = {step.name: step for step in self.steps}
        return by_name[name]

    # ---- what it says -----------------------------------------------------------------------------------------
    @property
    def failed(self) -> list[StepRecord]:
        return [s for s in self.steps if s.status == "failed"]

    @property
    def not_off(self) -> list[OutputRecord]:
        return [o for o in self.outputs.values() if o.state == "may_be_on"]

    def assert_passed(self) -> RunRecord:
        """Raises `PlanFailed`, a `CheckFailed`, with what went wrong, unless the verdict is `PASS`. A run in which nothing was
        checked has not passed."""
        if self.verdict == "PASS":
            return self
        bad = [f"  {s.name}: {s.why or s.status}" for s in self.steps if s.status in ("failed", "error", "aborted", "running")]
        if len(bad) > _SHOWN:
            bad[_SHOWN:] = [f"  ... and {len(bad) - _SHOWN} more"]
        raise PlanFailed("\n".join([f"{self.verdict or UNFINISHED}: {self.plan}{f'. {self.why}' if self.why else ''}", *bad,
                                    f"Record: {self.folder}"]), self)

    def to_json(self) -> dict[str, Any]:
        out = {"format": FORMAT, **asdict(self)}
        out["folder"] = None if self.folder is None else str(self.folder)
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> RunRecord:
        if data.get("format") != FORMAT:
            raise ValueError(f"this MetriDeck reads run records of format {FORMAT}, not {data.get('format')!r}")
        record = _made(cls, {k: v for k, v in data.items() if k not in ("folder", "roles", "steps", "outputs", "guards", "trip")})
        record.roles = {name: _made(RoleRecord, r) for name, r in data["roles"].items()}
        record.outputs = {name: _made(OutputRecord, o) for name, o in data["outputs"].items()}
        record.steps = [_made(StepRecord, {**s, "values": [_made(Value, v) for v in s["values"]]}) for s in data["steps"]]
        record.guards = [_made(GuardRecord, g) for g in data.get("guards", ())]         # (v0.6.0 had none)
        record.trip = _made(TripRecord, data["trip"]) if data.get("trip") else None
        return record

    @classmethod
    def load(cls, folder: str | Path) -> RunRecord:
        """The record in a run's folder. A run without `run.json` did not end properly: what its journal says, with the
        verdict `UNFINISHED`. Raises `OSError`, or `ValueError` if it is not one."""
        folder = Path(folder)
        try:
            text = (folder / RECORD).read_text("utf-8")
        except FileNotFoundError:
            record = cls()
            for event in read_journal(folder / JOURNAL):
                record.take(event)
            if not record.id:
                raise ValueError(f"{folder} is not the folder of a test run") from None
            record.verdict, record.why, record.exit_code = UNFINISHED, "the run did not end properly", EXIT_CODES[UNFINISHED]
        else:
            try:
                record = cls.from_json(json.loads(text))
            except (KeyError, TypeError, AttributeError) as exc:
                raise ValueError(f"{folder / RECORD} is damaged: {exc!r}") from None
        record.folder = folder
        return record

    def save(self) -> None:
        assert self.folder is not None
        atomic_write_text(self.folder / RECORD, json.dumps(self.to_json(), indent=1, ensure_ascii=False, allow_nan=False))


def _made(kind: type[T], data: Mapping[str, Any]) -> T:
    """Without the entries that this version does not know."""
    known = {f.name for f in fields(kind)}                      # type: ignore[arg-type]
    missing = [f.name for f in fields(kind) if f.default is MISSING and f.default_factory is MISSING    # type: ignore[arg-type]
               and f.name not in data]
    if missing:
        raise KeyError(missing[0])
    return kind(**{k: v for k, v in data.items() if k in known})


def finite(number: Any) -> float | None:
    """A number that JSON has, or None."""
    number = float(number)
    return number if math.isfinite(number) else None


# ---- the folder and the journal ------------------------------------------------------------------------------
def new_run_folder(runs_dir: Path, started: datetime, plan: str, uut: str) -> Path:
    """A folder of its own for each run: `2026-12-31_143000_5 V buck board_SN-001`."""
    parts = [f"{started:%Y-%m-%d_%H%M%S}", *(re.sub(r"\s+", " ", safe_name(x))[:60].rstrip(". ") for x in (plan, uut) if x)]
    runs_dir.mkdir(parents=True, exist_ok=True)
    for number in range(1, 1000):
        folder = runs_dir / ("_".join(parts) + (f"_{number}" if number > 1 else ""))
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise OSError(f"no free name for a folder in {runs_dir}")


def read_journal(path: Path) -> Iterable[dict[str, Any]]:
    """Its events. A last line that was cut short is left out."""
    for line in path.read_text("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


class Journal:
    """Writes each event through to the disk, in a thread of its own: a disk that stalls must not hold up a run that has
    something switched on. `error`: why something could not be written."""

    def __init__(self, path: Path) -> None:
        self.error = ""
        self._file = open(path, "x", encoding="utf-8", newline="\n")
        self._lines: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._write, name="run-journal", daemon=True)
        self._thread.start()

    def add(self, event: Mapping[str, Any]) -> None:
        self._lines.put(json.dumps(event, ensure_ascii=False, allow_nan=False))

    def _write(self) -> None:
        with self._file as file:
            more = True
            while more:
                lines = [self._lines.get()]
                while not self._lines.empty():
                    lines.append(self._lines.get())
                more = None not in lines
                try:
                    file.write("".join(f"{line}\n" for line in lines if line is not None))
                    file.flush()
                    os.fsync(file.fileno())
                except OSError as exc:
                    self.error = self.error or f"the journal cannot be written: {exc}"

    def close(self) -> None:
        self._lines.put(None)
        self._thread.join(_WRITE_WAIT_S)
        if self._thread.is_alive():
            self.error = self.error or f"the disk did not take the journal within {_WRITE_WAIT_S:g} s"
