"""The log on disk: a wide CSV, a JSON sidecar and an event journal, with committed rows.

A row is committed when every byte of it - its CSV line and its staged journal events - is written
and flushed; a row that fails or is interrupted is truncated back to the last committed offset, in
both files at once. The sidecar only ever describes committed rows and is rewritten atomically."""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from ..desk.library import safe_name
from .definition import LogDefinition, ReadingRef

RECENT_LIMIT = 200                      # per kind, in memory and in the sidecar
_SIDECAR_MIN_INTERVAL_S = 1.0           # the sidecar is rewritten at most once a second
_COUNT_KEYS = {"error": "errors", "settings_change": "settings_changes",
               "delay": "delays", "waveform": "waveforms"}


class LogWriteError(OSError):
    """A write to the log's files failed; the row it belongs to was not committed."""


def write_json_atomic(path: str | Path, obj: Any) -> None:
    """JSON to a temp file beside `path`, then `os.replace`: readers see the old file or the new one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(obj, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def reserve_stem(folder: str | Path, started: datetime, name: str) -> tuple[str, Any]:
    """Claim "<YYYY-mm-dd_HHMMSS>_<safe name>" for one log (then "_2", "_3", …, the Library's
    pattern): the CSV is created exclusively, and only when none of the log's three files -
    .csv, .json, .events.jsonl - exists for that stem. Returns the stem and the open CSV."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    base = f"{started:%Y-%m-%d_%H%M%S}_{safe_name(name)}"
    n = 1
    while True:
        stem = base if n == 1 else f"{base}_{n}"
        if not (folder / f"{stem}.json").exists() and not (folder / f"{stem}.events.jsonl").exists():
            try:
                return stem, open(folder / f"{stem}.csv", "x", encoding="utf-8", newline="")
            except FileExistsError:
                pass
        n += 1


def _event_line(kind: str, event: dict) -> str:
    return json.dumps({"kind": kind, **event}, ensure_ascii=False, default=str) + "\n"


def _number(value: float | None) -> str:
    return "" if value is None else repr(float(value))


def _row_line(when: datetime, elapsed_s: float, readings: tuple[ReadingRef, ...],
              values: Mapping[ReadingRef, float | None]) -> str:
    if when.tzinfo is None:
        when = when.astimezone()                 # the CSV time always carries a UTC offset
    cells = [_number(values.get(ref)) for ref in readings]
    return ",".join([when.isoformat(timespec="milliseconds"), repr(float(elapsed_s)), *cells]) + "\n"


@dataclass(frozen=True)
class _State:
    """Everything the sidecar says, immutable once built; `staged` are the events of the row being
    built, which reach the files only with the next commit."""

    rows: int = 0
    counts: dict = field(default_factory=lambda: {key: 0 for key in _COUNT_KEYS.values()})
    recent: dict = field(default_factory=dict)         # kind -> tuple of events, newest last
    instruments: dict = field(default_factory=dict)    # id -> {"model", "identity", "settings_at_start"}
    staged: tuple = ()                                 # (kind, event) pairs


def _advance(state: _State, events: tuple, rows_delta: int) -> _State:
    """A new state with these events counted and their kinds' `recent` tails extended."""
    counts = dict(state.counts)
    recent = dict(state.recent)
    for kind, event in events:
        key = _COUNT_KEYS.get(kind)
        if key is not None:
            counts[key] = counts.get(key, 0) + 1
        recent[kind] = (recent.get(kind, ()) + (event,))[-RECENT_LIMIT:]
    return _State(rows=state.rows + rows_delta, counts=counts, recent=recent,
                  instruments=state.instruments, staged=())


def _discard(file, offset: int) -> None:
    """Cut a file back to `offset` (best effort: the original error is the one that matters)."""
    try:
        file.truncate(offset)
        file.seek(offset)
    except OSError:
        pass


