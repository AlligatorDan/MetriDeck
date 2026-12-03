"""A TrendPlot recording saved as a log: a wide CSV, a sidecar, a journal, and the meter clock said honestly.

The meter keeps its own TrendPlot per input, and each input has its own step and its own first-pair time, so
a download of A and B is two grids. The CSV has one row per distinct sample time across them; a channel with
no sample at that time leaves its cells empty, as does a pair the meter has no value for.

Times are the meter's own unless its clock agrees with this computer's to within a minute, and then they are
moved onto this computer's clock. The sidecar always says which of the two a row is (`time_source`), how far
apart the clocks were (`meter_minus_pc_s`), and each channel's own `meter_start` and `step_s`, so a reader can
redo the arithmetic. A record whose stamp the meter could not read has no clock reference at all: its rows come
after the timed ones, timed from their own first sample with the time column left empty, and the sidecar marks
that channel `"times": "relative"`.

One `meter.hold()` covers the whole download - both records, the statistics, the meter's clock and this
computer's clock read right after it - so no other program's command comes between them. The clock is read
**last**, so the clock reference is never older than any statistic: a TrendPlot that ran across midnight, or a
download that did, is put in time the way it happened, with each statistic's raw seconds since midnight kept
beside the date the meter's clock gave.

The rows are the trend's own (min and max per input, each with its unit), not a log definition's readings, so
this writes its own CSV; what it shares with the rest of logging is how a log is named (`reserve_stem`), the
atomic sidecar write, the journal line shape (`event_line`), the sidecar's envelope (`definition`, `counts`,
`recent` - `definition` is null because a download asked for no readings list) and the three files every log
has (ruling L8): a trend log's journal holds what the download had to say, today only that its times are the
meter's."""
from __future__ import annotations

import contextlib
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from ..instruments.fluke.f123 import Fluke123, TrendRecord
from .writer import COUNT_KEYS, RECENT_LIMIT, LogWriteError, event_line, reserve_stem, write_json_atomic

_INSTRUMENT = "fluke123"                  # the id a lone Fluke 123's log columns are named by
_MODEL = "fluke123"                       # what the instrument list calls this model, whichever meter it was
_SYNC_TOLERANCE_S = 60.0                  # further off than this and the meter's times are kept as they are
_STAT_ITEMS = ("max", "avg", "min")       # each with its `<item>_time`: seconds since midnight on the meter


def _counts(said: list[tuple[str, dict]]) -> dict:
    """The sidecar's `counts`, in the keys every log's sidecar uses: what a download can have to count is what
    its journal recorded, and today that is nothing (a clock that disagrees is a notice, which is not counted)."""
    counts = {key: 0 for key in COUNT_KEYS.values()}
    for kind, _event in said:
        key = COUNT_KEYS.get(kind)
        if key is not None:
            counts[key] += 1
    return counts


def _recent(said: list[tuple[str, dict]]) -> dict:
    """The sidecar's `recent` tail: the same events the journal holds, oldest first, bounded the way a live
    log's is. The journal is the complete history; the sidecar is what a reader wants without opening it."""
    tail: dict[str, list[dict]] = {}
    for kind, event in said:
        tail.setdefault(kind, []).append(dict(event))
    return {kind: events[-RECENT_LIMIT:] for kind, events in tail.items()}


def _naive(when: datetime) -> datetime:
    """The same wall clock without a timezone: the meter's clock is naive local time, so the difference between
    the two clocks, and everything derived from it, is kept the same way."""
    return when.astimezone().replace(tzinfo=None) if when.tzinfo is not None else when


def _iso(when: datetime) -> str:
    """An instant as the CSV writes it: ISO 8601 carrying this machine's UTC offset."""
    return when.astimezone().isoformat(timespec="milliseconds") if when.tzinfo is None \
        else when.isoformat(timespec="milliseconds")


def _cell(value: float | None) -> str:
    """A sample as a CSV cell: empty where the meter has no value (it NaNs the pairs it never filled)."""
    if value is None:
        return ""
    number = float(value)
    return "" if math.isnan(number) else repr(number)


