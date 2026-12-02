"""The run: one row at a time, one bounded hold per instrument, and a Stop that answers at once.

`LogRunner` is the loop every entry point (the CLI, the Log tab) runs. Three rules shape it:

* **Per row, not per run.** Each instrument is taken with `source.hold(wait_s=row_wait)` for the row and
  put back straight away, `row_wait = min(0.5, interval_s / 4)`, so another program waiting for the same
  instrument is delayed by one row at a time and never by hours. An instrument that is not granted, or
  that answers nothing, leaves its own cells empty with the reason, and the row is written anyway.
* **A cadence that never bursts.** Row 0 starts as soon as the instruments have been described; each
  following row is due one interval after the previous one was. A row that started more than half an
  interval late is noted once and the next row is due a whole interval after that row *started*, so two
  rows never start less than half an interval apart and small jitter never drifts the schedule. Every
  row carries its real time.
* **Nothing is asked of an instrument outside its hold.** The identity and settings the sidecar reports
  are read under the startup hold - or, for an instrument that was not there then, under the hold of its
  first good row - and handed to the writer, which never calls a source itself.

A row is committed by the writer, and only then do its staged events reach the files, the counts and the
callbacks: a row that fails or is interrupted leaves nothing behind. Ctrl-C closes the log with the
reason `interrupted` and is re-raised; a failed write ends the run with `write error: …`."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from ..errors import ScopeBusy
from .definition import LogDefinition, ReadingRef
from .sources import Source
from .writer import CsvLogWriter, LogWriteError

log = logging.getLogger("freescope.datalog")

MAX_ROW_WAIT_S = 0.5        # one instrument is never held longer than this, however slow the cadence
WaveformSaver = Callable[[object, dict, str, int], object]


def pc_now() -> datetime:
    """The PC clock with its UTC offset: what a row's `time` column is stamped with."""
    return datetime.now().astimezone()


def _why(e: BaseException) -> str:
    """Why an instrument was not there, in words. A busy broker names who has it, and that is the reason
    the log keeps: "held by pytest (PID 4321)"."""
    if isinstance(e, ScopeBusy):
        holder = getattr(e, "holder", None) or {}
        name = holder.get("name")
        if name:
            pid = holder.get("pid")
            return f"held by {name}" + (f" (PID {pid})" if pid else "")
    return str(e) or type(e).__name__


