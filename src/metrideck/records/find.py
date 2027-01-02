"""Find saved records by name or file, and gather what belongs in a report with them. No Qt."""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Union

from ..storage import CAPTURE_SUFFIXES
from .library import (BATCH_SUFFIX, READ_TRIES, SWEEP_SUFFIX, CaptureRecord, LcrBatchRecord, LcrSweepRecord, Library,
                      batch_record, capture_record, sweep_record)
from .run_record import JOURNAL, RECORD, RunRecord


class RecordNotFound(ValueError):
    """What was asked for is not one saved record that can be read, or cannot be put in a report."""


@dataclass
class LogRecord:
    """A log: its CSV, with the settings (.json) and events (.events.jsonl) beside it."""

    path: Path
    name: str
    created: datetime
    error: str = ""

    @property
    def created_label(self) -> str:
        return self.created.isoformat(sep=" ", timespec="seconds")

    @property
    def created_epoch_seconds(self) -> float:
        return self.created.timestamp()


Record = Union[CaptureRecord, LcrSweepRecord, LcrBatchRecord, LogRecord]
_KINDS = {CaptureRecord: "capture", LcrSweepRecord: "sweep", LcrBatchRecord: "batch", LogRecord: "log"}


def kind_of(record: Record) -> str:
    """"capture", "sweep", "batch" or "log"."""
    return _KINDS[type(record)]


def file_of(record: Record) -> Path:
    """The one file that names the record."""
    return record.npz if isinstance(record, CaptureRecord) else record.path


@dataclass
class ReportContents:
    """What goes into one report, in the order it is printed: logs, captures, sweeps, batches."""

    captures: list[CaptureRecord] = field(default_factory=list)
    sweeps: list[LcrSweepRecord] = field(default_factory=list)
    batches: list[LcrBatchRecord] = field(default_factory=list)
    logs: list[Path] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)    # members of a group that cannot be read, and why

    def add(self, record: Record) -> None:
        """Once each, however often it is named."""
        if isinstance(record, LogRecord):
            add_path(self.logs, record.path)
            return
        into: list = {CaptureRecord: self.captures, LcrSweepRecord: self.sweeps,
                      LcrBatchRecord: self.batches}[type(record)]
        if not any(_same(file_of(record), file_of(there)) for there in into):
            into.append(record)


def _same(a: Path, b: Path) -> bool:
    return a.resolve() == b.resolve()


def add_path(paths: list[Path], path: Path) -> None:
    if not any(_same(path, there) for there in paths):
        paths.append(path)


def _is_log(path: Path) -> bool:
    """A log's CSV starts with the columns `time` and `elapsed_s`; a CSV of anything else is not taken for one."""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return next(csv.reader(fh), [])[:2] == ["time", "elapsed_s"]


