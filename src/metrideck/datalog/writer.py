"""The log on disk: a wide CSV, a JSON sidecar and an event journal, with committed rows.

A row is committed when every byte of it - its CSV line and its staged journal events - is written
and flushed; a row that fails or is interrupted is truncated back to the last committed offset, in
both files at once. The sidecar only ever describes committed rows and is rewritten atomically.

Both streams are opened binary and unbuffered (`"xb"`, `buffering=0`) and every write checks that
the whole line went: nothing is ever held in a buffer, so after a failed or short write the two
`truncate` calls of the rollback really do put the files back - and a rollback that cannot is
reported, with the writer closed to further writes.

What the instruments say never comes from here: the writer reads only their `model` and `units()` (both
answered from the model's own tables, with no instrument traffic), and takes everything else - identity,
settings - through `set_identity` and `set_snapshot`, from a caller that asked under the instrument's own
hold. Its once-a-second sidecar throttle follows the `clock` it is given, which is the runner's own."""
from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from ..records.library import safe_name
from .definition import LogDefinition, ReadingRef

RECENT_LIMIT = 200                      # per kind, in memory and in the sidecar
_SIDECAR_MIN_INTERVAL_S = 1.0           # the sidecar is rewritten at most once a second
COUNT_KEYS = {"error": "errors", "settings_change": "settings_changes",
              "delay": "delays", "waveform": "waveforms"}   # the sidecar's `counts`, for every log writer
BOOKMARK_COUNT_KEY = "bookmarks"        # added to `counts` only once at least one bookmark fires


class LogWriteError(OSError):
    """A write to the log's files failed; the row it belongs to was not committed."""


_REPLACE_TRIES = 5              # of the replacement, when a reader of the file is what refuses it
_REPLACE_WAIT_S = 0.02          # doubling between the tries: 0.02, 0.04, 0.08, 0.16 s


def _refused_because_open(e: OSError) -> bool:
    """Windows' two ways of saying "something is reading that file right now"."""
    return isinstance(e, PermissionError) and getattr(e, "winerror", None) in (5, 32)


def _replace(src: str, dst: Path) -> None:
    """`os.replace`, trying again while a reader of `dst` is what refuses it.

    A sidecar is replaced, not rewritten, and on Windows a file that some reader has open cannot be
    replaced while it is: `[WinError 5] Access is denied`. The Library listing a log folder reads every
    sidecar in it, so an ordinary refresh collides with the log writing one, and a log that called that a
    failed write would end because someone looked at it. Measured on the owner's host (2026-12-03): a
    plain read handle refuses `os.replace`, and a reader opened with `FILE_SHARE_DELETE` does not fix it -
    `MoveFileEx` still refuses it while any handle is open - whereas replacing once the reader has let go,
    or moving the open file aside first, works. So the writer waits for the read, which lasts
    milliseconds. A refusal that outlasts the tries is something else - a read-only folder, the file held
    by a process that is not going to let go - and is raised as it always was."""
    delay = _REPLACE_WAIT_S
    for attempt in range(_REPLACE_TRIES):
        try:
            os.replace(src, dst)
            return
        except OSError as e:
            if not _refused_because_open(e) or attempt == _REPLACE_TRIES - 1:
                raise
        time.sleep(delay)
        delay *= 2


def write_json_atomic(path: str | Path, obj: Any) -> None:
    """JSON to a temp file beside `path`, then `os.replace`: readers see the old file or the new one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(obj, fh, ensure_ascii=False)
        _replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def reserve_stem(folder: str | Path, started: datetime, name: str) -> tuple[str, Any]:
    """Claim "<YYYY-mm-dd_HHMMSS>_<safe name>" for one log (then "_2", "_3", …, the Library's
    pattern): the CSV is created exclusively in binary mode, and only when none of the log's three
    files - .csv, .json, .events.jsonl - exists for that stem. Returns the stem and the open CSV: the
    caller made that file, and it is the only one of the three this call acquires."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    base = f"{started:%Y-%m-%d_%H%M%S}_{safe_name(name)}"
    n = 1
    while True:
        stem = base if n == 1 else f"{base}_{n}"
        if not (folder / f"{stem}.json").exists() and not (folder / f"{stem}.events.jsonl").exists():
            try:
                return stem, open(folder / f"{stem}.csv", "xb", buffering=0)
            except FileExistsError:
                pass
        n += 1


