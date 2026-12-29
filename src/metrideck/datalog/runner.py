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
* **Nothing is asked of an instrument outside its hold.** Identity and settings are read under a hold -
  the startup hold, or the hold of the instrument's first good row. What startup learns is the record of
  how the run began and reaches the writer at once; what the first good row of an instrument startup
  missed learns reaches it only with a row that was actually committed. The writer is told everything: it
  calls no source itself. `header_units` is the one exception, and an easy one: a source's `units()` is
  answered from the model's tables, with no traffic, so it never queues for anyone.

Stop is checked before every piece of hardware work - before each startup hold, once inside it, between
the startup asks, after the wait between rows, before a waveform hold and once inside that one too - so a
Stop never starts a request; what is already in flight unwinds through its hold. The log is closed exactly
once, on every way out, including a callback or a clock that raises.

A row is committed by the writer, and only then do its staged events reach the files, the counts and the
callbacks: a row that fails or is interrupted leaves nothing behind. Ctrl-C closes the log with the
reason `interrupted` and is re-raised; a failed write ends the run with `write error: …`."""
from __future__ import annotations

import inspect
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping

from ..errors import Preempted, ScopeBusy, ServiceGone
from ..instruments.models import get_model
from .definition import LogDefinition, ReadingRef, TriggerRule
from .sources import IoSource, Source
from .writer import CsvLogWriter, LogWriteError

log = logging.getLogger("metrideck.datalog")

MAX_ROW_WAIT_S = 0.5        # how long a row will wait for an instrument, never how long it keeps it: a
                            # source holds for one read, and this only bounds asking for the turn


@dataclass(frozen=True)
class Waveform:
    """What saving one waveform brought back: the file it wrote, and anything that went wrong with the
    metadata beside it. A capture whose sidecar could not be written is kept on disk - the waveform is the
    part worth recovering - but it has no group and no settings, and the log has to say so rather than note
    an ordinary success. A saver with nothing to warn about may return the path on its own."""
    path: Path | str
    warning: str | None = None


WaveformSaver = Callable[..., Waveform | Path | str | None]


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


def _changed_keys(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """The settings that differ between two looks at one instrument - only those keys, so a change says
    what changed. The fingerprint itself is the source's, and cheap enough to take once a row."""
    keys = [key for key in before if after.get(key) != before[key]]
    keys += [key for key in after if key not in before]
    return keys


def _saver_accepts_trigger(save_capture: WaveformSaver | None) -> bool:
    """True when `save_capture` accepts a `trigger=` keyword argument without breaking 4-arg callbacks."""
    if save_capture is None:
        return False
    try:
        sig = inspect.signature(save_capture)
    except (TypeError, ValueError):
        return False
    for name, param in sig.parameters.items():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if name == "trigger" and param.kind is not inspect.Parameter.POSITIONAL_ONLY:
            return True
    return False


def _source_is_capturable(source: Source) -> bool:
    """Whether `source` can produce waveform captures according to its model's description and its interface."""
    description = get_model(getattr(source, "model", ""))
    if description is not None and not description.captures:
        return False
    return callable(getattr(source, "capture", None))


def _trigger_payload(hits: list[dict]) -> dict:
    """Summarize one or more firing trigger rules for a correlated waveform event."""
    first = hits[0]
    payload: dict[str, object] = {
        "reading": first["reading"],
        "value": first["value"],
        "rule": first["rule"],
        "label": first["label"],
    }
    if len(hits) > 1:
        payload["rules"] = [hit["rule"] for hit in hits]
    return payload


def header_units(definition: LogDefinition, sources: Mapping[str, Source]) -> dict[str, dict[str, str | None]]:
    """What to label a log's columns with, read from each source's own table.

    This is the metadata a `CsvLogWriter` needs at construction, before any instrument has been held:
    `units()` answers from the model's readings table with no traffic at all, so asking it outside a hold
    queues for nothing - and it is asked once here rather than by the writer as well (ruling L5)."""
    readings: dict[str, list[str]] = {}
    for ref in definition.readings:
        readings.setdefault(ref.instrument, []).append(ref.reading)
    prepared: dict[str, dict[str, str | None]] = {}
    for instrument, names in readings.items():
        source = sources.get(instrument)
        if source is not None:
            prepared[instrument] = dict(source.units(names))
    return prepared


