"""Pure-Python CSV waveform importer supporting Rigol, Siglent, Tektronix, and generic/MetriDeck dialects.

A capture is samples at one fixed rate, so a file whose time column does not say that is refused rather than
closed up. A sample that is no number (blank, NaN, overload) stays in its place as NaN.
"""
from __future__ import annotations

import csv
import math
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np

from ..waveform import Capture, Trace
from ..units import parse_unit, plain_unit
from .types import ImportedCapture, ImportFormatError, with_notes

_TIME_UNITS: dict[str, float] = {
    "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
    "ms": 1e-3, "msec": 1e-3, "msecs": 1e-3, "millisec": 1e-3, "millisecond": 1e-3, "milliseconds": 1e-3,
    "us": 1e-6, "usec": 1e-6, "usecs": 1e-6, "microsec": 1e-6, "microsecond": 1e-6, "microseconds": 1e-6,
    "ns": 1e-9, "nsec": 1e-9, "nsecs": 1e-9, "nanosec": 1e-9, "nanosecond": 1e-9, "nanoseconds": 1e-9,
    "ps": 1e-12, "psec": 1e-12, "picoseconds": 1e-12,
    "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0,
}
# What a time column is called, and what else may stand in its label without being a unit.
_TIME_WORDS = frozenset(("time", "times", "timestamp", "t", "x", "dt", "zeit", "temps", "tiempo", "horizontal"))
_TIME_REMARKS = frozenset((
    "", "abs", "absolute", "after", "axis", "base", "column", "elapsed", "from", "in", "of", "offset", "rel", "relative",
    "sequence", "since", "start", "the", "to", "trig", "trigger", "value", "values"))
_BRACKET_RE = re.compile(r"[(\[]\s*([^)\]]*?)\s*[)\]]")
_CH_RE = re.compile(r"(?<![a-z])(?:channel|chan|ch|c)[\s_]*(\d+)", re.IGNORECASE)
_CH_LETTER_RE = re.compile(r"^\s*(?:channel|chan|ch)[\s_]+([A-H])\b", re.IGNORECASE)
# A reading that is missing or was out of range, as programs write it into a column of numbers.
_NO_READING_RE = re.compile(r"[+-]?(?:nan|inf|infinity|ol|over|overload|overflow|n/?a|null|none|-+|\*+)?", re.IGNORECASE)
_NAMING_ROWS = ("", "x", "source", "trace", "channel", "channels", "channel data")


def _try_float(text: str, *, decimal_comma: bool = False) -> float | None:
    s = str(text or "").strip()
    if not s:
        return None
    if decimal_comma and "," in s and "." not in s:
        s = s.replace(",", ".")
    try:
        val = float(s)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:              # Windows programs write µ in their own code page
        return raw.decode("cp1252", errors="replace")


# ---- units ---------------------------------------------------------------------------------------

def _words(text: str) -> list[str]:
    return re.split(r"[\s_/,.:=-]+", plain_unit(text).lower())


def _time_heading(label: str) -> tuple[float | None, str] | None:
    """What a heading says about the time column: (seconds for one unit, what is not understood in it). None: not a
    heading of a time column. "t (ms)" -> (0.001, ""), "Time" -> (None, ""), "Time_hours" -> (None, "hours")."""
    label = label.strip().lstrip("#").strip()
    brackets = [part.strip() for part in _BRACKET_RE.findall(label)]
    name = _words(_BRACKET_RE.sub(" ", label))
    scales, unknown = [], []
    for word in name:
        if word in _TIME_UNITS:
            scales.append(_TIME_UNITS[word])
        elif word not in _TIME_WORDS and word not in _TIME_REMARKS and not word.isdigit():
            unknown.append(word)
    named = any(word in _TIME_WORDS for word in name)
    in_brackets = [_TIME_UNITS.get(plain_unit(text).lower().rstrip(".")) for text in brackets]
    if not named and not scales and not any(scale is not None for scale in in_brackets):
        return None
    if not named and scales and unknown and not brackets:
        return None                                         # "Scope model", "s1 gain": words, one of them short
    if brackets and any(scale is not None for scale in in_brackets):
        # "Zeit seit Start (ms)", "Time for run B (s)": the unit is in the brackets, and what stands before it is a name.
        # "Seconds (ms)" is a name too
        unknown, scales = [], []
    for text, scale in zip(brackets, in_brackets):
        if scale is not None:
            scales.append(scale)
        elif any(word not in _TIME_REMARKS and word not in _TIME_WORDS for word in _words(text)):
            unknown.append(text)
    if len(set(scales)) > 1:
        unknown.append(label)
    return (scales[0] if scales else None), (unknown[-1] if unknown else "")