def log_record(path: Path) -> LogRecord:
    """The log in this CSV. ValueError: it is not a log's CSV."""
    if not _is_log(path):
        raise ValueError(f"{path} is not a MetriDeck log (its columns do not start with time, elapsed_s)")
    name, created = path.stem, datetime.fromtimestamp(path.stat().st_mtime)
    try:
        meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        name = str(meta.get("name") or name)
        created = datetime.fromisoformat(meta["started"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass                                             # the CSV is the log; the rest only describes it
    return LogRecord(path, name, created)


def list_logs(logs_dir: Path) -> list[LogRecord]:
    """The logs in a folder, newest first."""
    records = []
    for path in Path(logs_dir).glob("*.csv") if Path(logs_dir).is_dir() else ():
        try:
            records.append(log_record(path))
        except (OSError, ValueError, csv.Error):         # another CSV, or one that went away or is locked just now
            continue
    return sorted(records, key=lambda r: (r.created_epoch_seconds, r.path.name), reverse=True)


def list_records(library: Library, logs_dir: Path) -> list[Record]:
    """Everything a report can be made of, newest first."""
    records = [*library.list_captures(), *library.list_lcr_sweeps(), *library.list_lcr_batches(), *list_logs(logs_dir)]
    return sorted(records, key=lambda r: (r.created_epoch_seconds, file_of(r).name), reverse=True)


def is_run(path: Path) -> bool:
    """Is this the folder of a run of a test plan?"""
    return any((path / name).is_file() for name in (RECORD, JOURNAL))


def find_run(text: str, runs_dir: Path) -> Path | None:
    """The folder of a run: as a path, by a file of the record in it, or by its name in `runs_dir`. None: it is not one."""
    path = Path(text)
    if path.is_file() and path.name in (RECORD, JOURNAL):
        path = path.absolute().parent
    elif not path.is_dir() and path.name == text:
        path = Path(runs_dir) / text
    return path if is_run(path) else None


def list_runs(runs_dir: Path) -> tuple[list[RunRecord], list[str]]:
    """The runs in this folder, newest first, and why others cannot be read."""
    runs, left_out = [], []
    for folder in Path(runs_dir).iterdir() if Path(runs_dir).is_dir() else ():
        if is_run(folder):
            try:
                runs.append(RunRecord.load(folder))
            except (OSError, ValueError) as exc:
                left_out.append(f"{folder.name}: {exc}")
    return sorted(runs, key=lambda run: run.id, reverse=True), left_out


def open_record(path: Path) -> Record:
    """The record a file belongs to: its own file, or the .json or .csv beside it. ValueError: none."""
    name = path.name.lower()
    if name.endswith(SWEEP_SUFFIX):
        return sweep_record(path)
    if name.endswith(BATCH_SUFFIX):
        return batch_record(path)
    if path.suffix.lower() in CAPTURE_SUFFIXES:
        return capture_record(path, tries=READ_TRIES)
    if name.endswith(".events.jsonl"):
        return open_record(path.with_name(path.name[:-len(".events.jsonl")] + ".csv"))
    if name.endswith(".json"):
        for suffix in (*CAPTURE_SUFFIXES, ".csv"):
            if path.with_suffix(suffix).is_file():
                return open_record(path.with_suffix(suffix))
    if name.endswith(".csv"):
        for suffix, read in ((SWEEP_SUFFIX, sweep_record), (BATCH_SUFFIX, batch_record)):
            beside = path.with_name(path.stem + suffix)
            if beside.is_file():
                return read(beside)
        return log_record(path)
    raise ValueError(f"{path} is not a capture, an LCR sweep or batch, or a log of MetriDeck")


def _names(record: Record) -> set[str]:
    file = file_of(record)
    short = file.name
    for suffix in (SWEEP_SUFFIX, BATCH_SUFFIX, file.suffix):
        if short.endswith(suffix):
            short = short[:-len(suffix)]
            break
    return {record.name.casefold(), file.name.casefold(), short.casefold()}


def find_record(text: str, records: Iterable[Record]) -> Record:
    """The one record a person means: a file, or a name (upper or lower case) in `records`. RecordNotFound: there is
    none, there are several, or it cannot be read."""
    path = Path(text)
    if path.is_file():
        try:
            found = open_record(path)
        except (OSError, ValueError, csv.Error) as e:
            raise RecordNotFound(str(e)) from e
    else:
        hits = [r for r in records if text.casefold() in _names(r)]
        if not hits:
            raise RecordNotFound(f"there is no saved record or file named {text!r}")
        if len(hits) > 1:
            raise RecordNotFound(f"{len(hits)} records are named {text!r}, so name the file: "
                                 + ", ".join(file_of(r).name for r in hits))
        found = hits[0]
    if found.error:
        raise RecordNotFound(f"{file_of(found)} cannot be used: {found.error}")
    return found


def group_id(record: Record) -> str | None:
    """The Capture all or log a record was taken in. A log's own id is the name of its file."""
    if isinstance(record, LogRecord):
        return record.path.stem
    group = record.group
    return str(group["id"]) if isinstance(group, dict) and group.get("id") else None


def logs_of(records: Iterable[Record]) -> list[Path]:
    """The logs, still there, that these captures were taken in."""
    logs: list[Path] = []
    for record in records:
        group = getattr(record, "group", None)
        if isinstance(group, dict) and group.get("log"):
            path = Path(group["log"])
            if path.is_file():
                add_path(logs, path)
    return logs


def gather(chosen: Iterable[Record], records: Iterable[Record] = (), *, whole_groups: bool = False) -> ReportContents:
    """The chosen records and the logs they were taken in; with `whole_groups` also everything in `records` from the
    same Capture all or log. RecordNotFound: a chosen record was not taken in one."""
    chosen, contents = list(chosen), ReportContents()
    for record in chosen:
        contents.add(record)
    if whole_groups:
        ids = set()
        for record in chosen:
            ident = group_id(record)
            if ident is None:
                raise RecordNotFound(f"{file_of(record).name} was not taken in a Capture all or a log, "
                                     "so there is no group to add")
            ids.add(ident)
        for record in records:
            if group_id(record) in ids:
                if record.error:
                    contents.left_out.append(f"{file_of(record).name}: {record.error}")
                else:
                    contents.add(record)
    for path in logs_of(contents.captures):
        add_path(contents.logs, path)
    _refuse_clashes("captures", [r.npz for r in contents.captures])
    _refuse_clashes("logs", contents.logs)
    return contents


def _refuse_clashes(what: str, files: list[Path]) -> None:
    """A report is one folder with a copy of each file: two of the same name would leave one of them out."""
    seen: dict[str, Path] = {}
    for file in files:
        there = seen.setdefault(file.stem.casefold(), file)
        if there is not file:
            raise RecordNotFound(f"two {what} have the same file name and cannot be in one report: {there} and {file}")


def report_name(records: Iterable[Record]) -> str:
    """The newest record's name, "and N more"."""
    pool = list(records)
    newest = max(pool, key=lambda r: r.created_epoch_seconds)
    return newest.name if len(pool) == 1 else f"{newest.name} and {len(pool) - 1} more"