def with_the_names_known(definition: LogDefinition, sources: Mapping[str, Source]) -> LogDefinition:
    """The definition with the numbers for the names that its triggers wait for, from the boards that were just opened. Call it
    before there is a file: it raises ValueError for a trigger that cannot be (`LogDefinition.with_places`)."""
    places = {ref: source.places(ref.reading) for ref in definition.readings
              if isinstance(source := sources.get(ref.instrument), IoSource)}
    return definition.with_places(places)


class LogRunner:
    """One log's loop: the cadence, one bounded hold per instrument per row, a Stop from any thread."""

    def __init__(self, definition: LogDefinition, sources: dict[str, Source], writer: CsvLogWriter, *,
                 capture_sources: Mapping[str, Source] | None = None,
                 save_capture: WaveformSaver | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = pc_now,
                 on_row: Callable[[dict], None] | None = None,
                 on_notice: Callable[[str, dict], None] | None = None):
        """`sources` is keyed by the instrument id the definition's readings name. `capture_sources`
        provides extra capturable instruments (such as an oscilloscope) that are not logged in the CSV
        columns but can be triggered by `definition.triggers`. `save_capture` saves one waveform -
        capture, settings, instrument id, row - and returns the file it wrote, or a `Waveform` saying
        what went wrong with the metadata beside it; it is called with every hold released.
        `on_row(row)` and `on_notice(kind, event)` report what the last commit published.

        The writer is given this run's `clock`, so its once-a-second sidecar throttle follows the same
        time the rows do (ruling L6); the runner itself never forces a rewrite."""
        self.definition = definition
        self.sources = dict(sources)
        self.capture_sources: dict[str, Source] = dict(capture_sources) if capture_sources is not None else {}
        self.writer = writer
        self.save_capture = save_capture
        self.clock = clock
        self.now = now
        self.on_row = on_row
        self.on_notice = on_notice
        self.stop_event = threading.Event()
        self.row_wait_s = min(MAX_ROW_WAIT_S, definition.interval_s / 4)
        self.writer.clock = clock
        self._saver_takes_trigger = _saver_accepts_trigger(save_capture)
        self._last_trigger_row: dict[int, int] = {}
        self._is_so: set[int] = set()                    # the "is" rules whose value was there last: they fire when it appears
        # what each instrument last said, and whether the sidecar has it yet
        self._settings: dict[str, dict[str, str]] = {}
        self._described: set[str] = set()
        # an instrument whose connection to the service died: instrument -> what it said. The log cannot
        # reach it again (ruling L11: a log does not pick the service back up by itself), so this ends the
        # run after the row that lost it.
        self._lost: dict[str, str] = {}
        # ... and which of those lost it because another program took the instrument over (ruling F-b): the
        # client latches `Preempted` and re-raises it on every later request, so this connection is finished
        # the same way a dropped socket is, but the ending says it was taken over, with the reason it gave.
        self._taken_over: set[str] = set()
        # ... and which of those the journal has already been told about
        self._lost_noticed: set[str] = set()
        self._sidecar_late = False                       # the sidecar could not be updated, and that was said
        # the events staged for the row being built, and the identity/settings its commit may publish
        self._events: list[tuple[str, dict]] = []
        self._metadata: list[tuple[str, object, dict[str, str]]] = []
        # the source and unit each display slot last reported, by instrument and reading: a slot the log has
        # not seen yet, or one that moved, gets a `slot_source` journal line (I5).
        self._slot_sources: dict[str, dict[str, tuple[str, str | None]]] = {}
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
        reason, failure, reraise = "stopped", None, False
        try:
            try:
                if not self.stop_event.is_set():
                    self._startup()
                if self._lost:
                    # the connection went before or during startup: no later row of this run can reach the
                    # service again (ruling L11), so this is the log's ending whatever else is happening -
                    # a Stop that arrives at the same moment is a coincidence, not a reason, and an ending
                    # the run reached by reaching nothing would be the run's own.
                    reason = self._lost_ending()
                elif not self.stop_event.is_set():
                    reason = self._rows()
            except KeyboardInterrupt as e:            # Ctrl-C: the log is closed, and the signal travels
                reason, failure, reraise = "interrupted", e, True
            except LogWriteError as e:                # a failed write is the run's ending, in words
                reason, failure = f"write error: {e}", e
            except BaseException as e:                # a clock or callback that broke: close, then let go
                reason, failure, reraise = "failed", e, True
            finally:
                reason = self._finalize(reason, failure)
            if reraise:
                raise failure
            return reason
        finally:
            self._events.clear()
            self._metadata.clear()

    def _finalize(self, reason: str, failure: BaseException | None) -> str:
        """Close the log, exactly once, whatever is ending the run.

        `close` is told what is already ending it, so if the last sidecar write fails as well the caller
        still sees the first failure and the previous sidecar stays on disk. When nothing else failed, a
        failed final write is reported the way every other write failure is: as the reason."""
        try:
            self.writer.close(reason, failure)
        except BaseException as e:                    # the last write, or the failure handed back to us
            if failure is not None:
                log.warning("log: closing %s failed as well: %s", self.writer.csv_path, e)
            elif isinstance(e, LogWriteError):
                reason = f"write error: {e}"
                log.warning("log: the last sidecar write failed: %s", e)
            else:
                raise
        return reason

    def _rows(self) -> str:
        """The row loop: the cadence, and why it ended."""
        interval_s = self.definition.interval_s
        max_rows = self.definition.max_rows
        first = due = self.clock()                    # row 0 starts at once; `elapsed_s` counts from here
        deadline = (None if self.definition.duration_s is None
                    else first + self.definition.duration_s)
        rows = 0
        while True:
            if self.stop_event.is_set():
                return "stopped"
            if max_rows is not None and rows >= max_rows:
                return "rows"
            if deadline is not None and due >= deadline:
                return "duration"                     # a row never starts after the deadline
            wait_s = due - self.clock()
            if wait_s > 0 and self.stop_event.wait(wait_s):
                return "stopped"
            if self.stop_event.is_set():              # the wait is over, but the answer is already no
                return "stopped"
            started_at, when = self.clock(), self.now()   # both before the instruments are asked, who can take seconds
            if deadline is not None and started_at >= deadline:
                return "duration"
            late_s = started_at - due
            if late_s > interval_s / 2:               # late: one note, and the cadence starts from here
                self._stage("delay", {"row": rows, "late_s": late_s})
                due = started_at + interval_s
            else:
                due = due + interval_s

            values = self._read_row(rows)
            fired_indices, triggered_captures = self._evaluate_triggers(rows, values)
            row_info = {"row": rows, "time": when.isoformat(timespec="milliseconds"),
                        "elapsed_s": started_at - first, "values": values, "events": list(self._events)}
            rows = self.writer.commit_row(when, started_at - first, values)
            for idx in fired_indices:
                self._last_trigger_row[idx] = rows - 1
            events, self._events = self._events, []
            self._publish_metadata()                  # what this row learned, now that it is committed
            if self.on_row is not None:
                self.on_row(row_info)
            self._deliver(events)
            # the periodic sidecar rewrite comes last: whoever is watching this run hears a committed row
            # before anything that can go wrong writing the sidecar
            self._update_sidecar(rows - 1)
            self._note_gone_sessions()              # giving this row's hold back can be where it went
            if self._lost:
                # an instrument whose connection to the service went: its row is in the files, and this is
                # where the log ends. Asking the service again is the person's to decide, not the run's.
                return self._lost_ending()
            self._save_waveforms(rows - 1, rows, triggered_captures)
            self._note_gone_sessions()              # ... or the waveform this row was due for
            if self._lost:
                return self._lost_ending()

    def _update_sidecar(self, row: int) -> None:
        """The periodic rewrite. Something else can hold the file (a backup, an antivirus scan, the Library);
        the rows are in the CSV and the journal, so the log goes on, says so once, and tries again later."""
        try:
            self.writer.write_sidecar()
        except LogWriteError as e:
            log.warning("log: %s", e)
            if not self._sidecar_late:
                self._sidecar_late = True
                self._notice("error", {"row": row, "reason": f"{e}; the rows are safe, and it is tried again"})
        else:
            self._sidecar_late = False

    # ---- a connection that is not coming back -----------------------------------------------------------------

    def _note_gone_sessions(self) -> None:
        """What the hold that just unwound learned about the connections it works through.

        A row can be answered and its connection still be finished: the reply to giving the hold back never
        came, or the service did not finish an operation it had started and the client had to drop the
        socket to stay in step with it. The same is true of the startup hold, which raises nothing at all
        when its release goes unanswered. Nothing in this run can ask the service again (ruling L11), so the
        log ends on the row that found it - or before its first row, when startup found it - rather than
        waiting for the next cadence to trip over the closed socket, or reaching its row limit first and
        calling that a finished log."""
        instruments = (*self._columns, *(inst for inst in self.capture_sources if inst not in self._columns))
        for instrument in instruments:
            if instrument in self._lost:
                continue
            source = self.sources.get(instrument) or self.capture_sources.get(instrument)
            # a take-over the hold's release swallowed is latched on the connection (ruling F-b)
            taken = getattr(source, "taken_over", None)
            if taken:
                self._lost[instrument] = str(taken)
                self._taken_over.add(instrument)
                continue
            why = getattr(source, "lost", None)
            if why:
                self._lost[instrument] = str(why)

    def _lost_note(self) -> None:
        """One journal line per instrument whose connection went, whichever boundary found it gone: the log
        says which instrument it lost and that it cannot reach it again."""
        for instrument, why in self._lost.items():
            if instrument in self._lost_noticed:
                continue
            self._lost_noticed.add(instrument)
            self._notice("error", {"row": None, "instrument": instrument,
                                   "reason": f"{why}; the log cannot reach it again"})

    def _lost_ending(self) -> str:
        """The ending of a run whose service went, in the words the sidecar, the CLI and the Library all carry.

        A connection that was taken over ends the run the same way a dropped one does - nothing later can ask
        it again - but names the take-over and the reason the client latched, because that is what happened."""
        self._lost_note()
        instrument = next(iter(self._lost))
        if instrument in self._taken_over:
            return f"failed: {instrument} was taken over: {self._lost[instrument]}"
        return f"failed: lost connection to {instrument}"

    # ---- what the instruments say once ----------------------------------------------------------------------

    def _startup(self) -> None:
        """Who each instrument is and what it starts with, asked under that instrument's own hold.

        An instrument that is not there now is not an error: the sidecar says so and it is described on
        its first good row instead. What startup *did* learn is the log's record of how the run began, so
        it goes to the writer at once: a run that never reaches a row still says what the instruments were.

        One instrument not answering and the connection this log works through going are not the same thing:
        the first is that instrument's blank cells, the second ends the run (ruling L11). The second is not
        always something this method raised: the reply to giving the hold back can be what went, and a meter
        operation that ran out its budget drops the socket while handing the caller an instrument's timeout.
        So every way out of an instrument's hold ends by asking that instrument's transport what it recorded,
        before another instrument is held or a row is written - the run cannot ask the service again. What the
        instrument itself said is only worth a line of its own when the connection it works through did not
        go: the loss says the same thing, and says what follows from it."""
        for instrument in self._columns:
            if self.stop_event.is_set():              # a Stop is never followed by another instrument's work
                return
            why = self._startup_one(instrument)
            self._note_gone_sessions()                # what this hold learned about the connection
            if self._lost:
                self._lost_note()                     # the journal says which instrument it lost, at once
                return
            if why is not None:
                self._notice("error", {"row": None, "instrument": instrument, "reason": why})

    def _startup_one(self, instrument: str) -> str | None:
        """One instrument's startup hold: its identity and its starting settings, kept as the log's record.
        Returns why it was not there, or None when it answered."""
        source = self.sources.get(instrument)
        if source is None:
            return "this instrument is not in the run"
        try:
            with source.hold(self.row_wait_s):
                if self.stop_event.is_set():
                    return None
                identity = source.identity()
                if self.stop_event.is_set():
                    return None
                snapshot = source.snapshot()
        except Exception as e:                        # noqa: BLE001 - a missing instrument starts out blank
            log.info("log: %s was not there at startup: %s", instrument, e)
            if isinstance(e, ServiceGone):
                self._lost[instrument] = _why(e)      # the service, not the instrument: this run is over
                return None
            if isinstance(e, Preempted):
                self._lost[instrument] = _why(e)      # taken over: the client re-raises it forever (F-b)
                self._taken_over.add(instrument)
                return None
            return _why(e)
        self._describe(instrument, snapshot)
        self._record_metadata(instrument, identity, snapshot)
        return None

    def _describe(self, instrument: str, snapshot: dict[str, str]) -> None:
        """What this instrument's settings were, as the baseline the next look at it is compared against."""
        self._described.add(instrument)
        self._settings[instrument] = dict(snapshot)

    def _record_metadata(self, instrument: str, identity: object, snapshot: dict[str, str]) -> None:
        """Tell the writer who this instrument is and how it started, so the sidecar can say so too."""
        self.writer.set_identity(instrument, "" if identity is None else str(identity))
        self.writer.set_snapshot(instrument, dict(snapshot))

    def _publish_metadata(self) -> None:
        """Hand the writer what a committed row learned about an instrument startup had not reached.

        Nothing is written here for a row that has not been committed: an instrument that reached its hold
        but whose row then failed or was interrupted has never been seen by the log, and its words are not
        the log's."""
        pending, self._metadata = self._metadata, []
        for instrument, identity, snapshot in pending:
            self._record_metadata(instrument, identity, snapshot)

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
                    snapshot = source.snapshot()
                    # the first row that reaches an instrument describes it; a later one compares instead
                    describing = instrument not in self._described
                    identity = source.identity() if describing else None
                    previous = dict(self._settings.get(instrument, {}))
                    changed = [] if describing else _changed_keys(previous, snapshot)
                    readings = source.read([ref.reading for ref in refs])
                    # what each slot showed in the acquisition just read, if this source reports that (a Series
                    # II does; a 123 and the Hantek do not). Read under the same hold, so it belongs to this row.
                    report = getattr(source, "slot_sources", None)
                    slots = report() if report is not None else None
            except Exception as e:                    # noqa: BLE001 - one instrument's turn never stops the row
                self._stage_unavailable(row, refs, _why(e))
                if isinstance(e, ServiceGone):
                    # the service this log works through is gone, not the instrument: no later row of this
                    # run can reach it, and blanking its cells to the end of the log would say otherwise
                    self._lost[instrument] = _why(e)
                elif isinstance(e, Preempted):
                    # taken over: the client latches it and re-raises on every later request, so this run can
                    # never read this instrument again (ruling F-b, L11 extended). Its row is blank, and the
                    # run ends after it, naming the take-over.
                    self._lost[instrument] = _why(e)
                    self._taken_over.add(instrument)
                continue
            # the read worked, so this attempt is the one that may describe the instrument and move its
            # settings on; a row that fails earlier leaves neither in the log
            if changed:
                self._stage("settings_change", {"row": row, "instrument": instrument,
                                                "before": {key: previous.get(key) for key in changed},
                                                "after": {key: snapshot.get(key) for key in changed}})
            if slots:
                self._stage_slot_sources(row, instrument, slots)
            if describing:
                self._describe(instrument, snapshot)
                # an instrument startup never reached is described by this row, so its identity and
                # starting settings wait for the row to be committed
                self._metadata.append((instrument, identity, dict(snapshot)))
            else:
                self._settings[instrument] = dict(snapshot)
            for ref in refs:
                value, reason = readings.get(ref.reading, (None, "the instrument did not answer for it"))
                if value is not None and not math.isfinite(value):
                    value, reason = None, f"the instrument answered {value}, which is no number"
                if value is None:
                    self._stage("error", {"row": row, "reading": ref.column,
                                          "reason": reason or "no reading"})
                elif reason:
                    # the instrument answered this cell and said something about the answer with it - a Fluke
                    # whose display is held may be answering a frozen value. The number is in the row; what the
                    # instrument said about it belongs in the journal and the sidecar beside it, the same way a
                    # missing value's reason is recorded.
                    self._stage("error", {"row": row, "reading": ref.column, "reason": reason})
                values[ref] = value
        return values

    def _stage_unavailable(self, row: int, refs: list[ReadingRef], reason: str) -> None:
        """One instrument had no turn in this row: an empty cell and a reason for each of its readings."""
        for ref in refs:
            self._stage("error", {"row": row, "reading": ref.column, "reason": reason})

    def _stage_slot_sources(self, row: int, instrument: str,
                            slots: Mapping[str, tuple[str, str | None]]) -> None:
        """Journal each display slot's reported input and unit (I5): on the first row it is read, and again
        whenever either changes. A slot that reads the same as the row before it adds nothing."""
        seen = self._slot_sources.setdefault(instrument, {})
        for reading, source_unit in slots.items():
            if seen.get(reading) == source_unit:
                continue
            seen[reading] = source_unit
            source, unit = source_unit
            self._stage("slot_source", {"row": row, "instrument": instrument, "reading": reading,
                                        "source": source, "unit": unit})

    # ---- correlation triggers & waveforms -------------------------------------------------------------------

    def _resolve_capture_instrument(self, preferred: str | None) -> str | None:
        """Pick which instrument should handle a triggered waveform capture."""
        if preferred is not None:
            return preferred
        for pool in (self.capture_sources, self.sources):
            hantek = pool.get("hantek")
            if hantek is not None and _source_is_capturable(hantek):
                return "hantek"
        for instrument, source in self.capture_sources.items():
            if _source_is_capturable(source):
                return instrument
        for instrument in self._columns:
            source = self.sources.get(instrument)
            if source is not None and _source_is_capturable(source):
                return instrument
        for instrument, source in self.sources.items():
            if _source_is_capturable(source):
                return instrument
        return None

    def _evaluate_triggers(self, row: int,
                           values: Mapping[ReadingRef, float | None]) -> tuple[list[int], dict[str, list[dict]]]:
        """Evaluate every `TriggerRule` against `values`, staging bookmarks and queueing correlated captures."""
        if not self.definition.triggers:
            return [], {}
        fired_indices: list[int] = []
        captures: dict[str, list[dict]] = {}
        for idx, rule in enumerate(self.definition.triggers):
            if rule.op == "is" and not self._appears(idx, rule, values.get(rule.reading)):
                continue
            last = self._last_trigger_row.get(idx)
            if last is not None and (row - last) <= rule.cooldown_rows:
                self._is_so.discard(idx)          # it counts as new if it is still there after the cooldown
                continue
            val = values.get(rule.reading)
            if not rule.matches(val):
                continue
            fired_indices.append(idx)
            wants_capture = rule.action in ("capture", "both")
            target = self._resolve_capture_instrument(rule.capture_instrument) if wants_capture else None
            if rule.action in ("bookmark", "both"):
                event: dict[str, object] = {
                    "row": row,
                    "reading": str(rule.reading),
                    "value": val,
                    "rule": rule.describe(),
                    "label": rule.label,
                    "action": rule.action,
                }
                if rule.action == "both" and target is not None and self.save_capture is not None:
                    event["triggered_capture"] = target
                self._stage("bookmark", event)
            if wants_capture:
                hit = {
                    "reading": str(rule.reading),
                    "value": val,
                    "rule": rule.describe(),
                    "label": rule.label,
                }
                captures.setdefault(target if target is not None else "", []).append(hit)
        return fired_indices, captures

    def _appears(self, idx: int, rule: TriggerRule, value: float | None) -> bool:
        """Whether a named value is there that was not there before. An empty cell says nothing about that."""
        before = idx in self._is_so
        if value is not None:
            (self._is_so.add if rule.matches(value) else self._is_so.discard)(idx)
        return not before and idx in self._is_so

    def _save_waveforms(self, row: int, committed: int,
                        triggered_captures: Mapping[str, list[dict]] | None = None) -> None:
        """Every `waveform_every` committed rows and on any triggered correlated capture: the capture under
        the instrument's hold, the file written outside every hold (writing while holding an instrument would
        keep it from everyone else). A failure is a note, never a stop, and so is a waveform the saver kept
        without its metadata: the warning is journaled beside it."""
        if self.save_capture is None or self.stop_event.is_set():
            return
        every = self.definition.waveform_every
        periodic_instrument: str | None = None
        if every is not None and committed % every == 0:
            # the first column instrument that can capture a waveform at all: an LCR meter column first in
            # the run would otherwise turn every scheduled waveform into an error note (review finding 12)
            for instrument in self._columns:
                source = self.sources.get(instrument)
                if source is not None and _source_is_capturable(source):
                    periodic_instrument = instrument
                    break

        triggered = dict(triggered_captures or {})
        tasks: list[tuple[str, dict | None]] = []
        if periodic_instrument is not None:
            hits = triggered.pop(periodic_instrument, None)
            tasks.append((periodic_instrument, _trigger_payload(hits) if hits else None))
        for instrument, hits in triggered.items():
            tasks.append((instrument, _trigger_payload(hits)))

        for instrument, trigger_info in tasks:
            if self.stop_event.is_set() or self._lost:
                return
            self._capture_one(row, instrument, trigger_info)

    def _capture_one(self, row: int, instrument: str, trigger_info: dict | None) -> None:
        """Capture and save one waveform for `instrument`, releasing the hold before calling `save_capture`."""
        source = (self.sources.get(instrument) or self.capture_sources.get(instrument)) if instrument else None
        if source is None:
            reason = "no capturable instrument available" if not instrument else "this instrument is not in the run"
            self._notice("error", {"row": row, "instrument": instrument or None, "reason": reason})
            return
        try:
            with source.hold(self.row_wait_s):
                # Stop may have arrived while this hold was being waited for: a hold granted to a run
                # that has ended is released, not used
                if self.stop_event.is_set():
                    return
                capture, settings = source.capture()
        except Exception as e:                    # noqa: BLE001 - a missed waveform says so and moves on
            self._notice("error", {"row": row, "instrument": instrument, "reason": _why(e)})
            if isinstance(e, ServiceGone):
                # one waveform lost is this row's; the connection going is the log's, and a scheduled
                # capture is as good a place as any to find out: nothing else in this row asked for it
                self._lost[instrument] = _why(e)
            elif isinstance(e, Preempted):
                # taken over for good: no later row or waveform can reach it (ruling F-b)
                self._lost[instrument] = _why(e)
                self._taken_over.add(instrument)
            return
        try:
            if trigger_info is not None and self._saver_takes_trigger:
                saved = self.save_capture(capture, settings, instrument, row, trigger=trigger_info)
            else:
                saved = self.save_capture(capture, settings, instrument, row)
        except Exception as e:                    # noqa: BLE001 - saving the file is the caller's to fail
            self._notice("error", {"row": row, "instrument": instrument, "reason": _why(e)})
            return
        waveform = saved if isinstance(saved, Waveform) else Waveform("" if saved is None else saved)
        npz = waveform.path.name if isinstance(waveform.path, Path) else str(waveform.path)
        event: dict[str, object] = {"row": row, "instrument": instrument, "npz": npz}
        if trigger_info is not None:
            event["trigger"] = trigger_info
        self._notice("waveform", event)
        if waveform.warning:
            # beside the waveform it belongs to: the capture is on disk, and what it is missing has to be
            # in the log next to it, not only in a message somebody was shown while it ran
            self._notice("warning", {"row": row, "instrument": instrument, "npz": npz,
                                     "reason": waveform.warning})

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
