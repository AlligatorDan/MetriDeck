"""Pure-Python CSV waveform importer supporting Rigol, Siglent, Tektronix, and generic/MetriDeck dialects."""
from __future__ import annotations

import csv
import math
import re
from datetime import datetime
from pathlib import Path

import numpy as np

from ..waveform import Capture, Trace
from .types import ImportedCapture, ImportFormatError

_UNIT_SCALE: dict[str, float] = {
    "s": 1.0,
    "sec": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "ms": 1e-3,
    "us": 1e-6,
    "µs": 1e-6,
    "ns": 1e-9,
    "ps": 1e-12,
}
_CH_RE = re.compile(r"^(?:ch|c)(\d+)$", re.IGNORECASE)
_TIME_UNIT_RE = re.compile(r"\((p|n|u|µ|m)?s\)", re.IGNORECASE)
_FLOAT_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")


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


def _extract_unit_scale(header: str) -> float:
    m = _TIME_UNIT_RE.search(header or "")
    if m:
        pref = (m.group(1) or "").lower()
        return {"": 1.0, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "n": 1e-9, "p": 1e-12}[pref]
    low = (header or "").strip().lower()
    if low in _UNIT_SCALE:
        return _UNIT_SCALE[low]
    return 1.0


def _channel_number(label: str, fallback: int) -> int:
    clean = re.sub(r"\(.*?\)", "", str(label or "")).strip()
    m = _CH_RE.match(clean)
    if m:
        return int(m.group(1))
    # Match "CH1 Voltage" or "C2 (V)"
    m2 = re.search(r"(?:ch|channel|c)\s*(\d+)", clean, re.IGNORECASE)
    if m2:
        return int(m2.group(1))
    return fallback


def _estimate_vdiv(volts: np.ndarray) -> float:
    if len(volts) == 0:
        return 1.0
    span = float(np.nanmax(volts) - np.nanmin(volts))
    if not math.isfinite(span) or span <= 0:
        return 1.0
    # Fit signal cleanly inside ~6 vertical divisions
    return max(span / 6.0, 1e-6)


def _build_capture_from_columns(
    times_s: np.ndarray,
    channels: dict[int, np.ndarray],
    *,
    srate_hint: float | None = None,
    trig_hint: int | None = None,
    vdiv_hints: dict[int, float] | None = None,
    voff_hints: dict[int, float] | None = None,
    unit: str = "V",
    timestamp: datetime,
) -> Capture:
    if not channels:
        raise ImportFormatError("CSV file contains no waveform channel columns")
    n = len(times_s)
    if n < 2 and (srate_hint is None or srate_hint <= 0):
        raise ImportFormatError(f"CSV file has too few samples ({n}) to determine sample rate")

    srate = srate_hint
    if srate is None or not (math.isfinite(srate) and srate > 0):
        diffs = np.diff(times_s)
        pos = diffs[diffs > 0]
        if len(pos) == 0:
            raise ImportFormatError("CSV time column is not strictly increasing")
        dt = float(np.median(pos))
        srate = 1.0 / dt
    if not (math.isfinite(srate) and srate > 0):
        raise ImportFormatError(f"invalid sample rate computed from CSV: {srate!r}")

    if trig_hint is not None:
        trig_idx = int(trig_hint)
    elif len(times_s) > 0:
        trig_idx = int(round(-float(times_s[0]) * srate))
    else:
        trig_idx = 0

    traces: dict[int, Trace] = {}
    for ch, volts in sorted(channels.items()):
        arr = np.asarray(volts, dtype=np.float64)
        vd = (vdiv_hints or {}).get(ch) or _estimate_vdiv(arr)
        vo = (voff_hints or {}).get(ch, 0.0)
        traces[ch] = Trace(
            channel=ch,
            volts=arr,
            srate=float(srate),
            vdiv=float(vd),
            offset=float(vo),
            trigger_offset=trig_idx,
            unit=unit,
        )
    return Capture(traces=traces, triggered=True, timestamp=timestamp, fresh=None)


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

    ch_cols: list[tuple[int, int]] = []
    for idx in range(1, min(start_idx, inc_idx)):
        label = hdr[idx]
        if label:
            ch_cols.append((idx, _channel_number(label, len(ch_cols) + 1)))
    if not ch_cols:
        raise ImportFormatError("Rigol CSV contains no channel columns between X and Start")

    seq_vals: list[float] = []
    ch_data: dict[int, list[float]] = {ch: [] for _, ch in ch_cols}
    for row in rows[2:]:
        if not row or len(row) <= ch_cols[-1][0]:
            continue
        x_val = _try_float(row[0])
        if x_val is None:
            continue
        vals: list[float | None] = [_try_float(row[col]) for col, _ in ch_cols]
        if any(v is None for v in vals):
            continue
        seq_vals.append(x_val)
        for (_, ch), v in zip(ch_cols, vals):
            ch_data[ch].append(float(v))  # type: ignore[arg-type]

    if not seq_vals:
        raise ImportFormatError("Rigol CSV contains no numeric sample rows")
    times = start_s + np.asarray(seq_vals, dtype=np.float64) * inc_s
    channels = {ch: np.asarray(vs, dtype=np.float64) for ch, vs in ch_data.items()}
    cap = _build_capture_from_columns(times, channels, srate_hint=1.0 / inc_s, timestamp=ts)
    settings = {
        "Vendor": "Rigol",
        "Import format": "csv (rigol)",
        "Source file": path.name,
        ":TIMebase:SCALe": f"{(len(times) * inc_s) / 10.0:.6g}",
    }
    for ch, tr in cap.traces.items():
        settings[f":CHANnel{ch}:DISPlay"] = "ON"
        settings[f":CHANnel{ch}:SCALe"] = f"{tr.vdiv:.6g}"
    return ImportedCapture(capture=cap, settings=settings, format="csv", source_path=path)


