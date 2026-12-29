"""A TrendPlot recording saved as a log: a wide CSV, a sidecar, a journal, and the meter clock said honestly.

The meter keeps its own TrendPlot per input, and each input has its own step and its own first-pair time, so
a download of A and B is two grids. The CSV has one row per distinct sample time across them; a channel with
no sample at that time leaves its cells empty, as does a pair the meter has no value for.

Times are the meter's own unless its clock agrees with this computer's to within a minute, and then they are
moved onto this computer's clock. The sidecar always says which of the two a row is (`time_source`), how far
apart the clocks were (`meter_minus_pc_s`), and each channel's own `meter_start` and `step_s`, so a reader can
redo the arithmetic. A record whose stamp the meter could not read has no clock reference at all: its rows come
after the timed ones, timed from their own first sample with the time column left empty, and the sidecar marks
that channel `"times": "relative"`. A model whose reference does not relate a record's stamp to its sample grid
(a Fluke 190 Series II, profile `trend_stamp` "unknown") has no such reference either: every one of its
channels is relative, its `time_source` is `"relative"` (it claims neither clock), and the sidecar's `time_note`
says in one sentence why no absolute times are available.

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
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path
from typing import Callable

from ..errors import FlukeRejected, ProtocolError
from ..instruments.fluke.f123 import Fluke123, TrendRecord
from ..instruments.fluke.profiles import PROFILE_123, FlukeProfile
from .writer import COUNT_KEYS, RECENT_LIMIT, LogWriteError, event_line, reserve_stem, write_json_atomic

_SYNC_TOLERANCE_S = 60.0                  # further off than this and the meter's times are kept as they are
_STAT_ITEMS = ("max", "avg", "min")       # each with its `<item>_time`: seconds since midnight on the meter


def _profile(meter: Fluke123) -> FlukeProfile:
    """Which meter this download is of, by the profile its link was opened with: the inputs it has, which of
    them have a TrendPlot record to ask for, and which statistics its reading table really answers.

    A caller that hands over something with no profile of its own - a scripted meter of this module's own
    tests - is taken for the Fluke 123 this function was written for, with its A and B and its six statistics
    per input."""
    return getattr(meter, "profile", None) or PROFILE_123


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


def _face(when: datetime) -> datetime:
    """The wall time an instant reads on its own clock, without the offset that says which instant it is.
    The meter's clock has no offset of its own, so the difference between the two clocks is a difference of
    faces - and a face is what the meter's own fields in the sidecar keep."""
    return when.replace(tzinfo=None)


def _aware(when: datetime) -> datetime:
    """This computer's clock as an instant. A naive reading is taken to be this machine's local wall time,
    which is what `datetime.now()` means; the answer carries the offset that wall time really had, so adding
    to it cannot walk across a clock change unnoticed."""
    return when if when.tzinfo is not None else when.astimezone()


def _repeats(reading: datetime) -> bool:
    """True when this computer's clock reads the wall time `reading` twice - the hour a fall-back hands back.

    `datetime.now()` says nothing about which time round it is and the two are an hour apart, so a log anchored
    on that reading cannot say when it happened. Only the platform's own conversion knows the difference: the
    answer it gives for the two readings of one face has two different offsets, and the face comes back
    unchanged. An hour the clock skips gives two different faces back, which is a different thing, and the
    tolerance on the two clocks already covers it.

    The two readings are asked for by fold, not taken from the reading it was handed: `datetime.now()` marks the
    second time round with `fold` 1 itself, and a face compared only with itself finds one offset and looks like
    an ordinary hour - an hour away from when it was."""
    if reading.tzinfo is not None:
        return False
    first, second = reading.replace(fold=0).astimezone(), reading.replace(fold=1).astimezone()
    return (first.utcoffset() != second.utcoffset()
            and _face(first) == _face(second) == reading.replace(fold=0))