def _time_scale(label: str, below: str) -> float:
    """Seconds for one unit of the time column, from its label ("Time (ms)", "time_ms") and the unit under it."""
    scale, unknown = _time_heading(label) or (None, "")
    if not unknown and below.strip():
        under = [part.strip() for part in _BRACKET_RE.findall(below)] or [below.strip()]
        for text in under:
            found = _TIME_UNITS.get(plain_unit(text).lower().rstrip("."))
            if found is None and any(word not in _TIME_REMARKS and word not in _TIME_WORDS for word in _words(text)):
                unknown = text
            elif found is not None and scale is not None and found != scale:
                unknown = f"{label} / {below}"
            elif found is not None:
                scale = found
    if unknown:
        raise ImportFormatError(f"unknown time unit {unknown!r} in the CSV (use s, ms, µs, ns or ps)")
    return 1.0 if scale is None else scale


_COUPLING_RE = re.compile(r"(?<=[VAva])[ _]?(?:dc|ac|rms|pp|pk|p|avg)$", re.IGNORECASE)
_NO_UNIT = frozenset((
    "raw", "avg", "average", "mean", "min", "max", "peak", "pk", "pp", "rms", "ac", "dc", "gnd", "probe", "filtered",
    "filter", "smoothed", "scaled", "analog", "digital", "math", "fft", "ref", "in", "out", "input", "output", "value",
    "values", "signal", "x1", "x10", "x100", "1x", "10x", "100x", "none", "n/a", "unknown", "-", "a.u.", "arb"))


def _unknown_unit(text: str) -> str:
    """What stands where a unit does, and is neither one that is known nor a remark that is none."""
    text = text.strip("()[] ")
    words = _words(text)
    if not text or _try_float(text) is not None or _channel_number(text) is not None or any(w in _NO_UNIT for w in words):
        return ""
    if not re.search("[/·]", text) and any(w in _TIME_UNITS or w in _TIME_WORDS for w in words):     # "m/s" is one
        return ""                                           # under the time column, or a remark about it
    return text if len(text) <= 12 else ""


def _column_unit(label: str, below: str, declared: str, notes: list[str] | None = None, *,
                 alone: bool = True) -> tuple[str, float]:
    """The unit of a channel column: in its label, in the row under it, or in a "Vertical Units" line. One that is not
    known is kept as it is written, with a word in `notes`. `alone`: the whole label may be the unit."""
    bracket = _BRACKET_RE.search(below)
    last = re.split(r"[\s_]+", _BRACKET_RE.sub(" ", label).strip())
    candidates = [(m.group(1), True) for m in _BRACKET_RE.finditer(label)]
    if re.match(r"(?:value|ch\d+)_", label, re.IGNORECASE):
        candidates.append((label.rpartition("_")[2], True))
    if len(last) > 1 and len(last[-1]) > 1:                 # "I_load_mA", "CH2 mV"; one letter may be a name
        candidates.append((last[-1], True))
    if alone:
        candidates.append((label, False))
    candidates += [(bracket.group(1) if bracket else below, True), (declared, True)]
    for text, typed in candidates:
        if text and (found := parse_unit(_COUPLING_RE.sub("", text), typed=typed)) is not None:
            return found
    texts = [m.group(1) for m in _BRACKET_RE.finditer(label)]
    # MetriDeck's own "value_J". After "ch1_" may stand a name ("ch1_Vout"), so there only what looks like a unit is one.
    own = re.fullmatch(r"(value|ch\d+)_(.+)", label, re.IGNORECASE)
    suffix = _unknown_unit(own.group(2)) if own else ""
    if suffix and (own.group(1).lower() == "value" or len(suffix) <= 2 or re.search(r"[/·²³^*]", suffix)):
        texts.append(suffix)
        suffix = ""
    for text in (*texts, bracket.group(1) if bracket else below, declared):
        if unknown := _unknown_unit(text):
            if notes is not None:
                notes.append(f"the unit {unknown!r} of {label or 'the channel'} is not known: its values are those of the file")
            return unknown, 1.0
    if suffix and notes is not None:
        notes.append(f"{suffix!r} in the heading {label!r} is not known as a unit: its values are taken as volts")
    return "V", 1.0


def _letters_are_names(labels: list[str]) -> bool:
    """"A", "B", "C": names of channels, though A and C are also units. "V", "A" are units."""
    return any(len(label) == 1 and label.isalpha() and parse_unit(label) is None for label in labels)


# ---- channels ------------------------------------------------------------------------------------

def _channel_number(label: str) -> int | None:
    name = _BRACKET_RE.sub("", str(label or ""))
    if m := _CH_RE.search(name):
        return int(m.group(1))
    if m := _CH_LETTER_RE.match(name):
        return ord(m.group(1).upper()) - ord("A") + 1
    return None


def _envelope_columns(labels: list[str]) -> dict[int, tuple[int, int]]:
    """MetriDeck's own CSV of a min/max record: "volts,volts_min,volts_max", "ch2 (A),ch2_min (A),ch2_max (A)"."""
    names = [_BRACKET_RE.sub("", label).strip().lower() for label in labels]
    return {at: (at + 1, at + 2) for at, name in enumerate(names)
            if name and names[at + 1:at + 3] == [f"{name}_min", f"{name}_max"]}


