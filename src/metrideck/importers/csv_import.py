"""Pure-Python CSV waveform importer supporting Rigol, Siglent, Tektronix, and generic/MetriDeck dialects.

A capture is samples at one fixed rate, so a file whose time column does not say that is refused rather than
closed up. A sample that is no number (blank, NaN, overload) stays in its place as NaN.
"""
from __future__ import annotations

import csv
import math
import re
from datetime import datetime
from pathlib import Path

import numpy as np

from ..waveform import Capture, Trace
from .types import ImportedCapture, ImportFormatError

_TIME_UNITS: dict[str, float] = {
    "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
    "ms": 1e-3, "msec": 1e-3, "us": 1e-6, "usec": 1e-6, "ns": 1e-9, "nsec": 1e-9, "ps": 1e-12,
    "min": 60.0, "minutes": 60.0,
}
_UNIT_WORDS = {"volt": "V", "volts": "V", "voltage": "V", "amp": "A", "amps": "A", "ampere": "A", "amperes": "A",
               "watt": "W", "watts": "W", "ohm": "Ω", "ohms": "Ω"}
_SCALED_UNITS = ("V", "A", "W", "Ω", "Hz", "F", "H", "s")
_PLAIN_UNITS = ("dB", "dBV", "dBm", "%", "°C", "K", "Pa")
_PREFIXES = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9}
_BRACKET_RE = re.compile(r"[(\[]\s*([^)\]]*?)\s*[)\]]")
_CH_RE = re.compile(r"(?<![a-z])(?:channel|chan|ch|c)[\s_]*(\d+)", re.IGNORECASE)
_CH_LETTER_RE = re.compile(r"^\s*(?:channel|chan|ch)[\s_]+([A-H])\b", re.IGNORECASE)
_TIME_LABEL_RE = re.compile(r"^(?:time\b.*|time_.*|t|x|seconds?|secs?)$", re.IGNORECASE)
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

def _plain_unit(text: str) -> str:
    """Both characters that look like µ become u."""
    return text.strip().replace("µ", "u").replace("μ", "u")


def _time_scale(label: str, below: str) -> float:
    """Seconds for one unit of the time column, from its label ("Time (ms)", "time_ms") or the unit under it."""
    brackets = _BRACKET_RE.findall(label)
    if not brackets:
        tail = re.split(r"[\s_/,]+", _plain_unit(label).lower())[-1]
        if tail in _TIME_UNITS:
            return _TIME_UNITS[tail]
        brackets = _BRACKET_RE.findall(below)
        if not brackets:
            return _TIME_UNITS.get(_plain_unit(below).lower(), 1.0)
    for text in reversed(brackets):                         # "Time (relative) (s)"
        if (unit := _plain_unit(text).lower()) in _TIME_UNITS:
            return _TIME_UNITS[unit]
    raise ImportFormatError(f"unknown time unit {brackets[-1]!r} in the CSV (use s, ms, µs, ns or ps)")


def _amplitude_unit(text: str) -> tuple[str, float] | None:
    """"mV" -> ("V", 0.001). None: not a unit."""
    unit = _plain_unit(text)
    unit = _UNIT_WORDS.get(unit.lower(), unit)
    if unit in _SCALED_UNITS or unit in _PLAIN_UNITS:
        return unit, 1.0
    base = _UNIT_WORDS.get(unit[1:].lower(), unit[1:])
    if unit[:1] in _PREFIXES and base in _SCALED_UNITS:
        return base, _PREFIXES[unit[0]]
    return None


def _column_unit(label: str, below: str, declared: str) -> tuple[str, float]:
    """The unit of a channel column: in its label, in the row under it, or in a "Vertical Units" line."""
    candidates = [m.group(1) for m in _BRACKET_RE.finditer(label)]
    if re.match(r"(?:value|ch\d+)_", label, re.IGNORECASE):
        candidates.append(label.rpartition("_")[2])
    candidates.append(label)
    bracket = _BRACKET_RE.search(below)
    candidates += [bracket.group(1) if bracket else below, declared]
    for text in candidates:
        if text and (found := _amplitude_unit(text)) is not None:
            return found
    return "V", 1.0


# ---- channels ------------------------------------------------------------------------------------

def _channel_number(label: str) -> int | None:
    name = _BRACKET_RE.sub("", str(label or ""))
    if m := _CH_RE.search(name):
        return int(m.group(1))
    if m := _CH_LETTER_RE.match(name):
        return ord(m.group(1).upper()) - ord("A") + 1
    return None