def _instant(meter_when: datetime, anchor: datetime, meter_now: datetime) -> datetime:
    """A time on the meter's face as an instant, from the one aware reading taken with that face.

    The adding is done with the anchor seen from UTC, where an hour is always 3,600 seconds, and only then
    put back into the anchor's zone, which is where it gets the offset that instant really had. Both steps
    matter: adding to a zone-aware time moves its wall clock, not its instant, and moving naive wall times and
    then asking a zone what offset they had is what turns two samples 120 seconds apart on the meter into
    instants 3,720 seconds apart on a day whose wall time repeats an hour."""
    utc = anchor.astimezone(timezone.utc)
    return (utc + (meter_when - meter_now)).astimezone(anchor.tzinfo)


def _iso(when: datetime) -> str:
    """A time as the CSV writes it: an instant with the offset it had. A naive one - a wall time the meter
    reported and nothing tied it to an instant - is written without an offset, because any offset here would be
    this computer's zone, which is exactly the claim the meter never made."""
    return when.isoformat(timespec="milliseconds")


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


def _clock_reason(meter_minus_pc_s: float, pc_repeats: bool) -> str | None:
    """Why a download's times have to stay the meter's, or None when they can be put on this computer's
    timeline. The two clocks being further apart than `_SYNC_TOLERANCE_S` is the usual reason; the other is
    this computer's own reading falling in the hour its clock change repeats, which leaves the anchor an hour
    short of an answer even while the two faces agree exactly."""
    if pc_repeats:
        return "this computer's clock was in the hour its own clock change repeats"
    if abs(meter_minus_pc_s) > _SYNC_TOLERANCE_S:
        return f"the meter clock is off by {_duration(meter_minus_pc_s)}"
    return None


def _no_absolute_times(profile: FlukeProfile) -> str:
    """One sentence, for the journal, the sidecar's `time_note` and the caller's notice, on why this log has
    no absolute times at all: the meter's own reference does not say where a TrendPlot record's stamp sits on
    its sample grid (review I4 - the 2012 Series II reference, p. 67, defines the stamp's fields but never
    that relation, while the stamp-minus-steps rule was measured on a 123 bench). The export will not invent
    a first-step date the meter never claimed, so it times each input from its own first step."""
    return (f"{profile.display_name} does not say how a TrendPlot record's time stamp relates to its sample "
            f"grid, so this log invents no absolute dates: times are relative to each input's first step")


def _channel_words(names: tuple[str, ...], text) -> str:
    """The refusal a channel list gets, made from the meter's own channel names: how each is spelt, and that the
    names together are a channel list too. A 123 hears the sentence it has always heard; a 199C is told R1 and R2."""
    quoted = ", ".join(f'"{name}"' for name in names)
    return f'channels must be {quoted} or "{"".join(names)}", not {text!r}'


def split_channel_names(text: str, names: tuple[str, ...]) -> tuple[str, ...]:
    """Which of a meter's TrendPlot channels `text` names, in the meter's own order: `"AB"` is `("A", "B")` on a
    123, and a 199C's `"R1R2"`, `"r1,r2"` or `"R2"` are `("R1", "R2")` and `("R2",)`.

    The text is read from the left, each channel name taken where the text goes on with it (greedily,
    case-insensitively, commas ignored), and every name must come after the one before it: a name twice, or a
    name the meter does not have, or letters out of the meter's order, is refused with `ValueError` in the words
    `_channel_words` makes. Names are never a prefix of one another on any meter (A and B; R1 and R2), so the
    greedy reading is the only one."""
    refused = ValueError(_channel_words(names, text))
    if not isinstance(text, str):
        raise refused
    rest = text.upper().replace(",", "")
    upper = [name.upper() for name in names]
    chosen: list[str] = []
    start = 0                                     # the next name the text may name: none before the last one
    while rest:
        for index in range(start, len(names)):
            if rest.startswith(upper[index]):
                break
        else:
            raise refused
        chosen.append(names[index])
        rest = rest[len(upper[index]):]
        start = index + 1
    if not chosen:
        raise refused
    return tuple(chosen)