class CsvLogWriter:
    """One log's three files. `stage` events belong to the row being built; `commit_row` writes them
    and the CSV row as one boundary; `note` writes an event that belongs to no row."""

    def __init__(self, folder: str | Path, definition: LogDefinition,
                 sources: Mapping[str, Any], *, started: datetime):
        self.definition = definition
        self.sources = dict(sources)
        self.started = started
        folder = Path(folder)
        stem, self._csv = reserve_stem(folder, started, definition.name)
        self._stem = stem
        self.csv_path = folder / f"{stem}.csv"
        self.sidecar_path = folder / f"{stem}.json"
        self.journal_path = folder / f"{stem}.events.jsonl"
        self._journal = open(self.journal_path, "x", encoding="utf-8", newline="")
        self._closed = False
        self._stopped: str | None = None
        self._stop_reason: str | None = None
        self._last_sidecar_s: float | None = None
        self._identities: dict[str, str] = {}
        self._state = _State(instruments={instrument: {"model": getattr(source, "model", ""),
                                                       "identity": "", "settings_at_start": {}}
                                          for instrument, source in self.sources.items()})
        try:
            self._csv.write(self._header_line() + "\n")
            self._csv.flush()
        except OSError as e:
            self._close_files()
            raise LogWriteError(f"writing the header of {self.csv_path}: {e}") from e

    # ---- paths and the header ---------------------------------------------------------------------------

    def _header_line(self) -> str:
        names: dict[str, list[str]] = {}
        for ref in self.definition.readings:
            names.setdefault(ref.instrument, []).append(ref.reading)
        units: dict[tuple[str, str], str | None] = {}
        for instrument, readings in names.items():
            source = self.sources.get(instrument)
            if source is not None:
                for reading, unit in source.units(readings).items():
                    units[(instrument, reading)] = unit
        columns = ["time", "elapsed_s"]
        for ref in self.definition.readings:
            unit = units.get((ref.instrument, ref.reading))
            columns.append(ref.column + (f" [{unit}]" if unit else ""))
        return ",".join(columns)

    # ---- rows ---------------------------------------------------------------------------------------------

    def stage(self, kind: str, event: dict) -> None:
        """Hold an event for the row being built, in memory; it reaches the files with `commit_row`."""
        self._state = replace(self._state, staged=self._state.staged + ((kind, dict(event)),))

    def commit_row(self, time: datetime, elapsed_s: float,
                   values: Mapping[ReadingRef, float | None]) -> int:
        """Write the staged events and this CSV row as one committed boundary; returns the row number.

        The next metadata state is built before anything is written; after both files are flushed it
        is published with the one assignment below - the commit point, after which nothing in this
        method runs but the return. Any exception before it (a full disk, a Ctrl-C) truncates both
        files back to their recorded offsets, discards the staged events and re-raises."""
        state = self._state
        next_state = _advance(state, state.staged, rows_delta=1)
        csv_offset, journal_offset = self._csv.tell(), self._journal.tell()
        try:
            try:
                for kind, event in state.staged:
                    self._journal.write(_event_line(kind, event))
                self._journal.flush()
                self._csv.write(_row_line(time, elapsed_s, self.definition.readings, values))
                self._csv.flush()
            except OSError as e:
                raise LogWriteError(f"writing row {next_state.rows} to {self.csv_path}: {e}") from e
            self._state = next_state      # the commit point
        except BaseException:
            if self._state is not next_state:
                _discard(self._journal, journal_offset)
                _discard(self._csv, csv_offset)
                self._state = replace(state, staged=())   # discard the staged events
            raise
        return next_state.rows

    def note(self, kind: str, event: dict) -> None:
        """An event that belongs to no uncommitted row (startup, a post-commit waveform save, stop):
        one journal line, a bounded `recent` tail, and a count."""
        state = self._state
        event = dict(event)
        next_state = _advance(state, ((kind, event),), rows_delta=0)
        journal_offset = self._journal.tell()
        try:
            try:
                self._journal.write(_event_line(kind, event))
                self._journal.flush()
            except OSError as e:
                raise LogWriteError(f"writing to the journal {self.journal_path}: {e}") from e
            self._state = next_state
        except BaseException:
            if self._state is not next_state:
                _discard(self._journal, journal_offset)
            raise

    def set_snapshot(self, instrument: str, snapshot: dict[str, str]) -> None:
        """The settings this instrument had at the start (or at its first reachable row)."""
        instruments = {key: dict(entry) for key, entry in self._state.instruments.items()}
        entry = instruments.setdefault(instrument, {"model": "", "identity": "",
                                                    "settings_at_start": {}})
        entry["settings_at_start"] = dict(snapshot)
        self._state = replace(self._state, instruments=instruments)

    # ---- the sidecar ---------------------------------------------------------------------------------------

    def _identity(self, instrument: str) -> str:
        """The source's identity words, asked at most once and never fatally: a meter that will not
        answer just leaves the field empty until a later rewrite."""
        if instrument not in self._identities:
            source = self.sources.get(instrument)
            if source is not None:
                try:
                    self._identities[instrument] = str(source.identity())
                except Exception:                # noqa: BLE001 - the sidecar must not fail for this
                    return ""
        return self._identities.get(instrument, "")

    def _sidecar_dict(self) -> dict:
        state = self._state
        instruments = {}
        for instrument, entry in state.instruments.items():
            instruments[instrument] = {"model": entry["model"],
                                       "identity": entry["identity"] or self._identity(instrument),
                                       "settings_at_start": dict(entry["settings_at_start"])}
        return {"format": 1, "name": self.definition.name, "definition": self.definition.to_json(),
                "instruments": instruments, "started": self.started.isoformat(),
                "stopped": self._stopped, "stop_reason": self._stop_reason, "rows": state.rows,
                "counts": dict(state.counts),
                "recent": {kind: [dict(event) for event in events]
                           for kind, events in state.recent.items()},
                "journal": f"{self._stem}.events.jsonl"}

    def write_sidecar(self, *, force: bool = False) -> None:
        """Rewrite the sidecar from the published state (at most once a second, unless forced)."""
        now = time.monotonic()
        if not force and self._last_sidecar_s is not None \
                and now - self._last_sidecar_s < _SIDECAR_MIN_INTERVAL_S:
            return
        try:
            write_json_atomic(self.sidecar_path, self._sidecar_dict())
        except OSError as e:
            raise LogWriteError(f"writing the sidecar {self.sidecar_path}: {e}") from e
        self._last_sidecar_s = now

    # ---- closing -------------------------------------------------------------------------------------------

    def _close_files(self) -> None:
        for file in (self._journal, self._csv):
            try:
                file.close()
            except OSError:
                pass

    def close(self, reason: str, error: BaseException | None = None) -> None:
        """Finish the log: close CSV and journal, then rewrite the sidecar with the stop. If that
        final rewrite fails, the previous sidecar stays and the original error (if any) is raised."""
        if self._closed:
            return
        self._closed = True
        self._stop_reason = reason
        self._stopped = datetime.now().astimezone().isoformat(timespec="seconds")
        self._close_files()
        try:
            write_json_atomic(self.sidecar_path, self._sidecar_dict())
        except OSError as e:
            if error is not None:
                raise error from e
            raise LogWriteError(f"writing the final sidecar {self.sidecar_path}: {e}") from e