def _parse_tektronix_inline_csv(rows: list[list[str]], path: Path, ts: datetime) -> ImportedCapture:
    """Tektronix 5-column inline CSV dialect:
    Record Length,2.500000e+03,Points,-1.250000e-03,0.00000
    Sample Interval,1.000000e-06,s,-1.249000e-03,0.01257
    ...
    ,,,-1.240000e-03,0.12533
    """
    meta: dict[str, str] = {}
    times: list[float] = []
    volts: list[float] = []
    for row in rows:
        if len(row) >= 2 and row[0].strip():
            meta[row[0].strip().lower()] = row[1].strip()
        if len(row) >= 5:
            t = _try_float(row[3])
            v = _try_float(row[4])
            if t is not None and v is not None:
                times.append(t)
                volts.append(v)
    if len(times) < 2:
        raise ImportFormatError("Tektronix inline CSV has fewer than 2 sample points")

    inc = _try_float(meta.get("sample interval", ""))
    srate = (1.0 / inc) if (inc is not None and inc > 0) else None
    trig_pt = _try_float(meta.get("trigger point", ""))
    ch_num = _channel_number(meta.get("source", "CH1"), 1)
    vdiv = _try_float(meta.get("vertical scale", ""))
    voff = _try_float(meta.get("vertical offset", "")) or 0.0
    t_arr = np.asarray(times, dtype=np.float64)
    v_arr = np.asarray(volts, dtype=np.float64)
    cap = _build_capture_from_columns(
        t_arr,
        {ch_num: v_arr},
        srate_hint=srate,
        trig_hint=int(round(trig_pt)) if trig_pt is not None else None,
        vdiv_hints={ch_num: vdiv} if (vdiv is not None and vdiv > 0) else None,
        voff_hints={ch_num: voff},
        timestamp=ts,
    )
    settings = {
        "Vendor": "Tektronix",
        "Import format": "csv (tektronix)",
        "Source file": path.name,
    }
    if meta.get("model number") or meta.get("model"):
        settings["Model"] = meta.get("model number") or meta["model"]
    if meta.get("horizontal scale"):
        settings[":TIMebase:SCALe"] = meta["horizontal scale"]
    settings[f":CHANnel{ch_num}:DISPlay"] = "ON"
    settings[f":CHANnel{ch_num}:SCALe"] = f"{cap.traces[ch_num].vdiv:.6g}"
    return ImportedCapture(capture=cap, settings=settings, format="csv", source_path=path)