def _channels(channels: str, names: tuple[str, ...] = PROFILE_123.inputs) -> tuple[str, ...]:
    """Which of this meter's TrendPlot channels to download, in its own order: the inputs of a 123 or a 190 (A, B,
    ...), or a 199C's readings R1 and R2. A comma is not a separator here, as it never was for a log's channels:
    the command line reads one (`split_channel_names`), and a library caller gets the refusal it always got."""
    if not isinstance(channels, str) or "," in channels:
        raise ValueError(_channel_words(names, channels))
    return split_channel_names(channels, names)


def _record(meter: Fluke123, channel: str, stop_recording: bool):
    """`meter.trend(channel)`, with `stop_recording=True` only when the caller asked for it: a meter that is a
    scripted stand-in, with no such keyword, is called exactly as it always was."""
    if stop_recording:
        return meter.trend(channel, stop_recording=True)
    return meter.trend(channel)


# The acknowledge a meter answers a `QW` with when a trace has no record behind it (a 199C reading whose TrendPlot
# holds nothing for it; the scopemeter's `_NOT_AVAILABLE`).
_NO_RECORD = 2
_NO_ERROR_WORD = 0              # the ST word a meter gives for "no such record" (bench: acknowledge 2, error word 0)


def _records(meter: Fluke123, channels: tuple[str, ...], profile: FlukeProfile,
             stop_recording: bool) -> tuple[dict[str, TrendRecord], dict[str, str]]:
    """The record of each channel the meter holds one for, and why each other channel was left out.

    A 199C (`queries_stop_recording`) may hold a record for only one of its two readings. A channel it refuses with
    acknowledge 2 and no error word (or none it could read) has no record there, and is left out, said by name, so
    the other one still downloads. A refusal with a specific error word - "parameter out of range" is the one the
    bench gave - is a failure, not a missing record, and fails the download with the meter's own words. A meter with
    no record at all is a plain failure. A 123 or a 190 is asked for each record and fails on any refusal, as it
    always did."""
    records: dict[str, TrendRecord] = {}
    left_out: dict[str, str] = {}
    for channel in channels:
        try:
            records[channel] = _record(meter, channel, stop_recording)
        except FlukeRejected as e:
            if not profile.queries_stop_recording or e.ack != _NO_RECORD or e.error_word not in (None, _NO_ERROR_WORD):
                raise
            word = "unread" if e.error_word is None else str(e.error_word)
            left_out[channel] = f"the meter has no TrendPlot record for it (acknowledge {e.ack}, error word {word})"
    if not records:
        raise ProtocolError("the meter holds no TrendPlot record")
    return records, left_out


def _stat_names(profile: FlukeProfile, channels: tuple[str, ...]) -> list[str]:
    """The statistics of the inputs being downloaded: `A.max` and the moment it happened, `A.max_time`.

    Only the ones this model's reading table really has. A Fluke 123 answers all six per input, so its list is
    the one it always was; a Fluke 190 Series II names its readings by display slot (R1-R4) and has no
    per-input statistic at all, which leaves nothing to ask for - and nothing to leave an empty column for."""
    return [f"{channel}.{item}" + suffix for channel in channels for item in _STAT_ITEMS
            for suffix in ("", "_time") if f"{channel}.{item}" + suffix in profile.reading_fields]


def _download(meter: Fluke123, channels: tuple[str, ...], pc_now: Callable[[], datetime],
              profile: FlukeProfile, stop_recording: bool = False):
    """The records, the statistics, the clock and what the meter says it is, under one hold, in the order
    that keeps the clock reference from being older than anything it puts in time: the identity, the records,
    the statistics, the meter's clock, this computer's.

    `pc_now` runs inside the hold, straight after the meter's clock: the pair that decides whether the whole
    log's times can be moved is read with the meter already held, so nothing the meter did in between can
    make the two clocks look further (or nearer) apart than they were.

    The identity is asked here rather than where the sidecar wants it because a client of the service asks
    only when something asks it, and that is after the download: by then the meter has been handed back,
    another program may hold it for a minute, and the log's files are already begun.

    The last value says whether this computer's reading falls in the hour its own clock change repeats: that
    is decided by the reading itself, so it is decided here, where the reading is taken.

    A model whose reading table has no per-input statistic is asked for no readings at all, which for a Series
    II is also the difference between a download and a meter operation that has nothing to answer.

    `stop_recording` is passed to every record's `trend()` call: a 199C's recording is ended only by a download
    the user asked to end it (`FlukeScopeMeter.trend`). The channels a 199C has no record for come back in the last
    dictionary, with why (`_records`)."""
    with meter.hold():
        identity = str(getattr(meter, "identity", ""))
        records, left_out = _records(meter, channels, profile, stop_recording)
        names = _stat_names(profile, channels)
        statistics = meter.readings(names) if names else {}
        meter_now = meter.clock()
        reading = pc_now()
        pc_at_clock = _aware(reading)
        pc_repeats = _repeats(reading)
    return records, statistics, meter_now, pc_at_clock, identity, pc_repeats, left_out