class LogRunner:
    """One log's loop: the cadence, one bounded hold per instrument per row, a Stop from any thread."""

    def __init__(self, definition: LogDefinition, sources: dict[str, Source], writer: CsvLogWriter, *,
                 save_capture: WaveformSaver | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = pc_now,
                 on_row: Callable[[dict], None] | None = None,
                 on_notice: Callable[[str, dict], None] | None = None):
        """`sources` is keyed by the instrument id the definition's readings name. `save_capture` saves
        one waveform - capture, settings, instrument id, row - and returns the file it wrote; it is
        called with every hold released. `on_row(row)` and `on_notice(kind, event)` report what the last
        commit published.

        The writer is given this run's `clock`, so its once-a-second sidecar throttle follows the same
        time the rows do (ruling L6); the runner itself never forces a rewrite."""
        self.definition = definition
        self.sources = dict(sources)
        self.writer = writer
        self.save_capture = save_capture
        self.clock = clock
        self.now = now
        self.on_row = on_row
        self.on_notice = on_notice
        self.stop_event = threading.Event()
        self.row_wait_s = min(MAX_ROW_WAIT_S, definition.interval_s / 4)
        self.writer.clock = clock
        # what each instrument last said, and whether the sidecar has it yet
        self._settings: dict[str, dict[str, str]] = {}
        self._described: set[str] = set()
        # the events staged for the row being built, and what its commit will report
        self._events: list[tuple[str, dict]] = []
        # the definition's readings, by instrument, in the definition's order
        self._columns: dict[str, list[ReadingRef]] = {}
        for ref in definition.readings:
            self._columns.setdefault(ref.instrument, []).append(ref)

    # ---- stopping ------------------------------------------------------------------------------------------

    def stop(self) -> None:
        """End the run. Safe from any thread, and the wait between rows wakes at once."""
        self.stop_event.set()

    # ---- the run -------------------------------------------------------------------------------------------

    def run(self) -> str:
        """The log, until a limit, a Stop, a write error or Ctrl-C. Returns why it stopped."""
        interval_s = self.definition.interval_s
        max_rows = self.definition.max_rows
        rows = 0
        reason = "stopped"
        try:
            self._startup()
            first = due = self.clock()           # row 0 starts at once; `elapsed_s` counts from here
            deadline = (None if self.definition.duration_s is None
                        else first + self.definition.duration_s)
            while True:
                if self.stop_event.is_set():
                    break
                if max_rows is not None and rows >= max_rows:
                    reason = "rows"
                    break
                if deadline is not None and due >= deadline:
                    reason = "duration"          # a row never starts after the deadline
                    break
                wait_s = due - self.clock()
                if wait_s > 0 and self.stop_event.wait(wait_s):
                    break
                started_at = self.clock()
                if deadline is not None and started_at >= deadline:
                    reason = "duration"
                    break
                late_s = started_at - due
                if late_s > interval_s / 2:      # late: one note, and the cadence starts from this row
                    self._stage("delay", {"row": rows, "late_s": late_s})
                    due = started_at + interval_s
                else:
                    due = due + interval_s

                values = self._read_row(rows)
                when = self.now()
                row_info = {"row": rows, "time": when.isoformat(timespec="milliseconds"),
                            "elapsed_s": started_at - first, "values": values,
                            "events": list(self._events)}
                rows = self.writer.commit_row(when, started_at - first, values)
                events, self._events = self._events, []
                self.writer.write_sidecar()      # the writer's throttle says how often
                if self.on_row is not None:
                    self.on_row(row_info)
                self._deliver(events)
                self._save_waveforms(rows - 1, rows)
        except KeyboardInterrupt:
            self.writer.close("interrupted")
            raise
        except LogWriteError as e:
            reason = f"write error: {e}"
            self.writer.close(reason)
            return reason
        self.writer.close(reason)
        return reason

    # ---- what the instruments say once ----------------------------------------------------------------------

    def _startup(self) -> None:
        """Who each instrument is and what it starts with, asked under that instrument's own hold.

        An instrument that is not there now is not an error: the sidecar says so and it is described on
        its first good row instead."""
        for instrument, refs in self._columns.items():
            source = self.sources.get(instrument)
            if source is None:
                self._notice("error", {"row": None, "instrument": instrument,
                                       "reason": "this instrument is not in the run"})
                continue
            try:
                with source.hold(self.row_wait_s):
                    identity = source.identity()
                    source.units([ref.reading for ref in refs])   # under the hold, as everything else is
                    snapshot = source.snapshot()
            except Exception as e:                # noqa: BLE001 - a missing instrument starts out blank
                log.info("log: %s was not there at startup: %s", instrument, e)
                self._notice("error", {"row": None, "instrument": instrument, "reason": _why(e)})
                continue
            self._describe(instrument, identity, snapshot)

    def _describe(self, instrument: str, identity: object, snapshot: dict[str, str]) -> None:
        """The first identity and settings we got for this instrument, into the sidecar. Both were read
        under this instrument's hold: the writer is told, it never asks."""
        self.writer.set_identity(instrument, "" if identity is None else str(identity))
        self.writer.set_snapshot(instrument, dict(snapshot))
        self._settings[instrument] = dict(snapshot)
        self._described.add(instrument)

    # ---- one row --------------------------------------------------------------------------------------------

    def _read_row(self, row: int) -> dict[ReadingRef, float | None]:
        """Every instrument's cells for this row, each on its own: one that is not there leaves blanks."""
        values: dict[ReadingRef, float | None] = {}
        for instrument, refs in self._columns.items():
            source = self.sources.get(instrument)
            if source is None:
                self._stage_unavailable(row, refs, "this instrument is not in the run")
                continue
            try:
                with source.hold(self.row_wait_s):
                    self._check_settings(row, instrument, source)
                    readings = source.read([ref.reading for ref in refs])
            except Exception as e:                # noqa: BLE001 - one instrument's turn never stops the row
                self._stage_unavailable(row, refs, _why(e))
                continue
            for ref in refs:
                value, reason = readings.get(ref.reading, (None, "the instrument did not answer for it"))
                if value is None:
                    self._stage("error", {"row": row, "reading": ref.column,
                                          "reason": reason or "no reading"})
                values[ref] = value
        return values

    def _check_settings(self, row: int, instrument: str, source: Source) -> None:
        """The cheap settings fingerprint, once a row: what changed since the row before is written down,
        so numbers never quietly change what they mean."""
        if instrument not in self._described:     # first row that reached it: that is its starting point
            self._describe(instrument, source.identity(), source.snapshot())
            return
        before = self._settings.get(instrument, {})
        snapshot = source.snapshot()
        keys = [key for key in before if snapshot.get(key) != before[key]]
        keys += [key for key in snapshot if key not in before]
        if keys:
            self._stage("settings_change", {"row": row, "instrument": instrument,
                                            "before": {key: before.get(key) for key in keys},
                                            "after": {key: snapshot.get(key) for key in keys}})
        self._settings[instrument] = dict(snapshot)

    def _stage_unavailable(self, row: int, refs: list[ReadingRef], reason: str) -> None:
        """One instrument had no turn in this row: an empty cell and a reason for each of its readings."""
        for ref in refs:
            self._stage("error", {"row": row, "reading": ref.column, "reason": reason})

    # ---- waveforms ------------------------------------------------------------------------------------------

    def _save_waveforms(self, row: int, committed: int) -> None:
        """Every `waveform_every` committed rows: the capture under that instrument's hold, the file
        outside every hold (writing while holding an instrument would keep it from everyone else). Only
        the first instrument that can capture has waveforms, and a failure is a note, never a stop."""
        every = self.definition.waveform_every
        if every is None or self.save_capture is None or committed % every:
            return
        for instrument in self._columns:
            source = self.sources.get(instrument)
            if source is None:
                continue
            try:
                with source.hold(self.row_wait_s):
                    capture, settings = source.capture()
            except Exception as e:                # noqa: BLE001 - a missed waveform says so and moves on
                self._notice("error", {"row": row, "instrument": instrument, "reason": _why(e)})
                return
            try:
                path = self.save_capture(capture, settings, instrument, row)
            except Exception as e:                # noqa: BLE001 - saving the file is the caller's to fail
                self._notice("error", {"row": row, "instrument": instrument, "reason": _why(e)})
                return
            self._notice("waveform", {"row": row, "instrument": instrument,
                                      "npz": path.name if isinstance(path, Path) else str(path or "")})
            return

    # ---- events: staged for the row, or on their own ----------------------------------------------------------

    def _stage(self, kind: str, event: dict) -> None:
        """An event of the row being built: it reaches the files, the counts and the callbacks only when
        that row is committed."""
        self.writer.stage(kind, event)
        self._events.append((kind, event))

    def _notice(self, kind: str, event: dict) -> None:
        """An event that belongs to no row of its own (startup, a waveform, a missed one): the writer
        journals it now."""
        self.writer.note(kind, event)
        if self.on_notice is not None:
            self.on_notice(kind, event)

    def _deliver(self, events: list[tuple[str, dict]]) -> None:
        """What this commit published, to whoever is watching the log."""
        if self.on_notice is None:
            return
        for kind, event in events:
            self.on_notice(kind, event)