def _number_channels(labels: list[str], notes: list[str]) -> list[int]:
    """The number in each label, and the lowest free one for a label without its own (MATH, "volts")."""
    numbers: list[int | None] = []
    twice: dict[int, str] = {}
    for i, label in enumerate(labels):
        number = _channel_number(label)
        if number is not None and number in numbers:
            twice[i], number = label, None
        numbers.append(number)
    taken = {n for n in numbers if n is not None}
    for i, number in enumerate(numbers):
        if number is None:
            numbers[i] = next(n for n in range(1, len(labels) + len(taken) + 2) if n not in taken)
            taken.add(numbers[i])
        if i in twice:
            notes.append(f"{twice[i]} is in the file more than once: this one is imported as CH{numbers[i]}")
    return [n for n in numbers if n is not None]


def _estimate_vdiv(volts: np.ndarray) -> float:
    good = volts[np.isfinite(volts)]
    if len(good) == 0:
        return 1.0
    span = float(good.max() - good.min())
    if span <= 0:
        return 1.0
    # Fit signal cleanly inside ~6 vertical divisions
    return max(span / 6.0, 1e-6)


# ---- time ----------------------------------------------------------------------------------------

def _printed_steps(texts: list[str], times: np.ndarray, scale: float) -> np.ndarray:
    """How far apart two neighbouring values of each printed time are: "-5.11e-03" is one of every 1e-05."""
    digits, finest = 1, 0
    for text in texts[:: max(1, len(texts) // 2000)]:
        mantissa, _, exponent = text.strip().lower().replace(",", ".").partition("e")
        whole, _, fraction = mantissa.lstrip("+-").partition(".")
        significant = (whole + fraction).lstrip("0")
        if significant:
            digits = max(digits, len(significant))
            finest = min(finest, int(exponent or 0) - len(fraction))
    printed = times / scale
    size = np.abs(printed)
    with np.errstate(divide="ignore"):
        first = np.where(size > 0, np.floor(np.log10(np.where(size > 0, size, 1.0))), finest)
    steps = np.maximum(10.0 ** (first - digits + 1), 10.0 ** finest)
    with np.errstate(over="ignore"):
        from_float32 = np.all(np.abs(printed.astype(np.float32).astype(np.float64) - printed) <= steps / 2)
    if from_float32:                    # some programs compute the column in float32: no more is known than that has
        steps = steps + 2e-7 * float(np.max(size))
    return steps * scale


def _is_rounding(diffs: np.ndarray, step: float) -> bool:
    """Whether the steps that are not `step` come from printing an even time with too few digits: 1.25 s in whole
    seconds is 0, 1, 2, 4, 5, 6, 8, 9, 10, 12. Such steps are spread evenly over the whole record. One or two of them
    show nothing: they are lines that are missing, or there twice."""
    places = np.round(diffs / step)
    odd = np.flatnonzero(places != 1)
    if len(odd) < 3 or np.any(np.abs(places[odd] - 1) != 1) or len(set(places[odd])) > 1:
        return False
    apart = np.diff(odd)                # (one more or less than on average, as x.5 may be rounded either way)
    return bool(apart.max() - apart.min() <= 2 and max(odd[0], len(diffs) - 1 - odd[-1]) <= apart.max() + 1)


def _even_places(times: np.ndarray, steps: np.ndarray, hint: float | None = None) -> tuple[float, np.ndarray]:
    """The sample interval, and the place of each row in an evenly sampled record: 0, 1, 2 ... unless rows are
    missing. Refuses what is not evenly sampled. `steps`: the resolution of each time. `hint`: the sample interval
    that the file states."""
    n = len(times)
    diffs = np.diff(times)
    if times[-1] <= times[0] or np.any(diffs < 0):
        raise ImportFormatError("CSV time column does not increase evenly")
    rounding = (steps[:-1] + steps[1:]) / 2

    def fits(places: np.ndarray, dt: float) -> bool:
        off = np.abs(times - (times[0] + places * dt))
        ends = max(steps[0], steps[-1]) / 2
        return bool(np.all(off <= steps / 2 + ends + 0.05 * dt)
                    and np.all(np.abs(diffs - np.diff(places) * dt) <= rounding + 0.1 * dt))

    places = np.arange(n)
    dt = float(times[-1] - times[0]) / (n - 1)
    step = float(np.median(diffs))
    # Printed with no more digits than one step needs, a line that is missing looks like rounding.
    on_steps = (step > 0 and float(np.max(steps)) <= 1.01 * step
                and bool(np.all(np.abs(diffs - np.round(diffs / step) * step) <= 0.02 * step)))
    irregular = on_steps and bool(np.any(np.round(diffs / step) != 1))
    if hint is not None and irregular and abs(hint - step) > 1e-3 * step and fits(places, hint):
        irregular = False                                   # the file itself says how far apart the samples are
    if irregular and not _is_rounding(diffs, step):
        if np.any(np.round(diffs / step) == 0):
            raise ImportFormatError("CSV time column has the same time twice, so it does not increase evenly")
    elif fits(places, dt):
        return dt, places
    if step > 0 and float(np.max(steps)) <= 1.01 * step:
        missing = np.maximum(1, np.round(diffs / step).astype(np.int64))
        places = np.concatenate([[0], np.cumsum(missing)])
        dt = float(times[-1] - times[0]) / int(places[-1])
        if places[-1] < 2 * n and fits(places, dt):
            return dt, places
    raise ImportFormatError("CSV time column is not evenly spaced: a capture needs one fixed sample rate")


def _build_capture(
    time_texts: list[str],
    times_s: np.ndarray,
    time_scale: float,
    channels: dict[int, np.ndarray],
    *,
    units: dict[int, str] | None = None,
    interval_hint: float | None = None,
    trig_hint: int | None = None,
    vdiv_hints: dict[int, float] | None = None,
    voff_hints: dict[int, float] | None = None,
    keep: frozenset[int] = frozenset(),
    exact: bool = False,
    timestamp: datetime,
) -> Capture:
    """`keep`: channels that the file names, and which stay even without a single number. `exact`: the times are
    counted, not rounded."""
    readable = {ch for ch, volts in channels.items() if np.isfinite(volts).any()}
    channels = {ch: volts for ch, volts in channels.items() if ch in readable or readable and ch in keep}
    if not channels:
        raise ImportFormatError("CSV file contains no waveform channel columns")
    if len(times_s) < 2:
        raise ImportFormatError(f"CSV file has too few samples ({len(times_s)}) to determine sample rate")

    steps = np.zeros(len(times_s)) if exact else _printed_steps(time_texts, times_s, time_scale)
    dt, places = _even_places(times_s, steps, interval_hint)
    if interval_hint is not None and interval_hint > 0:
        uncertain = (steps[0] + steps[-1]) / 2 / int(places[-1])
        if abs(interval_hint - dt) <= max(0.01 * dt, uncertain):
            dt = interval_hint              # the same, and not rounded
    srate = 1.0 / dt
    if not math.isfinite(srate):
        raise ImportFormatError(f"invalid sample rate computed from CSV: {srate!r}")
    trig_idx = int(trig_hint) if trig_hint is not None else int(round(-float(times_s[0]) * srate))

    traces: dict[int, Trace] = {}
    for ch, column in sorted(channels.items()):
        volts = np.full(int(places[-1]) + 1, np.nan)
        volts[places] = column
        traces[ch] = Trace(
            channel=ch,
            volts=volts,
            srate=float(srate),
            vdiv=float((vdiv_hints or {}).get(ch) or _estimate_vdiv(volts)),
            offset=float((voff_hints or {}).get(ch, 0.0)),
            trigger_offset=trig_idx,
            unit=(units or {}).get(ch, "V"),
        )
    return Capture(traces=traces, triggered=True, timestamp=timestamp, fresh=None)


def _cell(row: list[str], col: int, *, decimal_comma: bool = False) -> float:
    value = _try_float(row[col], decimal_comma=decimal_comma) if col < len(row) else None
    return math.nan if value is None else value


def _common_settings(vendor: str, dialect: str, path: Path, cap: Capture) -> dict[str, str]:
    first = next(iter(cap.traces.values()))
    settings = {
        "Vendor": vendor,
        "Import format": f"csv ({dialect})",
        "Source file": path.name,
        ":TIMebase:SCALe": f"{(len(first.volts) / first.srate) / 10.0:.6g}",
    }
    for ch, tr in cap.traces.items():
        settings[f":CHANnel{ch}:DISPlay"] = "ON"
        settings[f":CHANnel{ch}:SCALe"] = f"{tr.vdiv:.6g}"
    return settings


# ---- dialects ------------------------------------------------------------------------------------

def _rows_with_time(rows: list[list[str]], at: int, *, decimal_comma: bool = False) -> list[tuple[float, list[str]]]:
    """The rows with a number in column `at`. A sample without its time is refused: without its row, the others
    would move together."""
    kept: list[tuple[float, list[str]]] = []
    lost: list[str] | None = None
    for row in rows:
        text = row[at] if at < len(row) else ""
        if (value := _try_float(text, decimal_comma=decimal_comma)) is not None:
            if lost is not None:
                break
            kept.append((value, row))
        elif _NO_READING_RE.fullmatch(text.strip()) and len(row) > at + 1 and any(
                _try_float(cell, decimal_comma=decimal_comma) is not None for cell in row[at + 1:]):
            lost = row
    if lost is not None:
        raise ImportFormatError(f"CSV row {','.join(lost)!r} has no time: its place in the capture is not known")
    return kept


def _parse_rigol_csv(rows: list[list[str]], path: Path, ts: datetime, *, decimal_comma: bool = False) -> ImportedCapture:
    """Rigol DS/MSO/DHO CSV dialect:
    Row 0: X,CH1,CH2,Start,Increment
    Row 1: Sequence,Volt,Volt,-2.500000e-03,1.250000e-06
    Row 2+: 0,0.012,-1.65,...
    """
    hdr = [c.strip() for c in rows[0]]
    sub = [c.strip() for c in rows[1]] if len(rows) > 1 else []
    low_hdr = [c.lower() for c in hdr]
    start_idx = low_hdr.index("start")
    inc_idx = low_hdr.index("increment")
    start_s = _try_float(sub[start_idx], decimal_comma=decimal_comma) if start_idx < len(sub) else None
    inc_s = _try_float(sub[inc_idx], decimal_comma=decimal_comma) if inc_idx < len(sub) else None
    if inc_s is None or inc_s <= 0:
        raise ImportFormatError("Rigol CSV missing valid Increment value in row 2")
    if start_s is None:
        start_s = 0.0

    cols = [idx for idx in range(1, min(start_idx, inc_idx)) if hdr[idx]]
    if not cols:
        raise ImportFormatError("Rigol CSV contains no channel columns between X and Start")
    notes: list[str] = []
    numbers = _number_channels([hdr[idx] for idx in cols], notes)
    units = {ch: _column_unit(hdr[idx], sub[idx] if idx < len(sub) else "", "", notes) for idx, ch in zip(cols, numbers)}

    data = _rows_with_time(rows[2:], 0, decimal_comma=decimal_comma)
    if not data:
        raise ImportFormatError("Rigol CSV contains no numeric sample rows")
    x = np.asarray([value for value, _ in data], dtype=np.float64)
    channels = {ch: np.asarray([_cell(row, idx, decimal_comma=decimal_comma) for _, row in data],
                               dtype=np.float64) * units[ch][1] for idx, ch in zip(cols, numbers)}
    below = sub[0] if sub else ""
    # The X column counts the samples. If its unit is one of time, it is the time itself.
    in_time = _TIME_UNITS.get(plain_unit(below.strip("()[] ")).lower())
    if in_time is None and any(word not in _TIME_REMARKS and word not in _TIME_WORDS for word in _words(below)):
        raise ImportFormatError(f"unknown unit {below!r} of the X column in the Rigol CSV (expected Sequence)")
    cap = _build_capture([row[0] for _, row in data], start_s + x * inc_s if in_time is None else x * in_time,
                         in_time or 1.0, channels, units={ch: unit for ch, (unit, _) in units.items()},
                         interval_hint=inc_s, exact=in_time is None, timestamp=ts,
                         keep=frozenset(ch for idx, ch in zip(cols, numbers) if _channel_number(hdr[idx]) == ch))
    return with_notes(ImportedCapture(capture=cap, settings=_common_settings("Rigol", "rigol", path, cap), format="csv",
                                      source_path=path), notes)


def _parse_tektronix_inline_csv(rows: list[list[str]], path: Path, ts: datetime, *,
                                decimal_comma: bool = False) -> ImportedCapture:
    """Tektronix 5-column inline CSV dialect:
    Record Length,2.500000e+03,Points,-1.250000e-03,0.00000
    Sample Interval,1.000000e-06,s,-1.249000e-03,0.01257
    ...
    ,,,-1.240000e-03,0.12533
    """
    meta: dict[str, str] = {}
    for row in rows:
        if len(row) >= 2 and row[0].strip():
            meta[row[0].strip().lower()] = row[1].strip()
    data = _rows_with_time(rows, 3, decimal_comma=decimal_comma)
    if len(data) < 2:
        raise ImportFormatError("Tektronix inline CSV has fewer than 2 sample points")

    def number(key: str) -> float | None:
        return _try_float(meta.get(key, ""), decimal_comma=decimal_comma)

    time_scale = _time_scale("", meta.get("horizontal units", ""))
    interval = number("sample interval")
    trig_pt = number("trigger point")
    ch_num = _channel_number(meta.get("source", "CH1")) or 1
    notes: list[str] = []
    unit, scale = _column_unit("", "", meta.get("vertical units", ""), notes)
    vdiv = number("vertical scale")
    voff = number("vertical offset") or 0.0
    cap = _build_capture(
        [row[3] for _, row in data],
        np.asarray([t for t, _ in data], dtype=np.float64) * time_scale,
        time_scale,
        {ch_num: np.asarray([_cell(row, 4, decimal_comma=decimal_comma) for _, row in data], dtype=np.float64) * scale},
        units={ch_num: unit},
        interval_hint=interval * time_scale if interval is not None else None,
        trig_hint=int(round(trig_pt)) if trig_pt is not None else None,
        vdiv_hints={ch_num: vdiv * scale} if (vdiv is not None and vdiv > 0) else None,
        voff_hints={ch_num: voff * scale},
        timestamp=ts,
    )
    settings = _common_settings("Tektronix", "tektronix", path, cap)
    if meta.get("model number") or meta.get("model"):
        settings["Model"] = meta.get("model number") or meta["model"]
    if meta.get("horizontal scale"):
        settings[":TIMebase:SCALe"] = meta["horizontal scale"]
    return with_notes(ImportedCapture(capture=cap, settings=settings, format="csv", source_path=path), notes)


_FLUKE_TIME_RE = re.compile(r"([A-D]) time_s")


def _parse_fluke_csv(rows: list[list[str]], path: Path, ts: datetime) -> ImportedCapture:
    """What `metrideck fluke capture --csv` writes: "A time_s,A [V],A min [V],A max [V],B time_s,B [mV]". Each input has
    its own times, and may have fewer rows than the others."""
    header = [c.strip() for c in rows[0]]
    starts = [i for i, label in enumerate(header) if _FLUKE_TIME_RE.fullmatch(label)]
    notes: list[str] = []
    traces: dict[int, Trace] = {}
    for start, end in zip(starts, [*starts[1:], len(header)]):
        letter = header[start][0]
        ch = ord(letter) - ord("A") + 1
        columns = {label.split(" [")[0]: at for at, label in enumerate(header[start:end], start)}
        if ch in traces or letter not in columns:
            raise ImportFormatError(f"{path.name}: the columns of input {letter} are not those of MetriDeck's Fluke CSV")
        unit, scale = _column_unit(header[columns[letter]], "", "", notes)
        columns = {label: at - start for label, at in columns.items()}
        data = _rows_with_time([row[start:end] for row in rows[1:]], 0)
        cap = _build_capture([row[0] for _, row in data], np.asarray([t for t, _ in data], dtype=np.float64), 1.0,
                             {ch: np.asarray([_cell(row, columns[letter]) for _, row in data], dtype=np.float64) * scale},
                             units={ch: unit}, keep=frozenset((ch,)), timestamp=ts)
        trace = cap.traces[ch]
        sides = [columns.get(f"{letter} {side}") for side in ("min", "max")]
        if None not in sides:
            if len(trace.volts) != len(data):
                raise ImportFormatError(f"{path.name}: rows of input {letter} are missing")
            trace = replace(trace, envelope=tuple(
                np.asarray([_cell(row, at) for _, row in data], dtype=np.float64) * scale for at in sides))
        traces[ch] = trace
    cap = Capture(traces=traces, triggered=True, timestamp=ts, fresh=None)
    return with_notes(ImportedCapture(capture=cap, settings=_common_settings("Fluke", "metrideck fluke", path, cap),
                                      format="csv", source_path=path), notes)


def _is_data_row(cells: list[str], *, decimal_comma: bool) -> bool:
    return (len(cells) >= 2 and _try_float(cells[0], decimal_comma=decimal_comma) is not None
            and any(_try_float(c, decimal_comma=decimal_comma) is not None for c in cells[1:]))


def _is_row_without_reading(cells: list[str], *, decimal_comma: bool) -> bool:
    """A time, and nothing but missing or overloaded readings: a sample all the same."""
    return (len(cells) >= 2 and _try_float(cells[0], decimal_comma=decimal_comma) is not None
            and all(_NO_READING_RE.fullmatch(c.strip()) for c in cells[1:]))


def _delimiter(lines: list[str]) -> tuple[str, bool]:
    """The character between the columns, and whether the numbers may have a decimal comma. Only the lines that start with
    a number count: headings, remarks and a last line of text may hold any character."""
    numeric = [ln for ln in lines if re.match(r"\s*\"?[+-]?[.,]?\d", ln)]
    sample = (numeric or lines)[:: max(1, len(numeric or lines) // 400)]
    for delimiter in (";", "\t"):
        if 2 * sum(delimiter in ln for ln in sample) > len(sample):
            return delimiter, True
    return ",", False


def _is_remark(cells: list[str]) -> bool:
    return cells[0].startswith(("#", "//")) or not any(cells[1:])


def _is_unit(cell: str) -> bool:
    return plain_unit(cell.strip("()[] ")).lower() in _TIME_UNITS


def _find_header(above: list[list[str]], width: int, *, decimal_comma: bool) -> int | None:
    """Which row above the numbers names the columns. Refuses a first column that is something else than time."""
    rows = [i for i, cells in enumerate(above) if len(cells) >= 2 and (not _is_remark(cells) or _time_heading(cells[0]))]
    for back, i in enumerate(reversed(rows[-3:])):
        first, others = above[i][0], [c for c in above[i][1:] if c]
        if not others:
            continue
        heading = _time_heading(first)
        numbers = [_try_float(c, decimal_comma=decimal_comma) for c in others]
        if heading is not None and numbers[0] is None:
            over = above[rows[rows.index(i) - 1]] if rows.index(i) else []
            if len(over) == len(above[i]) and _is_unit(first) and _time_heading(over[0]) and not _is_unit(over[0]) and (
                    _try_float(over[1], decimal_comma=decimal_comma) is None):
                return rows[rows.index(i) - 1]              # "ms,mV" under "Time,CH1": the row of units
            return i
        if back == 0 and heading is not None and not heading[1] and len(others) == width - 1 and all(
                n is not None and n == int(n) and 1 <= n <= 64 for n in numbers):
            return i                                        # "Time (ms),1,2": the channels have only their number
        if back == 0 and all(_channel_number(c) is not None for c in others) and numbers[0] is None:
            if not first:
                return i                                    # ",CH3,CH4"
            raise ImportFormatError(f"the first column of the CSV is {first!r}, not a time: name it Time (s)")
    return None


def import_csv_capture(path: str | Path) -> ImportedCapture:
    """Parse Rigol, Siglent, Tektronix, or generic/MetriDeck CSV waveform files."""
    p = Path(path)
    if not p.is_file():
        raise ImportFormatError(f"CSV file not found: {p}")
    try:
        raw_text = _read_text(p)
    except OSError as exc:
        raise ImportFormatError(f"could not read CSV file {p}: {exc}") from exc

    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        raise ImportFormatError(f"CSV file is empty: {p.name}")

    delimiter, decimal_comma = _delimiter(lines)
    rows = [r for r in csv.reader(lines, delimiter=delimiter) if any(cell.strip() for cell in r)]
    if len(rows) < 2:
        raise ImportFormatError(f"CSV file has too few rows: {p.name}")

    ts = datetime.fromtimestamp(p.stat().st_mtime).astimezone()

    # 1. Rigol CSV dialect: row 0 contains "Start" and "Increment"
    first_low = [c.strip().lower() for c in rows[0]]
    if "start" in first_low and "increment" in first_low:
        return _parse_rigol_csv(rows, p, ts, decimal_comma=decimal_comma)

    if _FLUKE_TIME_RE.fullmatch(rows[0][0].strip()):
        return _parse_fluke_csv(rows, p, ts)

    # 2. Tektronix 5-column inline CSV dialect (columns 0-1 metadata, columns 3-4 numeric time/volts)
    if len(rows[0]) >= 5 and _is_data_row(rows[0][3:5], decimal_comma=decimal_comma) or (
            len(rows[0]) >= 5 and _is_row_without_reading(rows[0][3:5], decimal_comma=decimal_comma)):
        if any(k in rows[0][0].strip().lower() for k in ("record length", "sample interval", "trigger", "model")):
            return _parse_tektronix_inline_csv(rows, p, ts, decimal_comma=decimal_comma)

    # 3. Siglent / Tektronix header block / generic: metadata lines, the column labels, perhaps a row of units
    #    (Siglent: "Second,Volt" / "Time,C1,C2"; MetriDeck: "time_from_trigger,ch1,ch2"; generic: "time_s,volts")
    data_start = next((i for i, row in enumerate(rows) if _is_data_row(row, decimal_comma=decimal_comma)), None)
    if data_start is None:
        raise ImportFormatError(f"no numeric waveform data rows found in {p.name}")
    data_width = len(rows[data_start])
    while data_start and _is_row_without_reading(rows[data_start - 1], decimal_comma=decimal_comma):
        data_start -= 1                                     # overloaded from the first sample on
    lead = rows[data_start - 1] if data_start else []
    if data_start and len(lead) == data_width and lead[0].strip().lower() in ("", "nan") and all(
            _try_float(c, decimal_comma=decimal_comma) is not None for c in lead[1:]) and (
            any(len(row) == data_width for row in rows[:data_start - 1])       # below the labels it is a sample, and
            or not all(c.strip().isdigit() and 1 <= int(c) <= 64 for c in lead[1:])):      # without any ("",1,2) a label
        raise ImportFormatError(f"CSV row {','.join(lead)!r} has no time: its place in the capture is not known")
    above = [[c.strip() for c in row] for row in rows[:data_start]]
    header_at = _find_header(above, data_width, decimal_comma=decimal_comma)
    header = above[header_at] if header_at is not None else None
    below = next((cells for cells in above[header_at + 1:] if not _is_remark(cells)), []) if header_at is not None else []

    meta: dict[str, str] = {}
    meta_rows: dict[str, list[str]] = {}
    vendor = "Generic"
    for cells in above[:header_at]:
        if len(cells) < 2 or not cells[0]:
            continue
        key = cells[0].rstrip(" :=").lower()
        meta[key] = cells[1]
        meta_rows[key] = cells[1:]
        if "siglent" in key or "siglent" in cells[1].lower():
            vendor = "Siglent"
        elif "tektronix" in cells[1].lower() or key in ("horizontal units", "trigger point", "record length", "model number"):
            if vendor == "Generic":
                vendor = "Tektronix"
    if header is not None and header[0].lower() == "second" and any("volt" in c.lower() for c in header[1:]):
        vendor = "Siglent"

    time_scale = _time_scale(header[0], below[0] if below else "") if header is not None else 1.0
    width = len(header) if header is not None else data_width
    if any(_try_float(c, decimal_comma=decimal_comma) is not None for c in rows[data_start][width:]):
        raise ImportFormatError(f"{p.name} has more columns of numbers than headings ({data_width} and {width})")
    cols = [col for col in range(1, width) if header is None or header[col]]
    labels = [header[col] if header is not None else f"ch{col}" for col in cols]
    if header is not None and all(_channel_number(label) is None for label in labels):
        # "Second,Volt,Volt" under a row that names the channels
        for cells in reversed(above[:header_at]):
            names = [cells[col] if col < len(cells) else "" for col in cols]
            names_them = cells[0].rstrip(" :=").lower() in _NAMING_ROWS or _time_heading(cells[0])
            if names_them and any(_channel_number(n) is not None for n in names):
                labels = [name or label for name, label in zip(names, labels)]
                break
        if all(label.isdigit() for label in labels):
            labels = [f"CH{label}" for label in labels]
    notes: list[str] = []
    envelopes = _envelope_columns(labels)
    sides = {col: (cols[low], cols[high]) for col, (low, high) in ((cols[at], pair) for at, pair in envelopes.items())}
    of_a_pair = {at for pair in envelopes.values() for at in pair}
    cols = [col for at, col in enumerate(cols) if at not in of_a_pair]
    labels = [label for at, label in enumerate(labels) if at not in of_a_pair]
    numbers = _number_channels(labels, notes)
    names = _letters_are_names(labels)

    data = _rows_with_time(rows[data_start:], 0, decimal_comma=decimal_comma)
    kept = [row for _, row in data]
    if len(data) < 2:
        raise ImportFormatError(f"CSV file {p.name} contains fewer than 2 valid sample rows")

    def per_channel(key: str, pos: int) -> str:
        """A metadata line has one value for each channel, or one for all of them."""
        values = meta_rows.get(key, [])
        return values[pos] if pos < len(values) else (values[0] if len(values) == 1 else "")

    channels: dict[int, np.ndarray] = {}
    units: dict[int, str] = {}
    vdiv_hints: dict[int, float] = {}
    voff_hints: dict[int, float] = {}
    scales: dict[int, float] = {}
    for pos, (col, ch) in enumerate(zip(cols, numbers)):
        named = header[col] if header is not None else ""
        units[ch], scale = _column_unit(named, below[col] if col < len(below) else "", per_channel("vertical units", pos),
                                        notes, alone=not names)
        scales[ch] = scale
        channels[ch] = np.asarray([_cell(row, col, decimal_comma=decimal_comma) for row in kept], dtype=np.float64) * scale
        vdiv = _try_float(per_channel("vertical scale", pos), decimal_comma=decimal_comma)
        if vdiv is not None and vdiv > 0:
            vdiv_hints[ch] = vdiv * scale
        voff = _try_float(per_channel("vertical offset", pos), decimal_comma=decimal_comma)
        if voff is not None:
            voff_hints[ch] = voff * scale

    interval = _try_float(meta.get("sample interval", ""), decimal_comma=decimal_comma)
    srate_meta = _try_float(meta.get("sample rate", ""), decimal_comma=decimal_comma)
    if srate_meta is not None and srate_meta > 0:
        interval = 1.0 / srate_meta
    trig_pt = _try_float(meta.get("trigger point", ""), decimal_comma=decimal_comma)
    cap = _build_capture(
        [row[0] for row in kept],
        np.asarray([t for t, _ in data], dtype=np.float64) * time_scale,
        time_scale,
        channels,
        keep=frozenset(ch for label, ch in zip(labels, numbers) if header is not None and _channel_number(label) == ch),
        units=units,
        interval_hint=interval,
        trig_hint=int(round(trig_pt)) if trig_pt is not None else None,
        vdiv_hints=vdiv_hints,
        voff_hints=voff_hints,
        timestamp=ts,
    )
    for col, ch in zip(cols, numbers):
        if col in sides and (trace := cap.traces.get(ch)) is not None:
            if len(trace.volts) != len(kept):
                raise ImportFormatError(f"{p.name}: rows of CH{ch} are missing")
            scale = scales[ch]
            cap.traces[ch] = replace(trace, envelope=tuple(
                np.asarray([_cell(row, at, decimal_comma=decimal_comma) for row in kept], dtype=np.float64) * scale
                for at in sides[col]))
    settings = _common_settings(vendor, vendor.lower(), p, cap)
    if meta.get("model number") or meta.get("model"):
        settings["Model"] = meta.get("model number") or meta["model"]
    if labels == ["A"]:
        notes.append("the column named only A is taken for amperes")
    return with_notes(ImportedCapture(capture=cap, settings=settings, format="csv", source_path=p), notes)