def _row_groups(records: dict[str, TrendRecord], channels: tuple[str, ...]) -> list[tuple[bool, list[str]]]:
    """The grids the rows are built on, in the order they are written, each as `(dated, channels)`.

    The channels that have a clock reference share one grid, because their samples can be placed on one
    timeline. A channel with no clock reference cannot be placed on it, nor on another channel's: two records
    whose first-pair times the meter would not say are not known to have been sampled at the same instants,
    so each gets its own group, timed from its own first pair."""
    timed = [channel for channel in channels if records[channel].meter_start is not None]
    groups: list[tuple[bool, list[str]]] = [(True, timed)] if timed else []
    return groups + [(False, [channel]) for channel in channels if records[channel].meter_start is None]


def _row_lines(records: dict[str, TrendRecord], channels: tuple[str, ...], meter_now: datetime,
               anchor: datetime, synced: bool) -> list[str]:
    """One line per distinct sample time, oldest first.

    Within a group (`_row_groups`) a channel's sample is its own first pair plus `pair x step`, and two
    channels share a row when their samples land on the same instant. Only the first group has a time: the
    rows of a channel with no clock reference leave the time column empty and count `elapsed_s` from their own
    first sample.

    A synced download puts each sample's meter-face time on this computer's timeline (`_instant`); an unsynced
    one writes the face as the meter said it, with `elapsed_s` - which does not depend on either clock -
    carrying the spacing that can be trusted."""
    groups = _row_groups(records, channels)
    timed = [channel for channel in channels if records[channel].meter_start is not None]
    origin = min(records[channel].meter_start for channel in timed) if timed else None

    rows: dict[tuple[int, int], list] = {}
    for group, (dated, group_channels) in enumerate(groups):
        for channel in group_channels:
            record = records[channel]
            for pair, (low, high) in enumerate(zip_longest(record.minimum, record.maximum, fillvalue=math.nan)):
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
        when = None if meter_when is None else (_instant(meter_when, anchor, meter_now) if synced
                                                else meter_when)
        cells_in_order = [value for channel in channels for value in cells.get(channel, (None, None))]
        lines.append(",".join(["" if when is None else _iso(when), repr(float(elapsed)),
                               *(_cell(value) for value in cells_in_order)]) + "\n")
    return lines


def _date_verified(record: TrendRecord, meter_when: datetime | None) -> bool:
    """Whether the record itself says this statistic's date, rather than the clock read inferring it.

    A statistic is only seconds since midnight, so the date comes from the one-midnight rule: an event later
    in the day than the clock read's own time of day happened before the midnight it has passed. The record's
    own span is the only thing in the download that could confirm a date, and it confirms one only when the
    span leaves a single date whose time of day falls inside it. A record that never reaches that time of day
    confirms nothing, and neither does one that runs November 30th through December 3rd: it meets 09:00 on
    all four of those days, and naming one of them is the clock read's guess in the record's clothes."""
    if meter_when is None or record.meter_start is None or record.meter_stamp is None:
        return False
    start, stop, time_of_day = record.meter_start, record.meter_stamp, meter_when.timetz()
    if not start <= meter_when <= stop:
        return False
    # the dates that meet this time of day are one run of days: the first of them and the last of them say how
    # many there were, without walking the span a legacy record could make long
    first = (start.date() if datetime.combine(start.date(), time_of_day) >= start
             else start.date() + timedelta(days=1))
    last = (stop.date() if datetime.combine(stop.date(), time_of_day) <= stop
            else stop.date() - timedelta(days=1))
    return (last - first).days == 0