def event_line(kind: str, event: dict) -> str:
    """One journal line: `{"kind": ..., ...}`, the shape every log's journal uses."""
    return json.dumps({"kind": kind, **event}, ensure_ascii=False, default=str) + "\n"


def _number(value: float | None) -> str:
    return "" if value is None else repr(float(value))


def _row_line(when: datetime, elapsed_s: float, readings: tuple[ReadingRef, ...],
              values: Mapping[ReadingRef, float | None]) -> str:
    if when.tzinfo is None:
        when = when.astimezone()                 # the CSV time always carries a UTC offset
    cells = [_number(values.get(ref)) for ref in readings]
    return ",".join([when.isoformat(timespec="milliseconds"), repr(float(elapsed_s)), *cells]) + "\n"


def _write_line(file, line: str) -> None:
    """Write a whole line to an unbuffered binary file: a raw write can stop short, so keep going and
    say so when the rest will not fit. Nothing is left in a buffer, which is what makes the rollback's
    `truncate` exact."""
    data = line.encode("utf-8")
    left = memoryview(data)
    while left:
        written = file.write(left)
        if not written:
            raise OSError(f"the device took no more bytes: {len(data) - len(left)} of {len(data)}")
        left = left[written:]


def _restore(file, offset: int) -> str | None:
    """Cut a file back to `offset` and stand there. Returns the reason it could not, or None: a
    rollback that failed is never hidden, because the file may still hold part of an uncommitted row."""
    try:
        file.truncate(offset)
        file.seek(offset)
    except (OSError, ValueError) as e:            # a stream closed under us says so too
        return f"{type(e).__name__}({e})"
    return None


@dataclass(frozen=True)
class _State:
    """Everything the sidecar says, immutable once built; `staged` are the events of the row being
    built, which reach the files only with the next commit."""

    rows: int = 0
    counts: dict = field(default_factory=lambda: {key: 0 for key in COUNT_KEYS.values()})
    recent: dict = field(default_factory=dict)         # kind -> tuple of events, newest last
    instruments: dict = field(default_factory=dict)    # id -> {"model", "identity", "settings_at_start"}
    staged: tuple = ()                                 # (kind, event) pairs


def _advance(state: _State, events: tuple, rows_delta: int, staged: tuple = ()) -> _State:
    """A new state with these events counted and their kinds' `recent` tails extended. `staged` is what
    stays pending: nothing for a committed row, the row's own events for a standalone note."""
    counts = dict(state.counts)
    recent = dict(state.recent)
    for kind, event in events:
        key = COUNT_KEYS.get(kind)
        if key is not None:
            counts[key] = counts.get(key, 0) + 1
        elif kind == "bookmark":
            counts[BOOKMARK_COUNT_KEY] = counts.get(BOOKMARK_COUNT_KEY, 0) + 1
        recent[kind] = (recent.get(kind, ()) + (event,))[-RECENT_LIMIT:]
    return _State(rows=state.rows + rows_delta, counts=counts, recent=recent,
                  instruments=state.instruments, staged=staged)