def _duration(seconds: float) -> str:
    """1234 s as "20 min 34 s", and 10 days as "10 d 0 h 0 min 0 s": how far off the meter's clock is, in
    words long enough for a meter whose clock was never set."""
    days, rest = divmod(abs(int(round(seconds))), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = [f"{days} d"] if days else []
    parts += [f"{hours} h"] if hours or days else []
    parts += [f"{minutes} min"] if minutes or hours or days else []
    parts.append(f"{seconds} s")
    return " ".join(parts)


def _channels(channels: str) -> tuple[str, ...]:
    if not isinstance(channels, str) or channels.upper() not in ("A", "B", "AB"):
        raise ValueError(f'channels must be "A", "B" or "AB", not {channels!r}')
    return tuple(channels.upper())


def _stat_names(channels: tuple[str, ...]) -> list[str]:
    """The statistics of the inputs being downloaded: `A.max` and the moment it happened, `A.max_time`."""
    return [f"{channel}.{item}" + suffix for channel in channels for item in _STAT_ITEMS
            for suffix in ("", "_time")]


def _download(meter: Fluke123, channels: tuple[str, ...], pc_now: Callable[[], datetime]):
    """The records, the statistics, the clock and what the meter says it is, under one hold, in the order
    that keeps the clock reference from being older than anything it puts in time: the identity, the records,
    the statistics, the meter's clock, this computer's.

    `pc_now` runs inside the hold, straight after the meter's clock: the pair that decides whether the whole
    log's times can be moved is read with the meter already held, so nothing the meter did in between can
    make the two clocks look further (or nearer) apart than they were.

    The identity is asked here rather than where the sidecar wants it because a client of the service asks
    only when something asks it, and that is after the download: by then the meter has been handed back,
    another program may hold it for a minute, and the log's files are already begun."""
    with meter.hold():
        identity = str(getattr(meter, "identity", ""))
        records: dict[str, TrendRecord] = {channel: meter.trend(channel) for channel in channels}
        statistics = meter.readings(_stat_names(channels))
        meter_now = meter.clock()
        pc_at_clock = _naive(pc_now())
    return records, statistics, meter_now, pc_at_clock, identity


def _row_groups(records: dict[str, TrendRecord], channels: tuple[str, ...]) -> list[tuple[bool, list[str]]]:
    """The grids the rows are built on, in the order they are written, each as `(dated, channels)`.

    The channels that have a clock reference share one grid, because their samples can be placed on one
    timeline. A channel with no clock reference cannot be placed on it, nor on another channel's: two records
    whose first-pair times the meter would not say are not known to have been sampled at the same instants,
    so each gets its own group, timed from its own first pair."""
    timed = [channel for channel in channels if records[channel].meter_start is not None]
    groups: list[tuple[bool, list[str]]] = [(True, timed)] if timed else []
    return groups + [(False, [channel]) for channel in channels if records[channel].meter_start is None]


def _row_lines(records: dict[str, TrendRecord], channels: tuple[str, ...], shift: timedelta,
               synced: bool) -> list[str]:
    """One line per distinct sample time, oldest first.

    Within a group (`_row_groups`) a channel's sample is its own first pair plus `pair x step`, and two
    channels share a row when their samples land on the same instant. Only the first group has a time: the
    rows of a channel with no clock reference leave the time column empty and count `elapsed_s` from their own
    first sample."""
    groups = _row_groups(records, channels)
    timed = [channel for channel in channels if records[channel].meter_start is not None]
    origin = min(records[channel].meter_start for channel in timed) if timed else None

    rows: dict[tuple[int, int], list] = {}
    for group, (dated, group_channels) in enumerate(groups):
        for channel in group_channels:
            record = records[channel]
            for pair, (low, high) in enumerate(zip(record.minimum, record.maximum)):
                offset = timedelta(seconds=pair * record.step_s)
                if dated:
                    meter_when = record.meter_start + offset
                    elapsed = (offset + (record.meter_start - origin)).total_seconds()
                else:
                    meter_when, elapsed = None, offset.total_seconds()
                row = rows.setdefault((group, round(elapsed * 1e6)), [elapsed, meter_when, {}])
                row[2][channel] = (low, high)

    lines = []
    for (_, _), (elapsed, meter_when, cells) in sorted(rows.items()):
        when = None if meter_when is None else (meter_when - shift if synced else meter_when)
        cells_in_order = [value for channel in channels for value in cells.get(channel, (None, None))]
        lines.append(",".join(["" if when is None else _iso(when), repr(float(elapsed)),
                               *(_cell(value) for value in cells_in_order)]) + "\n")
    return lines


def _stat_block(statistics: dict[str, float | None], records: dict[str, TrendRecord], meter_now: datetime,
                shift: timedelta, synced: bool) -> dict[str, dict]:
    """The meter's statistics as instants. The meter gives only seconds since midnight, so the date comes from
    the clock read: an event counted later in the day than that read's own time of day happened before the
    midnight it has already passed."""
    seconds_of_day = meter_now.hour * 3600 + meter_now.minute * 60 + meter_now.second
    midnight = meter_now - timedelta(seconds=seconds_of_day)
    out: dict[str, dict] = {}
    for channel in records:
        entry: dict[str, dict] = {}
        for item in _STAT_ITEMS:
            raw = statistics.get(f"{channel}.{item}_time")
            when = None
            if raw is not None:
                when = midnight + timedelta(seconds=float(raw))
                if float(raw) > seconds_of_day:
                    when -= timedelta(days=1)
                if synced:
                    when -= shift
            entry[item] = {"value": statistics.get(f"{channel}.{item}"),
                           "meter_seconds_since_midnight": None if raw is None else float(raw),
                           "time": None if when is None else _iso(when)}
        out[channel] = entry
    return out


def _write_line(file, text: str) -> None:
    """A whole line to an unbuffered binary file: a raw write can stop short, so keep going and say when the
    rest will not fit."""
    data = text.encode("utf-8")
    left = memoryview(data)
    while left:
        written = file.write(left)
        if not written:
            raise OSError(f"the disk took no more bytes: {len(data) - len(left)} of {len(data)}")
        left = left[written:]


def _take_back(created: list[Path]) -> None:
    """A download that did not finish leaves no log behind, and takes back only what this call made:
    `reserve_stem` granted this stem because none of the three files existed, so any of them that the folder
    holds afterwards is ours - a sidecar published a moment before an interrupt included. Every handle this
    call opened is closed before this runs, because Windows will not delete a file it still has open. A file
    that will not go is not worth a second error: the one that stopped the download is the one worth
    reporting."""
    for path in reversed(created):                   # the sidecar and journal before the CSV they are named with
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def save_trend_log(meter: Fluke123, channels: str, folder: Path, *, instrument: str = _INSTRUMENT,
                   name: str = "TrendPlot",
                   pc_now: Callable[[], datetime] = datetime.now,
                   on_notice: Callable[[str], None] | None = None) -> Path:
    """Download the TrendPlot of `"A"`, `"B"` or `"AB"` and save it as a log in `folder`; returns the CSV's
    path, with the sidecar and the journal beside it under the same stem.

    `instrument` is the id this recording is filed under. The instrument list can hold two Fluke 123s
    (`fluke123` and `fluke123-2`), and a log whose columns name the wrong one can no longer be traced back to
    the meter it was taken off; its model stays `fluke123` whichever of them it was.

    `pc_now` is this computer's clock, read straight after the meter's so the two can be compared. `on_notice`
    is called with what the caller should tell the person using it: today only that the meter's clock is too
    far from this computer's for its times to be moved onto ours. The same words go in the log's journal, which
    is how a log written by a program with nobody watching keeps its history (ruling L8), and in the sidecar's
    `recent` tail: one envelope for every log in the folder, whatever wrote it.

    Writing the three files is one boundary: a failure or a Ctrl-C part-way through closes every handle it
    opened, takes back what this call created and re-raises the failure that started it - a close that fails
    afterwards is not allowed to replace that one - so a half log is never left in the log folder for the
    Library to list."""
    wanted = _channels(channels)
    started = _naive(pc_now())
    records, statistics, meter_now, pc_at_clock, identity = _download(meter, wanted, pc_now)

    meter_minus_pc_s = (meter_now - pc_at_clock).total_seconds()
    synced = abs(meter_minus_pc_s) <= _SYNC_TOLERANCE_S
    shift = timedelta(seconds=meter_minus_pc_s)
    notice = None if synced else f"the meter clock is off by {_duration(meter_minus_pc_s)}; times are the meter's"

    header = ["time", "elapsed_s"]
    for channel in wanted:
        unit = records[channel].unit
        header += [f"{instrument}.{channel}.min [{unit}]", f"{instrument}.{channel}.max [{unit}]"]
    lines = _row_lines(records, wanted, shift, synced)

    folder = Path(folder)
    stem, csv_file = reserve_stem(folder, started, name)      # this call created the CSV, and holds it open
    csv_path = folder / f"{stem}.csv"
    journal_path = folder / f"{stem}.events.jsonl"
    sidecar_path = folder / f"{stem}.json"
    created = [csv_path]
    journal_file = None
    failed: BaseException | None = None               # what went wrong before the files were closed
    said: list[tuple[str, dict]] = []                 # what the journal holds, which the sidecar repeats
    try:
        try:
            journal_file = open(journal_path, "xb", buffering=0)
            created.append(journal_path)              # a log's journal, empty when there is nothing to say
            if notice is not None:
                event = {"instrument": instrument, "reason": notice}
                said.append(("notice", event))
                _write_line(journal_file, event_line("notice", event))
            journal_file.flush()
            _write_line(csv_file, ",".join(header) + "\n")
            for line in lines:
                _write_line(csv_file, line)
            csv_file.flush()
        except BaseException as e:                    # a Ctrl-C or a full disk: known before the closes run
            failed = e
            raise
        finally:
            # both files are closed before anything is deleted: Windows will not remove a file it has open, and
            # each close is attempted even if an earlier one failed. A close that fails while the download is
            # already failing is noise - the first failure is what the caller hears, unchanged. A close that
            # fails on its own is the failure, and is reported like any other write failure. That holds for a
            # Ctrl-C during a close as well: the other file is still closed before it is let through.
            close_failure: BaseException | None = None
            for file in (journal_file, csv_file):
                if file is None:
                    continue
                try:
                    file.close()
                except BaseException as e:
                    if close_failure is None:
                        close_failure = e
            if failed is None and close_failure is not None:
                raise close_failure
        meta = {"format": 1, "kind": "trendplot", "name": name,
                "definition": None,               # a download asks for no readings list: the recording is it
                "started": started.isoformat(), "stopped": _naive(pc_now()).isoformat(),
                "stop_reason": "downloaded", "rows": len(lines),
                "counts": _counts(said), "recent": _recent(said),
                "instruments": {instrument: {"model": _MODEL,
                                             "identity": identity,
                                             "settings_at_start": {}}},
                "channels": {channel: {"unit": records[channel].unit, "step_s": records[channel].step_s,
                                       "pairs": len(records[channel].minimum),
                                       "meter_start": None if records[channel].meter_start is None
                                       else records[channel].meter_start.isoformat(),
                                       "meter_stamp": None if records[channel].meter_stamp is None
                                       else records[channel].meter_stamp.isoformat(),
                                       **({} if records[channel].meter_start is not None else {"times": "relative"})}
                             for channel in wanted},
                "time_source": "pc" if synced else "meter",
                "meter_minus_pc_s": meter_minus_pc_s,
                "meter_clock": meter_now.isoformat(),
                "stats": _stat_block(statistics, records, meter_now, shift, synced),
                "journal": journal_path.name}
        # the sidecar is claimed before it is written, which is what makes it safe to take back (see `_take_back`)
        created.append(sidecar_path)
        write_json_atomic(sidecar_path, meta)
    except BaseException as e:
        _take_back(created)
        if isinstance(e, OSError):
            raise LogWriteError(f"writing the TrendPlot log {stem} in {folder}: {e}") from e
        raise

    if notice is not None and on_notice is not None:
        on_notice(notice)
    return csv_path