def _stat_block(profile: FlukeProfile, statistics: dict[str, float | None], records: dict[str, TrendRecord],
                meter_now: datetime, anchor: datetime, synced: bool) -> dict[str, dict]:
    """The meter's statistics as instants - or, where the clocks do not agree, as the meter's own wall times,
    which is what the rows do. The meter gives only seconds since midnight, so the date comes from the clock
    read (see `_date_verified`), and the raw seconds stay beside what was made of them.

    An input with nothing to say about itself is left out, rather than written as a statistic that never
    happened: a model whose reading table has no per-input statistics (a Fluke 190 Series II) has no entry
    here at all, and the log says so by having none."""
    seconds_of_day = meter_now.hour * 3600 + meter_now.minute * 60 + meter_now.second
    midnight = meter_now - timedelta(seconds=seconds_of_day)
    out: dict[str, dict] = {}
    for channel in records:
        record = records[channel]
        entry: dict[str, dict] = {}
        for item in _STAT_ITEMS:
            if f"{channel}.{item}" not in profile.reading_fields:
                continue
            raw = statistics.get(f"{channel}.{item}_time")
            meter_when = None
            if raw is not None:
                meter_when = midnight + timedelta(seconds=float(raw))
                if float(raw) > seconds_of_day:
                    meter_when -= timedelta(days=1)
            entry[item] = {"value": statistics.get(f"{channel}.{item}"),
                           "meter_seconds_since_midnight": None if raw is None else float(raw),
                           "time": None if meter_when is None else
                           _iso(_instant(meter_when, anchor, meter_now) if synced else meter_when),
                           "date_verified": _date_verified(record, meter_when)}
        if entry:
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