class CsvLogWriter:
    """One log's three files. `stage` events belong to the row being built; `commit_row` writes them
    and the CSV row as one boundary; `note` writes an event that belongs to no row."""

    def __init__(self, folder: str | Path, definition: LogDefinition,
                 sources: Mapping[str, Any], *, started: datetime, clock: Callable[[], float] | None = None,
                 units: Mapping[str, Mapping[str, str | None]] | None = None):
        """`sources` is read for `model` only - an attribute, never a call. The column suffixes come from
        `units` (what the caller read from each source's own table: see `runner.header_units`), the
        identity and settings from `set_identity` and `set_snapshot` (ruling L5), and the sidecar
        throttle keeps time by `clock`, which a runner gives it its own (ruling L6)."""
        self.definition = definition
        self.sources = dict(sources)
        self.started = started
        self.clock = clock if clock is not None else time.monotonic
        self.units: dict[str, dict[str, str | None]] = {instrument: dict(by_reading)
                                                        for instrument, by_reading in (units or {}).items()}
        folder = Path(folder)
        # The log goes where it was told - and the folder is spelled out in full at the moment that knows
        # what the name was relative to, because what is saved *about* this log (the path beside the
        # waveforms it captured) is read back later, from somewhere else, with no idea of that. A relative
        # `--out run-output` means the working directory of this process; on Windows `--out D:run-output`
        # means the working directory of drive D, which is neither absolute nor a join onto this drive's
        # directory: that join leaves the name as it was, and pathlib's own spelling of it is not one the
        # system accepts. `os.path.abspath` resolves it the way this platform means it.
        folder = Path(os.path.abspath(folder))
        self.folder: Path = folder
        self._stem: str | None = None
        self._csv = None
        self._journal = None
        self.csv_path: Path | None = None
        self.sidecar_path: Path | None = None
        self.journal_path: Path | None = None
        self._closed = False
        self._damaged = False
        self._created: list[Path] = []               # only what this instance's own exclusive creates made
        self._stopped: str | None = None
        # how the log ended, as its own files say it: the runner's reason (`rows`, `stopped`, `interrupted`,
        # `write error: …`) or `failed to start`, and only once `close` has written it into the sidecar.
        # Whoever reports the log to a person reads this, so the window and the sidecar never give two
        # different endings for one run.
        self.stop_reason: str | None = None
        # ... and what the run ended as whether or not that ever reached the sidecar: `close` knows the
        # ending before the last write that carries it, and an ending that was never published is still the
        # run's ending - it is just not one its files can be checked against.
        self.ending: str | None = None
        self._last_sidecar_s: float | None = None
        self._state = _State(instruments={instrument: {"model": getattr(source, "model", ""),
                                                       "identity": "", "settings_at_start": {}}
                                          for instrument, source in self.sources.items()})
        try:
            self._stem, self._csv = reserve_stem(folder, started, definition.name)
            self.csv_path = folder / f"{self._stem}.csv"
            self.sidecar_path = folder / f"{self._stem}.json"
            self.journal_path = folder / f"{self._stem}.events.jsonl"
            self._created.append(self.csv_path)      # reserve_stem returns only a CSV it just made
            header = self._header_line()             # made from what the caller gave us, not from a source
            self._journal = open(self.journal_path, "xb", buffering=0)
            self._created.append(self.journal_path)  # an "xb" that raised FileExistsError acquired nothing
            _write_line(self._csv, header + "\n")
            self._csv.flush()
        except BaseException as e:
            self._close_files()                      # close what was acquired, in any failure order
            self._remove_started_files()             # and leave no half-made log behind
            if isinstance(e, OSError):
                raise LogWriteError(f"opening the log {definition.name!r} in {folder}: {e}") from e
            raise

    # ---- paths and the header ---------------------------------------------------------------------------

    def _header_line(self) -> str:
        columns = ["time", "elapsed_s"]
        for ref in self.definition.readings:
            unit = self.units.get(ref.instrument, {}).get(ref.reading)
            columns.append(ref.column + (f" [{unit}]" if unit else ""))
        line = io.StringIO()
        csv.writer(line, lineterminator="").writerow(columns)       # (in quotes where a name has a comma)
        return line.getvalue()

    # ---- rows ---------------------------------------------------------------------------------------------

    def _usable(self) -> None:
        """A log whose rollback failed is inconsistent on disk: it gets no further writes."""
        if self._damaged:
            raise LogWriteError(f"the log {self._stem} could not be rolled back after a write failed; "
                                f"it is not written to again")

    def stage(self, kind: str, event: dict) -> None:
        """Hold an event for the row being built, in memory; it reaches the files with `commit_row`."""
        self._usable()
        self._state = replace(self._state, staged=self._state.staged + ((kind, dict(event)),))

    def commit_row(self, time: datetime, elapsed_s: float,
                   values: Mapping[ReadingRef, float | None]) -> int:
        """Write the staged events and this CSV row as one committed boundary; returns the row number.

        Getting the next metadata state ready and asking both files where they are happen inside the
        guarded block, so a failure there is rolled back like any other. After both files are flushed
        the state is published with the one assignment below - the commit point, after which nothing in
        this method runs but the return. Any exception before it (a full disk, a Ctrl-C) truncates both
        files back to their recorded offsets, discards the staged events even when no byte was written,
        and re-raises; a rollback that itself fails is reported and closes the log to further writes."""
        self._usable()
        state = self._state
        next_state: _State | None = None
        offsets: list[tuple[Any, int, str]] = []
        try:
            try:
                next_state = _advance(state, state.staged, rows_delta=1)
                # each offset is recorded as it is learned, so a failure part-way through this still
                # restores the file whose offset was already known
                for file, label in ((self._journal, "the journal"), (self._csv, "the CSV")):
                    offsets.append((file, file.tell(), label))
                for kind, event in state.staged:
                    _write_line(self._journal, event_line(kind, event))
                self._journal.flush()
                _write_line(self._csv, _row_line(time, elapsed_s, self.definition.readings, values))
                self._csv.flush()
            except OSError as e:
                raise LogWriteError(f"writing row {state.rows + 1} to {self.csv_path}: {e}") from e
            self._state = next_state      # the commit point
        except BaseException as e:
            if self._state is not next_state:
                # each file back to its own recorded offset, whether or not the other one can be
                problems = [f"could not restore {label} to {offset} bytes: {why}"
                            for file, offset, label in offsets if (why := _restore(file, offset))]
                self._state = replace(state, staged=())   # discard the staged events either way
                if problems:
                    self._damaged = True
                    raise LogWriteError(f"could not roll back row {state.rows + 1} of {self._stem}: "
                                        f"{'; '.join(problems)}") from e
            raise
        return next_state.rows

    def note(self, kind: str, event: dict) -> None:
        """An event that belongs to no uncommitted row (startup, a post-commit waveform save, stop):
        one journal line, a bounded `recent` tail, and a count. Whatever is staged for the row being
        built stays staged: a note does not commit it and must not lose it."""
        self._usable()
        state = self._state
        event = dict(event)
        next_state: _State | None = None
        offset: int | None = None
        try:
            try:
                next_state = _advance(state, ((kind, event),), rows_delta=0, staged=state.staged)
                offset = self._journal.tell()
                _write_line(self._journal, event_line(kind, event))
                self._journal.flush()
            except OSError as e:
                raise LogWriteError(f"writing to the journal {self.journal_path}: {e}") from e
            self._state = next_state
        except BaseException as e:
            if self._state is not next_state:
                why = _restore(self._journal, offset) if offset is not None else None
                if why:
                    self._damaged = True
                    raise LogWriteError(f"could not roll back a {kind} note in {self._stem}: "
                                        f"the journal stayed at {offset}+ bytes: {why}") from e
            raise

    def set_snapshot(self, instrument: str, snapshot: dict[str, str]) -> None:
        """The settings this instrument had at the start (or at its first reachable row)."""
        instruments = {key: dict(entry) for key, entry in self._state.instruments.items()}
        entry = instruments.setdefault(instrument, {"model": "", "identity": "",
                                                    "settings_at_start": {}})
        entry["settings_at_start"] = dict(snapshot)
        self._state = replace(self._state, instruments=instruments)

    def set_identity(self, instrument: str, identity: str) -> None:
        """The identity words of one instrument, as the runner read them under that instrument's hold.

        The writer never asks a source for this: `*IDN?` or `ID` outside the caller's hold would queue for
        the instrument from wherever the sidecar happened to be written (ruling L5). Until someone says,
        the sidecar's field is empty."""
        instruments = {key: dict(entry) for key, entry in self._state.instruments.items()}
        entry = instruments.setdefault(instrument, {"model": "", "identity": "",
                                                    "settings_at_start": {}})
        entry["identity"] = str(identity or "")
        self._state = replace(self._state, instruments=instruments)

    # ---- the sidecar ---------------------------------------------------------------------------------------

    def _sidecar_dict(self, stop_reason: str | None = None) -> dict:
        """The sidecar as one write sees it. `stop_reason` is the ending that write carries: the run's, when
        `close` publishes it, and nothing at all while the run is still going on."""
        state = self._state
        instruments = {instrument: {"model": entry["model"], "identity": entry["identity"],
                                    "settings_at_start": dict(entry["settings_at_start"])}
                       for instrument, entry in state.instruments.items()}
        return {"format": 1, "name": self.definition.name, "definition": self.definition.to_json(),
                "instruments": instruments, "started": self.started.isoformat(),
                "stopped": self._stopped, "stop_reason": stop_reason, "rows": state.rows,
                "counts": dict(state.counts),
                "recent": {kind: [dict(event) for event in events]
                           for kind, events in state.recent.items()},
                "journal": f"{self._stem}.events.jsonl"}

    def write_sidecar(self, *, force: bool = False) -> None:
        """Rewrite the sidecar from the published state (tried at most once a second of `self.clock`, unless
        forced - which only a caller writing its own log out of a run does)."""
        self._usable()
        now = self.clock()
        if not force and self._last_sidecar_s is not None \
                and now - self._last_sidecar_s < _SIDECAR_MIN_INTERVAL_S:
            return
        try:
            write_json_atomic(self.sidecar_path, self._sidecar_dict())
        except OSError as e:
            raise LogWriteError(f"writing the sidecar {self.sidecar_path}: {e}") from e
        finally:
            self._last_sidecar_s = self.clock()

    # ---- closing -------------------------------------------------------------------------------------------

    def _close_files(self) -> None:
        for file in (self._journal, self._csv):
            if file is None:
                continue
            try:
                file.close()
            except OSError:
                pass

    def _remove_started_files(self) -> None:
        """Throw away a log that never got its header, and only the files this instance actually made.
        A file that appeared between the stem check and the exclusive create belongs to whoever made
        it: an `"xb"` that raised `FileExistsError` acquired nothing, so it is not ours to delete."""
        for path in reversed(self._created):         # the journal before the CSV it was named with
            try:
                path.unlink()
            except OSError:
                pass

    def close(self, reason: str, error: BaseException | None = None) -> None:
        """Finish the log: close CSV and journal, then rewrite the sidecar with the stop. If that final
        rewrite fails, the previous sidecar stays and the original error (if any) is raised.

        `stop_reason` is what the sidecar on disk says, so it waits for that write; `ending` is what the run
        ended as either way. A Ctrl-C in the last write leaves the two apart, and a window that reported the
        ending the files never got would be claiming something nobody can check.

        A signal can land on either side of the replacement though, and only one of those leaves the ending
        published - so an interrupted write asks the sidecar what it says rather than assuming the worst. The
        interruption is the run's story either way and travels."""
        if self._closed:
            return
        self._closed = True
        self._stopped = datetime.now().astimezone().isoformat(timespec="seconds")
        self.ending = reason
        self._close_files()
        try:
            write_json_atomic(self.sidecar_path, self._sidecar_dict(reason))
            # recorded inside the protected region: a signal on this very line comes after the replacement,
            # and the handler below asks the sidecar, which by then says this ending
            self.stop_reason = reason
        except OSError as e:
            if error is not None:
                raise error from e
            raise LogWriteError(f"writing the final sidecar {self.sidecar_path}: {e}") from e
        except BaseException:
            # not a refusal to write, but a signal part-way through: the sidecar is replaced rather than
            # rewritten, so either the new one - ending and all - is the file on disk or the last good one
            # still is, and the sidecar itself is what says which. Whatever it says is what this log can be
            # reported as; the signal is not swallowed on the way out.
            self.stop_reason = self._published_ending()
            raise

    def _published_ending(self) -> str | None:
        """What the sidecar on disk says about how the run ended: None when it says nothing, and None when it
        cannot be read at all - which is only ever the safe answer, since nothing was then shown to be
        published."""
        try:
            published = json.loads(self.sidecar_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        value = published.get("stop_reason") if isinstance(published, dict) else None
        return value if isinstance(value, str) else None