def _number_channels(labels: list[str]) -> list[int]:
    """The number in each label, and the lowest free one for a label without its own (MATH, "volts")."""
    numbers: list[int | None] = []
    for label in labels:
        number = _channel_number(label)
        numbers.append(number if number not in numbers else None)
    taken = {n for n in numbers if n is not None}
    for i, number in enumerate(numbers):
        if number is None:
            numbers[i] = next(n for n in range(1, len(labels) + len(taken) + 2) if n not in taken)
            taken.add(numbers[i])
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
    size = np.abs(times) / scale
    with np.errstate(divide="ignore"):
        first = np.where(size > 0, np.floor(np.log10(np.where(size > 0, size, 1.0))), finest)
    steps = np.maximum(10.0 ** (first - digits + 1), 10.0 ** finest) * scale
    return steps + 2e-7 * float(np.max(np.abs(times)))          # some programs compute the column in float32


def _even_places(times: np.ndarray, steps: np.ndarray) -> tuple[float, np.ndarray]:
    """The sample interval, and the place of each row in an evenly sampled record: 0, 1, 2 ... unless rows are
    missing. Refuses what is not evenly sampled. `steps`: the resolution of each time."""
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
    if fits(places, dt):
        return dt, places
    step = float(np.median(diffs))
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
    timestamp: datetime,
) -> Capture:
    channels = {ch: volts for ch, volts in channels.items() if np.isfinite(volts).any()}
    if not channels:
        raise ImportFormatError("CSV file contains no waveform channel columns")
    if len(times_s) < 2:
        raise ImportFormatError(f"CSV file has too few samples ({len(times_s)}) to determine sample rate")

    steps = _printed_steps(time_texts, times_s, time_scale)
    dt, places = _even_places(times_s, steps)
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

def _parse_rigol_csv(rows: list[list[str]], path: Path, ts: datetime) -> ImportedCapture:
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
    start_s = _try_float(sub[start_idx]) if start_idx < len(sub) else None
    inc_s = _try_float(sub[inc_idx]) if inc_idx < len(sub) else None
    if inc_s is None or inc_s <= 0:
        raise ImportFormatError("Rigol CSV missing valid Increment value in row 2")
    if start_s is None:
        start_s = 0.0

    cols = [idx for idx in range(1, min(start_idx, inc_idx)) if hdr[idx]]
    if not cols:
        raise ImportFormatError("Rigol CSV contains no channel columns between X and Start")
    numbers = _number_channels([hdr[idx] for idx in cols])
    units = {ch: _column_unit(hdr[idx], sub[idx] if idx < len(sub) else "", "") for idx, ch in zip(cols, numbers)}

    data = [(x, row) for row in rows[2:] if row and (x := _try_float(row[0])) is not None]
    if not data:
        raise ImportFormatError("Rigol CSV contains no numeric sample rows")
    sequence = np.asarray([x for x, _ in data], dtype=np.float64)
    channels = {ch: np.asarray([_cell(row, idx) for _, row in data], dtype=np.float64) * units[ch][1]
                for idx, ch in zip(cols, numbers)}
    cap = _build_capture([row[0] for _, row in data], start_s + sequence * inc_s, inc_s, channels,
                         units={ch: unit for ch, (unit, _) in units.items()}, interval_hint=inc_s, timestamp=ts)
    return ImportedCapture(capture=cap, settings=_common_settings("Rigol", "rigol", path, cap), format="csv",
                           source_path=path)