def import_csv_capture(path: str | Path) -> ImportedCapture:
    """Parse Rigol, Siglent, Tektronix, or generic/MetriDeck CSV waveform files."""
    p = Path(path)
    if not p.is_file():
        raise ImportFormatError(f"CSV file not found: {p}")
    try:
        raw_text = p.read_text(encoding="utf-8-sig", errors="replace")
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

    # 3. Scan metadata preamble (Siglent / Tektronix header block / generic header) until data header or numeric rows
    meta: dict[str, str] = {}
    meta_rows: dict[str, list[str]] = {}
    vendor = "Generic"
    header_row: list[str] | None = None
    data_start = 0

    for idx, row in enumerate(rows):
        cells = [c.strip() for c in row]
        # Pure numeric data row?
        if len(cells) >= 2 and _try_float(cells[0], decimal_comma=decimal_comma) is not None and _try_float(cells[1], decimal_comma=decimal_comma) is not None:
            data_start = idx
            break
        low = [c.lower() for c in cells]
        # Known data table header rows (Siglent: "Second,Volt" / "Time,C1,C2", MetriDeck: "time_from_trigger,ch1,ch2", Generic: "time_s,volts")
        if cells and (
            low[0] in ("second", "time", "time_s", "time_from_trigger", "t", "time (s)", "time (ms)", "time (us)", "time (µs)", "time (ns)")
            or low[0].startswith("time")
            or (low[0] == "x" and len(cells) >= 2 and low[1].startswith(("ch", "c", "volt")))
        ):
            header_row = cells
            data_start = idx + 1
            if low[0] == "second" and any("volt" in c for c in low[1:]):
                vendor = "Siglent"
            # Skip optional unit row right below header (e.g. "s,V,V")
            if data_start < len(rows):
                nxt = [c.strip() for c in rows[data_start]]
                if nxt and _try_float(nxt[0], decimal_comma=decimal_comma) is None:
                    data_start += 1
            break
        # Metadata key/value line (retain all columns for multi-channel per-column scale/offset, M4)
        if len(cells) >= 2 and cells[0]:
            key = cells[0].rstrip(":").strip().lower()
            meta[key] = cells[1]
            meta_rows[key] = cells[1:]
            if "siglent" in key or "siglent" in cells[1].lower():
                vendor = "Siglent"
            elif "tektronix" in cells[1].lower() or key in ("horizontal units", "trigger point", "record length", "model number"):
                if vendor == "Generic":
                    vendor = "Tektronix"

    if data_start >= len(rows):
        raise ImportFormatError(f"no numeric waveform data rows found in {p.name}")

    time_scale = _extract_unit_scale(header_row[0]) if header_row else 1.0
    # Determine channel numbers from header or metadata
    first_data = [c.strip() for c in rows[data_start]]
    n_cols = len(first_data)
    if n_cols < 2:
        raise ImportFormatError(f"CSV data rows must have at least 2 columns (time + channel) in {p.name}")

    ch_indices: list[tuple[int, int]] = []
    if header_row and len(header_row) >= 2:
        default_ch = _channel_number(meta.get("source", ""), 1) if "source" in meta else 1
        for col in range(1, len(header_row)):
            if not header_row[col]:
                continue
            ch_num = _channel_number(header_row[col], default_ch if col == 1 else col)
            while any(existing == ch_num for _, existing in ch_indices):
                ch_num += 1
            ch_indices.append((col, ch_num))
    else:
        for col in range(1, n_cols):
            ch_indices.append((col, col))

    times: list[float] = []
    ch_lists: dict[int, list[float]] = {ch: [] for _, ch in ch_indices}
    for row in rows[data_start:]:
        if len(row) < 2:
            continue
        t_val = _try_float(row[0], decimal_comma=decimal_comma)
        if t_val is None:
            continue
        vals: list[float | None] = [
            _try_float(row[col], decimal_comma=decimal_comma) if col < len(row) else None
            for col, _ in ch_indices
        ]
        if any(v is None for v in vals):
            continue
        times.append(t_val * time_scale)
        for (_, ch), v in zip(ch_indices, vals):
            ch_lists[ch].append(float(v))  # type: ignore[arg-type]

    if len(times) < 2:
        raise ImportFormatError(f"CSV file {p.name} contains fewer than 2 valid sample rows")

    inc = _try_float(meta.get("sample interval", ""), decimal_comma=decimal_comma)
    srate_meta = _try_float(meta.get("sample rate", ""), decimal_comma=decimal_comma)
    srate_hint = srate_meta if (srate_meta and srate_meta > 0) else ((1.0 / inc) if (inc and inc > 0) else None)
    trig_pt = _try_float(meta.get("trigger point", ""), decimal_comma=decimal_comma)

    # Support per-channel Vertical Scale / Vertical Offset columns when present (M4)
    vdiv_hints: dict[int, float] = {}
    voff_hints: dict[int, float] = {}
    vd_cols = meta_rows.get("vertical scale", [])
    vo_cols = meta_rows.get("vertical offset", [])
    for pos, (_col, ch) in enumerate(ch_indices):
        raw_vd = vd_cols[pos] if pos < len(vd_cols) else (vd_cols[0] if len(vd_cols) == 1 else "")
        vd_val = _try_float(raw_vd, decimal_comma=decimal_comma)
        if vd_val is not None and vd_val > 0:
            vdiv_hints[ch] = vd_val
        raw_vo = vo_cols[pos] if pos < len(vo_cols) else (vo_cols[0] if len(vo_cols) == 1 else "")
        vo_val = _try_float(raw_vo, decimal_comma=decimal_comma)
        if vo_val is not None:
            voff_hints[ch] = vo_val

    t_arr = np.asarray(times, dtype=np.float64)
    ch_arrays = {ch: np.asarray(vs, dtype=np.float64) for ch, vs in ch_lists.items()}

    cap = _build_capture_from_columns(
        t_arr,
        ch_arrays,
        srate_hint=srate_hint,
        trig_hint=int(round(trig_pt)) if trig_pt is not None else None,
        vdiv_hints=vdiv_hints or None,
        voff_hints=voff_hints or None,
        timestamp=ts,
    )
    dialect = vendor.lower()
    settings = {
        "Vendor": vendor,
        "Import format": f"csv ({dialect})",
        "Source file": p.name,
    }
    if meta.get("model number") or meta.get("model"):
        settings["Model"] = meta.get("model number") or meta["model"]
    t_span = float(t_arr[-1] - t_arr[0])
    if t_span > 0:
        settings[":TIMebase:SCALe"] = f"{t_span / 10.0:.6g}"
    for ch, tr in cap.traces.items():
        settings[f":CHANnel{ch}:DISPlay"] = "ON"
        settings[f":CHANnel{ch}:SCALe"] = f"{tr.vdiv:.6g}"
    return ImportedCapture(capture=cap, settings=settings, format="csv", source_path=p)