def save_trend_log(meter: Fluke123, channels: str, folder: Path, *, instrument: str | None = None,
                   name: str = "TrendPlot",
                   pc_now: Callable[[], datetime] = datetime.now,
                   on_notice: Callable[[str], None] | None = None,
                   stop_recording: bool = False) -> Path:
    """Download the TrendPlot of the meter's own inputs - `"A"`, `"B"` or `"AB"` for a Fluke 123, up to
    `"ABCD"` for a four-channel Fluke 190 Series II, `"R1"`, `"R2"` or `"R1R2"` for a Fluke 199C's readings - and
    save it as a log in `folder`; returns the CSV's path, with the sidecar and the journal beside it under the
    same stem. `stop_recording=True` is the user's word that a 199C's recording may be ended by the download.

    `instrument` is the id this recording is filed under, and every column is named by it: the instrument list
    can hold two Fluke 123s (`fluke123` and `fluke123-2`), a simulated 190 is a slot its own id, and a log
    whose columns name the wrong instrument can no longer be traced back to the meter it was taken off. Left
    unset it is the model of the meter in front of us, which for a Fluke 123 is the `fluke123` those columns
    have always carried. The model each column's instrument is stays with the instrument in the sidecar, and
    comes from the meter.

    `pc_now` is this computer's clock, read straight after the meter's so the two can be compared. `on_notice`
    is called with what the caller should tell the person using it: today either that the meter's clock is too
    far from this computer's for its times to be moved onto ours, or that this computer's own reading fell in
    the hour its clock change repeats. The same words go in the log's journal, which
    is how a log written by a program with nobody watching keeps its history (ruling L8), and in the sidecar's
    `recent` tail: one envelope for every log in the folder, whatever wrote it.

    Writing the three files is one boundary: a failure or a Ctrl-C part-way through closes every handle it
    opened, takes back what this call created and re-raises the failure that started it - a close that fails
    afterwards is not allowed to replace that one - so a half log is never left in the log folder for the
    Library to list."""
    profile = _profile(meter)
    if instrument is None:
        instrument = profile.model_id
    wanted = _channels(channels, tuple(profile.trend_trace))
    started = _aware(pc_now())
    records, statistics, meter_now, pc_at_clock, identity, pc_repeats, left_out = _download(meter, wanted, pc_now,
                                                                                            profile, stop_recording)
    wanted = tuple(channel for channel in wanted if channel in records)   # the channels that have a record

    # the two clocks compared as faces: the meter's clock is a wall clock with no zone of its own, and the
    # anchor below is what turns its face back into an instant
    meter_minus_pc_s = (meter_now - _face(pc_at_clock)).total_seconds()
    reason = _clock_reason(meter_minus_pc_s, pc_repeats)
    synced = reason is None
    # A meter whose profile says its record's stamp cannot be placed on the sample grid (`trend_stamp` "unknown",
    # a 190 Series II, review I4) has no absolute times to move or keep: the sentence saying why joins the clock
    # notice and stands as this log's `time_note` even when the two clocks agree. A 123 ("end") and a 199C
    # ("start", the stamp is the first step) have a dated grid, and their notices are what they were.
    no_absolute = _no_absolute_times(profile) if profile.trend_stamp == "unknown" else None
    # A 199C ("start") whose every record lost its stamp has no clock reference for any grid, so it claims none, as
    # a Series II does. A 123 ("end") keeps the time source it always had: its own clock when the two agree.
    no_clock = no_absolute is not None or (profile.trend_stamp == "start" and not any(
        records[channel].meter_start is not None for channel in wanted))
    # ... and claims no clock for its times: they are elapsed seconds, the meter's or this computer's alike
    # A log with no clock reference says what its rows are instead: the clock mismatch stays as the diagnostic it
    # is (review M1), and the times are elapsed time from each record's first step, which claims no clock.
    if no_absolute is not None:
        said_reasons = [no_absolute]
    elif reason is None:
        said_reasons = []
    elif no_clock:
        said_reasons = [f"{reason}; the rows are elapsed time from each record's first step"]
    else:
        said_reasons = [f"{reason}; times are the meter's"]
    # a channel the meter has no record for is said by name, here (the notice, the journal) and in the sidecar
    said_reasons += [f"{channel} left out of this log: {why}" for channel, why in left_out.items()]
    notice = "; ".join(said_reasons) if said_reasons else None

    # Each column is named by the instrument this recording came from and by the meter's own letter for the
    # input it holds. What a column can hold is what this model's TrendPlot has: a minimum and a maximum per
    # step for a Fluke 123's pairs and a Series II's triplets alike, because `trend()` keeps those two out of
    # each step either way (ruling T2-a). A statistic this model's reading table does not answer for is not
    # written as a column at all - see `_stat_names`.
    header = ["time", "elapsed_s"]
    for channel in wanted:
        unit = f" [{records[channel].unit}]" if records[channel].unit else ""
        header += [f"{instrument}.{channel}.min{unit}", f"{instrument}.{channel}.max{unit}"]
    lines = _row_lines(records, wanted, meter_now, pc_at_clock, synced)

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
                "started": started.isoformat(), "stopped": _aware(pc_now()).isoformat(),
                "stop_reason": "downloaded", "rows": len(lines),
                "counts": _counts(said), "recent": _recent(said),
                "instruments": {instrument: {"model": profile.model_id,
                                             "identity": identity,
                                             "settings_at_start": {}}},
                "channels": {channel: {"unit": records[channel].unit, "step_s": records[channel].step_s,
                                       "pairs": max(len(records[channel].minimum), len(records[channel].maximum)),
                                       "meter_start": None if records[channel].meter_start is None
                                       else records[channel].meter_start.isoformat(),
                                       "meter_stamp": None if records[channel].meter_stamp is None
                                       else records[channel].meter_stamp.isoformat(),
                                       **({} if records[channel].meter_start is not None else {"times": "relative"})}
                             for channel in wanted},
                "time_source": "relative" if no_clock else "pc" if synced else "meter",
                "time_reason": reason,
                **({} if no_absolute is None else {"time_note": no_absolute}),
                **({"left_out": left_out} if left_out else {}),
                "meter_minus_pc_s": meter_minus_pc_s,
                "meter_clock": meter_now.isoformat(),
                "stats": _stat_block(profile, statistics, records, meter_now, pc_at_clock, synced),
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