def _parse_tektronix_inline_csv(rows: list[list[str]], path: Path, ts: datetime) -> ImportedCapture:
    """Tektronix 5-column inline CSV dialect:
    Record Length,2.500000e+03,Points,-1.250000e-03,0.00000
    Sample Interval,1.000000e-06,s,-1.249000e-03,0.01257
    ...
    ,,,-1.240000e-03,0.12533
    """
    meta: dict[str, str] = {}
    texts: list[str] = []
    times: list[float] = []
    volts: list[float] = []
    for row in rows:
        if len(row) >= 2 and row[0].strip():
            meta[row[0].strip().lower()] = row[1].strip()
        if len(row) >= 5 and (t := _try_float(row[3])) is not None:
            texts.append(row[3])
            times.append(t)
            volts.append(_cell(row, 4))
    if len(times) < 2:
        raise ImportFormatError("Tektronix inline CSV has fewer than 2 sample points")

    trig_pt = _try_float(meta.get("trigger point", ""))
    ch_num = _channel_number(meta.get("source", "CH1")) or 1
    unit, scale = _column_unit("", "", meta.get("vertical units", ""))
    vdiv = _try_float(meta.get("vertical scale", ""))
    voff = _try_float(meta.get("vertical offset", "")) or 0.0
    cap = _build_capture(
        texts,
        np.asarray(times, dtype=np.float64),
        1.0,
        {ch_num: np.asarray(volts, dtype=np.float64) * scale},
        units={ch_num: unit},
        interval_hint=_try_float(meta.get("sample interval", "")),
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
    return ImportedCapture(capture=cap, settings=settings, format="csv", source_path=path)


def _is_data_row(cells: list[str], *, decimal_comma: bool) -> bool:
    return (len(cells) >= 2 and _try_float(cells[0], decimal_comma=decimal_comma) is not None
            and any(_try_float(c, decimal_comma=decimal_comma) is not None for c in cells[1:]))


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

    # Detect delimiter (European semicolon with decimal commas vs tab vs standard comma, M4/L5).
    # Inspect the trailing data rows so a single stray ';' in a header comment never flips a comma CSV.
    sample = "\n".join(lines[:15])
    tail = lines[-min(10, len(lines)):]
    decimal_comma = False
    if tail and all(";" in ln for ln in tail):
        delimiter = ";"
        decimal_comma = True
    elif sample.count(",") == 0 and sample.count("\t") > 0:
        delimiter = "\t"
    else:
        delimiter = ","

    rows = [r for r in csv.reader(lines, delimiter=delimiter) if any(cell.strip() for cell in r)]
    if len(rows) < 2:
        raise ImportFormatError(f"CSV file has too few rows: {p.name}")

    ts = datetime.fromtimestamp(p.stat().st_mtime).astimezone()

    # 1. Rigol CSV dialect: row 0 contains "Start" and "Increment"
    first_low = [c.strip().lower() for c in rows[0]]
    if "start" in first_low and "increment" in first_low:
        return _parse_rigol_csv(rows, p, ts)

    # 2. Tektronix 5-column inline CSV dialect (columns 0-1 metadata, columns 3-4 numeric time/volts)
    if len(rows[0]) >= 5 and _try_float(rows[0][3]) is not None and _try_float(rows[0][4]) is not None:
        if any(k in rows[0][0].strip().lower() for k in ("record length", "sample interval", "trigger", "model")):
            return _parse_tektronix_inline_csv(rows, p, ts)

    # 3. Siglent / Tektronix header block / generic: metadata lines, the column labels, perhaps a row of units
    #    (Siglent: "Second,Volt" / "Time,C1,C2"; MetriDeck: "time_from_trigger,ch1,ch2"; generic: "time_s,volts")
    data_start = next((i for i, row in enumerate(rows) if _is_data_row(row, decimal_comma=decimal_comma)), None)
    if data_start is None:
        raise ImportFormatError(f"no numeric waveform data rows found in {p.name}")
    above = [[c.strip() for c in row] for row in rows[:data_start]]
    header_at = next((i for i in range(len(above) - 1, max(-1, len(above) - 4), -1)
                      if len(above[i]) >= 2 and _TIME_LABEL_RE.match(above[i][0])
                      and _try_float(above[i][1], decimal_comma=decimal_comma) is None), None)
    header = above[header_at] if header_at is not None else None
    below = above[header_at + 1] if header_at is not None and header_at + 1 < len(above) else []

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
    width = len(header) if header is not None else len(rows[data_start])
    cols = [col for col in range(1, width) if header is None or header[col]]
    labels = [header[col] if header is not None else f"ch{col}" for col in cols]
    if header is not None and all(_channel_number(label) is None for label in labels):
        # "Second,Volt,Volt" under a row that names the channels
        for cells in reversed(above[:header_at]):
            names = [cells[col] if col < len(cells) else "" for col in cols]
            names_them = cells[0].rstrip(" :=").lower() in _NAMING_ROWS or _TIME_LABEL_RE.match(cells[0])
            if names_them and any(_channel_number(n) is not None for n in names):
                labels = [name or label for name, label in zip(names, labels)]
                break
    numbers = _number_channels(labels)

    texts: list[str] = []
    times: list[float] = []
    kept: list[list[str]] = []
    for row in rows[data_start:]:
        t_val = _try_float(row[0], decimal_comma=decimal_comma)
        if t_val is None:
            continue
        texts.append(row[0])
        times.append(t_val * time_scale)
        kept.append(row)
    if len(times) < 2:
        raise ImportFormatError(f"CSV file {p.name} contains fewer than 2 valid sample rows")

    def per_channel(key: str, pos: int) -> str:
        """A metadata line has one value for each channel, or one for all of them."""
        values = meta_rows.get(key, [])
        return values[pos] if pos < len(values) else (values[0] if len(values) == 1 else "")

    channels: dict[int, np.ndarray] = {}
    units: dict[int, str] = {}
    vdiv_hints: dict[int, float] = {}
    voff_hints: dict[int, float] = {}
    for pos, (col, ch) in enumerate(zip(cols, numbers)):
        named = header[col] if header is not None else ""
        units[ch], scale = _column_unit(named, below[col] if col < len(below) else "", per_channel("vertical units", pos))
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
        texts,
        np.asarray(times, dtype=np.float64),
        time_scale,
        channels,
        units=units,
        interval_hint=interval,
        trig_hint=int(round(trig_pt)) if trig_pt is not None else None,
        vdiv_hints=vdiv_hints,
        voff_hints=voff_hints,
        timestamp=ts,
    )
    settings = _common_settings(vendor, vendor.lower(), p, cap)
    if meta.get("model number") or meta.get("model"):
        settings["Model"] = meta.get("model number") or meta["model"]
    return ImportedCapture(capture=cap, settings=settings, format="csv", source_path=p)
