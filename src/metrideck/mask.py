"""Masks: does a waveform stay within a band around a known good one?

The band is the reference, so many volts up and down and so much time left and right. Both are laid over each other at the
trigger and never shifted to fit: an edge that comes too late is what a mask is there to find.

A waveform that fails gives a `MaskResult` with `passed` False. What cannot be compared at all (another unit, a reference
without values, a capture that does not cover it) is a ValueError: that is no verdict about the board."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .units import format_eng
from .waveform import Capture, Trace

CLIPPED = "signal clipped (beyond the ADC range at this V/div); increase the scale"
MOST_PARTS = 100                    # parts outside the band that are listed one by one
_CHUNK = 1 << 20                    # samples at a time: 8 M of them need no gigabytes beside them
_SAME_RATE = 0.99                   # sample rates are only given to some digits
_SLACK = 1e-6                       # of a sample, for what rounding does to times


@dataclass(frozen=True)
class Part:
    """A part of the waveform that lies outside the band: from when to when, in seconds from the trigger, and how far and
    when at its worst."""

    start: float
    stop: float
    by: float
    at: float


@dataclass(frozen=True)
class MaskResult:
    """`margin`: how far the waveform stays from the edge of the band, at its closest. Below 0 it is outside by that much;
    None if there is no number (`reason` says why), which never passes."""

    margin: float | None
    reason: str                     # why it did not pass; "" if it did
    unit: str
    tol_v: float
    tol_t: float
    start: float                    # what was judged, in seconds from the trigger
    stop: float
    samples: int
    samples_outside: int
    parts_outside: int
    outside: tuple[Part, ...]       # the first `MOST_PARTS` of them
    # for a picture: the time of each sample that was judged, the band there, and the lowest and highest value of the waveform
    time: np.ndarray = field(repr=False, compare=False)
    low: np.ndarray = field(repr=False, compare=False)
    high: np.ndarray = field(repr=False, compare=False)
    lowest: np.ndarray = field(repr=False, compare=False)
    highest: np.ndarray = field(repr=False, compare=False)

    @property
    def passed(self) -> bool:
        return not self.reason

    def svg(self, title: str = "") -> str:
        """The band, the waveform over it, and what is outside. A file of its own that every browser shows."""
        from .records.mask_picture import svg_file

        return svg_file(self, title)


def load_reference(reference: str | Path | Capture | Trace, channel: int) -> Trace:
    """The reference for `channel`, from a saved capture (.npz, .parquet, .h5) or from one that is here already."""
    if isinstance(reference, Trace):
        return reference
    if not isinstance(reference, Capture):
        from .storage import load_capture_data

        path = Path(reference)
        if not path.is_file():
            raise ValueError(f"there is no reference {path}")
        try:
            reference = load_capture_data(path)
        except ImportError:
            raise
        except Exception as exc:  # noqa: BLE001 - whatever a damaged file does
            raise ValueError(f"the reference {path} cannot be read: {exc}") from exc
    try:
        return reference.channel(channel)
    except KeyError as exc:
        raise ValueError(f"the reference: {exc.args[0]}") from exc


def compare(trace: Trace, reference: Trace, *, tol_v: float, tol_t: float | None = None, start: float | None = None,
            stop: float | None = None) -> MaskResult:
    """`tol_v` in the unit of the trace, `tol_t` in seconds (default, and the least there can be: one sample of the reference,
    since a trigger is known no better). `start` and `stop`, in seconds from the trigger, choose a part of the reference."""
    _number("tol_v", tol_v, least=0.0)
    if trace.unit != reference.unit:
        raise ValueError(f"the waveform is in {trace.unit or 'plain numbers'} and the reference in "
                         f"{reference.unit or 'plain numbers'}")
    if trace.srate < reference.srate * _SAME_RATE:
        raise ValueError(f"the waveform has {format_eng(trace.srate, 'Sa/s')} and the reference {format_eng(reference.srate, 'Sa/s')}: "
                         "it could miss what the reference shows")
    sample = 1 / min(trace.srate, reference.srate)
    if tol_t is None:
        tol_t = sample
    _number("tol_t", tol_t, least=0.0)
    if tol_t < sample * (1 - _SLACK):
        raise ValueError(f"tol_t is {format_eng(tol_t, 's')}, and has to be at least one sample ({format_eng(sample, 's')}): the "
                         "trigger is known no better, so a good waveform would fail at random")
    ref_low, ref_high, known = _reference(reference)

    # ---- what is judged: where the whole band is known ----
    first, last = known[0] + tol_t, known[1] - tol_t
    if first > last:
        raise ValueError(f"the reference is only {format_eng(known[1] - known[0], 's')} long: too short for a tol_t of "
                         f"{format_eng(tol_t, 's')}")
    for name, at in (("start", start), ("stop", stop)):
        if at is not None and not first - sample * _SLACK <= at <= last + sample * _SLACK:
            raise ValueError(f"{name} is {format_eng(at, 's')}, and the reference can judge from {format_eng(first, 's')} to "
                             f"{format_eng(last, 's')} (from the trigger)")
    start, stop = first if start is None else start, last if stop is None else stop
    if start > stop:
        raise ValueError(f"start ({format_eng(start, 's')}) is after stop ({format_eng(stop, 's')})")
    a = math.ceil(start * trace.srate - _SLACK) + trace.trigger_index
    b = math.floor(stop * trace.srate + _SLACK) + trace.trigger_index
    if a < 0 or b >= len(trace.volts):
        here = (-trace.trigger_index / trace.srate, (len(trace.volts) - 1 - trace.trigger_index) / trace.srate)
        raise ValueError(f"the waveform goes from {format_eng(here[0], 's')} to {format_eng(here[1], 's')}, and does not cover what the "
                         f"reference judges ({format_eng(start, 's')} to {format_eng(stop, 's')}): capture more, or judge a part only")
    if a > b:
        raise ValueError(f"there is no sample between {format_eng(start, 's')} and {format_eng(stop, 's')}")

    # ---- the band, and the waveform in it ----
    lowest, highest = (np.asarray(v[a:b + 1], dtype=float) for v in (trace.envelope or (trace.volts, trace.volts)))
    time = (np.arange(a, b + 1) - trace.trigger_index) / trace.srate
    at = time * reference.srate + reference.trigger_index
    reach = tol_t * reference.srate
    high = _most(ref_high, at, reach) + tol_v
    low = -_most(-ref_low, at, reach) - tol_v
    room = np.minimum(high - highest, lowest - low)
    bad = ~(room >= 0)                                          # (so that no value is outside, too)
    starts, stops = _runs(bad)

    missing = ~(np.isfinite(lowest) & np.isfinite(highest))
    margin: float | None = None
    if trace.clipped:
        reason = CLIPPED
    elif missing.any():
        reason = f"no valid samples at {format_eng(float(time[np.argmax(missing)]), 's')} from the trigger"
    else:
        margin = float(room.min())
        reason = "" if margin >= 0 else _said(margin, trace.unit, time, room, starts, stops)
    parts = []
    for i, j in zip(starts[:MOST_PARTS].tolist(), stops[:MOST_PARTS].tolist()):
        worst = i + int(np.argmin(np.where(np.isnan(room[i:j]), np.inf, room[i:j])))
        parts.append(Part(float(time[i]), float(time[j - 1]), float(-room[worst]), float(time[worst])))
    return MaskResult(margin, reason, trace.unit, float(tol_v), float(tol_t), float(time[0]), float(time[-1]), len(time),
                      int(bad.sum()), len(starts), tuple(parts), time, low, high, lowest, highest)


def _number(name: str, value: float, *, least: float) -> None:
    if not math.isfinite(value) or value < least:
        raise ValueError(f"{name} has to be a number from {least:g}, not {value!r}")


def _reference(reference: Trace) -> tuple[np.ndarray, np.ndarray, tuple[float, float]]:
    """Its lowest and highest values, and from when to when it has them. A reference has to be beyond doubt."""
    if reference.clipped:
        raise ValueError(f"the reference cannot be used: {CLIPPED}")
    low, high = (np.asarray(v, dtype=float) for v in (reference.envelope or (reference.volts, reference.volts)))
    there = np.flatnonzero(np.isfinite(low) & np.isfinite(high))
    if not len(there):
        raise ValueError("the reference has no valid samples")
    a, b = int(there[0]), int(there[-1])
    if len(there) != b - a + 1:
        gap = a + int(np.argmax(np.diff(there) > 1)) + 1
        raise ValueError(f"the reference has a gap at {format_eng((gap - reference.trigger_index) / reference.srate, 's')} from the trigger")
    return low, high, ((a - reference.trigger_index) / reference.srate, (b - reference.trigger_index) / reference.srate)


def _most(values: np.ndarray, at: np.ndarray, reach: float) -> np.ndarray:
    """The highest value of the line through `values` within `reach` on each side of `at` (both in samples)."""
    fewest = max(1, math.floor(2 * reach + _SLACK))             # samples within reach wherever `at` is; at most one more
    span = 1 << (fewest.bit_length() - 1)                       # so two blocks of this length cover every window
    blocks, size = values, 1                                    # blocks[i]: the highest of values[i:i + size]
    while size < span:
        blocks = np.maximum(blocks[:-size], blocks[size:])
        size *= 2
    out = np.empty(len(at))
    for a in range(0, len(at), _CHUNK):
        here = at[a:a + _CHUNK]
        i = np.clip(np.ceil(here - reach - _SLACK).astype(np.int64), 0, len(values) - 1)
        j = np.clip(np.floor(here + reach + _SLACK).astype(np.int64), 0, len(values) - 1)
        most = np.maximum(blocks[np.minimum(i, len(blocks) - 1)], blocks[np.clip(j - span + 1, 0, len(blocks) - 1)])
        for end in (here - reach, here + reach):                # the line between two samples, at the ends of the window
            k = np.clip(np.floor(end).astype(np.int64), 0, max(0, len(values) - 2))
            part = np.clip(end - k, 0.0, 1.0)
            after = values[np.minimum(k + 1, len(values) - 1)]
            # (not 0 * NaN next to where the values end)
            most = np.fmax(most, np.where(part <= _SLACK, values[k], np.where(part >= 1 - _SLACK, after,
                                                                            values[k] * (1 - part) + after * part)))
        out[a:a + _CHUNK] = most
    return out


def _runs(mask: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Where each run of True starts, and where it has ended."""
    steps = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    return np.flatnonzero(steps == 1), np.flatnonzero(steps == -1)


def _said(margin: float, unit: str, time: np.ndarray, room: np.ndarray, starts: np.ndarray, stops: np.ndarray) -> str:
    worst = format_eng(float(time[int(np.argmin(room))]), "s")
    times = ", ".join(format_eng(float(time[i]), "s") if j - i == 1 else
                      f"{format_eng(float(time[i]), 's')} to {format_eng(float(time[j - 1]), 's')}"
                      for i, j in zip(starts[:3].tolist(), stops[:3].tolist()))
    more = f" and {len(starts) - 3} more" if len(starts) > 3 else ""
    return f"outside by up to {format_eng(-margin, unit)} (at {worst} from the trigger): {times}{more}"


__all__ = ["CLIPPED", "MaskResult", "Part", "compare", "load_reference"]
