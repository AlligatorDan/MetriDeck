"""Qt-free report export: an Excel summary workbook with native charts plus full-resolution CSVs, in one folder."""
from __future__ import annotations

import csv
import io
import json
import math
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import xlsxwriter
from xlsxwriter.exceptions import FileCreateError

from metrideck.waveform import Capture, Trace

from .. import colours
from . import analyses
from .. import quantities as qty
from .library import CaptureRecord, LcrBatchRecord, LcrSweepRecord, Library, safe_name, snapshot_sidecar
from .math_channels import MATH_IDS, all_traces, display_name, parse_defs

if TYPE_CHECKING:
    from metrideck.instruments.openlcr.workflows import BatchResult, SweepResult

SECTIONS: dict[str, tuple[str, bool]] = {
    "details": ("Capture details", True),
    "setup": ("Instrument setup (inputs, timebase, trigger)", True),
    "key_numbers": ("Key numbers per channel", True),
    "waveform_chart": ("Waveform chart per channel", True),
    "waveform_overlay": ("All channels in one chart", False),
    "analyses": ("Analysis results", True),
    "spectrum_chart": ("Spectrum chart", True),
    "links": ("Links to data files", True),
    "histogram_chart": ("Histogram chart", False),
    "full_events": ("Full event list in the workbook", False),
    "generator": ("Generator settings (Hantek only)", False),
}

_CHUNK = 100_000
DEEP_CSV_LIMIT = 500_000        # omit huge raw CSV dumps for deep (>500k pt) captures; link full-res file instead
_CHART_ROWS = 13                # 13 rows of 15 pt = a 260 px chart
# The Summary sheet prints at a fixed 90 % (Excel ignores manual page breaks under "fit to page") with every row
# 15 pt high (set, not left to the printer: 13.5 pt printed). An A4 landscape page then holds 37 rows below the
# repeated title row, a Letter page 38; 36 leaves one spare.
PRINT_SCALE = 90
_ROW_PT = 15
_PAGE_ROWS = 36
_LAST_COL = 6                   # the Summary sheet uses columns A..G
_TRACE_CHANNELS = tuple(sorted(colours.trace_colours(False)))   # the channels a scope or meter can have (1 to 4)
_FREQ_FORMAT = '[>=1000000]0,," MHz";[>=1000]0," kHz";0" Hz"'     # the axis is on decades: no '1. kHz'


def _nice_step(raw: float) -> float:
    """The 1-2-5 step at or above `raw` (0 for an empty span)."""
    if not raw > 0 or not math.isfinite(raw):
        return 0.0
    base = 10 ** math.floor(math.log10(raw))
    return next(m * base for m in (1, 2, 5, 10) if m * base >= raw * (1 - 1e-9))


def time_unit(span_s: float) -> tuple[float, str]:
    """(scale, unit) for a time axis of `span_s`: 8 ms -> (1e3, 'ms')."""
    for scale, u in ((1.0, "s"), (1e3, "ms"), (1e6, "µs"), (1e9, "ns")):
        if abs(span_s) * scale >= 1:
            return scale, u
    return 1e9, "ns"


def app_version() -> str:
    try:
        from importlib.metadata import version
        return version("metrideck")
    except Exception:  # noqa: BLE001 - running from a source tree without metadata
        return "dev"
_EXCEL_ROWS = 1_048_576
_CELL_CHARS = 32_000
# key, header (without the trace's unit), scale (value * scale is written), number format
_KEY_COLS = (("freq", "Frequency (Hz)", 1.0, "#,##0.000"), ("vpp", "Peak-to-peak", 1.0, "0.000"),
             ("vmin", "Minimum", 1.0, "0.000"), ("vmax", "Maximum", 1.0, "0.000"),
             ("duty", "Duty cycle (%)", 1.0, "0.00"), ("rise_time", "Rise time (µs)", 1e6, "0.000"))
_V_KEYS = ("vpp", "vmin", "vmax")                                  # the columns in the trace's own unit


def _key_headers(unit: str | None) -> list[str]:
    """The key-number headings with the trace unit: 'Peak-to-peak (V)' as today; plain when mixed."""
    out = []
    for key, lab, _s, _f in _KEY_COLS:
        out.append(f"{lab} ({unit})" if key in _V_KEYS and unit else lab)
    return out


def _num(settings: dict, key: str) -> float | None:
    try:
        return float(settings[key])
    except (KeyError, TypeError, ValueError):
        return None


def _onoff(v) -> str:
    return "on" if str(v).strip().upper() in ("1", "ON", "TRUE") else "off"


def setup_rows(settings: dict,
               units: dict[int, str] | None = None) -> tuple[list[tuple[str, ...]], list[tuple[str, str]]]:
    """The recorded scope setup in words: ([(setting, CH1, CH2, ...)], [(timebase/trigger setting, value)]), with CH3
    and CH4 if the scope has them. `units`: of the channels that are not in volts."""
    s, units = settings or {}, units or {}

    def ch(n: int, what: str) -> str:
        p = f":CHANnel{n}:"
        if what == "on":
            return _onoff(s[p + "DISPlay"]) if p + "DISPlay" in s else "–"
        if what == "scale":
            v = _num(s, p + "SCALe")
            return "–" if v is None else f"{qty.eng(v, units.get(n, 'V'))}/div"
        if what == "offset":
            v = _num(s, p + "OFFSet")
            return "–" if v is None else qty.eng(v, units.get(n, "V"))
        if what == "coupling":
            return str(s.get(p + "COUPling", "–")).strip().upper()
        v = _num(s, p + "PROBe")
        return "–" if v is None else f"{v:g}×"

    chans = [n for n in (1, 2, 3, 4) if n <= 2 or any(str(k).startswith(f":CHANnel{n}:") for k in s)]
    channels = [(label, *(ch(n, w) for n in chans)) for label, w in (
        ("Displayed", "on"), ("Scale", "scale"), ("Offset", "offset"), ("Coupling", "coupling"), ("Probe", "probe"))]
    other: list[tuple[str, str]] = []
    tb = _num(s, ":TIMebase:SCALe")
    if tb is not None:
        other.append(("Timebase", f"{qty.eng(tb, 's')}/div"))
    pos = _num(s, ":TIMebase:POSition")
    if pos is not None:
        other.append(("Horizontal position", qty.eng(pos, "s")))
    if ":TRIGger:TYPE" in s:
        other.append(("Trigger type", str(s[":TRIGger:TYPE"]).strip().lower()))
    src = qty.edge_trigger(s, "SOURce")
    if src:
        other.append(("Trigger source", "CH" + src[-1:] if src[-1:].isdigit() else src))
    lvl = _num({"level": qty.edge_trigger(s, "LEVel")}, "level")
    if lvl is not None:
        other.append(("Trigger level", qty.eng(lvl, "V")))
    slope = qty.edge_trigger(s, "SLOPe")
    if slope:
        other.append(("Trigger slope", {"ris": "rising", "fal": "falling", "eit": "either", "pos": "rising",
                                        "neg": "falling", "alt": "either", "rfa": "either"}.get(slope[:3].lower(), slope)))
    if ":TRIGger:MODE" in s:
        other.append(("Trigger mode", str(s[":TRIGger:MODE"]).strip().lower()))
    if ":TRIGger:SWEep" in s:
        other.append(("Trigger sweep", str(s[":TRIGger:SWEep"]).strip().lower()))
    return channels, other


_GEN_ROWS = ((":DDS:TYPE", "Shape", None), (":DDS:FREQ", "Frequency", "Hz"), (":DDS:AMP", "Amplitude", "V"),
             (":DDS:OFFSet", "Offset", "V"), (":DDS:DUTY", "Duty cycle", "%"), (":DDS:SWITch", "Output", None))


def generator_rows(settings: dict) -> list[tuple[str, str]]:
    """The generator settings in words; values that aren't numbers are kept as recorded."""
    out = []
    for key, label, u in _GEN_ROWS:
        if key not in settings:
            continue
        raw = str(settings[key]).strip()
        if key == ":DDS:SWITch":
            out.append((label, _onoff(raw)))
        elif u is None:
            out.append((label, raw.lower()))
        else:
            v = _num(settings, key)
            out.append((label, raw if v is None else qty.fmt(v, u)))
    return out


def thin_log(f: np.ndarray, a: np.ndarray, max_points: int = 2000) -> tuple[np.ndarray, np.ndarray]:
    """A spectrum thinned for a log-frequency chart: log-spaced buckets keep their strongest bin, so the
    low decades keep their detail and no peak is lost."""
    n = len(a)
    if n <= max_points:
        return f, a
    starts = np.unique(np.geomspace(1, n, max_points).astype(np.int64) - 1)
    idx = np.array([s + int(np.argmax(a[s:e])) for s, e in zip(starts, list(starts[1:]) + [n]) if e > s])
    return f[idx], a[idx]


def selection(saved: dict[str, bool]) -> dict[str, bool]:
    """The section defaults overlaid with saved choices (unknown keys dropped)."""
    out = {k: default for k, (_label, default) in SECTIONS.items()}
    for k, v in (saved or {}).items():
        if k in out:
            out[k] = bool(v)
    return out


def _cells(a: np.ndarray) -> list:
    """The values as sheet cells: a non-finite sample (NaN, inf) is left blank, which a chart shows as a gap."""
    return [v if math.isfinite(v) else None for v in np.asarray(a, dtype=float).tolist()]


def thin_minmax(t: np.ndarray, v: np.ndarray, max_points: int = 5000) -> tuple[np.ndarray, np.ndarray]:
    """Unchanged if short; else max_points // 2 buckets, each keeping its min and max in time order. A bucket's
    first non-finite sample is kept too, so a gap in the trace survives the thinning."""
    n = len(v)
    if n <= max_points:
        return t, v
    buckets = max(max_points // 2, 1)
    edges = np.linspace(0, n, buckets + 1).astype(np.int64)
    keep: list[int] = []
    for b in range(buckets):
        lo, hi = int(edges[b]), max(int(edges[b + 1]), int(edges[b]) + 1)
        seg = np.asarray(v[lo:hi], dtype=float)
        ok = np.isfinite(seg)
        if not ok.all():
            keep.append(lo + int(np.flatnonzero(~ok)[0]))
        if ok.any():
            f = np.where(ok, seg, np.nan)
            keep += [lo + int(np.nanargmin(f)), lo + int(np.nanargmax(f))]
    idx = np.unique(np.array(keep, dtype=np.int64))
    return t[idx], v[idx]


def _write_columns(path: Path, header: str, columns: list[np.ndarray]) -> None:
    n = len(columns[0])
    try:
        head = (header + "\n").encode("ascii")
    except UnicodeEncodeError:
        # a unit outside ASCII ('Ω'): Excel only reads a UTF-8 CSV when it starts with the byte-order mark
        head = b"\xef\xbb\xbf" + (header + "\n").encode("utf-8")
    with open(path, "wb") as f:
        f.write(head)
        for lo in range(0, n, _CHUNK):
            block = np.column_stack([c[lo:lo + _CHUNK] for c in columns])
            np.savetxt(f, block, fmt="%.9g", delimiter=",")


def _csv_line(fields: list[str]) -> str:
    """One CSV header record, quoted as the csv module quotes it: a field with a comma, quote, CR or LF stays
    one field. The writer's terminator is CRLF (both characters count as special, so both get quoted); only
    that trailing terminator is stripped."""
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerow(fields)
    return buf.getvalue()[:-2]


def trace_csv_header(trace: Trace) -> str:
    """The per-channel CSV header: 'time_s,volts' for a volts trace (as today), 'time_s,value_A' for a
    meter's unit. 'value_' rather than a bare unit: a header cell must not read as a number ('s')."""
    name = "volts" if trace.unit == "V" else (f"value_{trace.unit}" if trace.unit else "value")
    return _csv_line(["time_s", name, *([f"{name}_min", f"{name}_max"] if trace.envelope is not None else [])])


def write_trace_csv(path: Path, trace: Trace) -> None:
    """Every sample, no row limit: `time_s` plus the trace's unit, time relative to the trigger. Of a min/max record
    the minimum and maximum as well."""
    _write_columns(Path(path), trace_csv_header(trace), [trace.time_from_trigger, trace.volts, *(trace.envelope or ())])


def _drawn(trace: Trace) -> tuple[np.ndarray, np.ndarray]:
    """What a chart shows: the samples, or of a min/max record both ends of each pair, so no spike is lost."""
    t = trace.time_from_trigger
    if trace.envelope is None:
        return t, trace.volts
    return np.repeat(t, 2), np.column_stack(trace.envelope).ravel()


def _small(value: float, fmt: str) -> str:
    """`fmt`, or powers of ten for a number it would show as next to nothing: 120 µV is not 0.000 V."""
    return fmt if value == 0 or abs(value) >= 0.01 or not math.isfinite(value) else "0.000E+00"


def _write_text(ws, row: int, col: int, text: str) -> int:
    """`text` in as many cells below each other as it needs (a cell holds 32,767 characters). Returns the rows used."""
    parts = [text[at:at + _CELL_CHARS] for at in range(0, len(text), _CELL_CHARS)] or [""]
    for at, part in enumerate(parts):
        ws.write_string(row + at, col, part)
    return len(parts)


def _write_events_csv(path: Path, events) -> None:
    cols = [np.array([getattr(e, a) for e in events], dtype=float) for a in ("index", "time", "width", "value")]
    _write_columns(path, "index,time_s,width_s,value", cols)


def _unique_folder(reports_dir: Path, base: str) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        p = reports_dir / (base if n == 1 else f"{base}_{n}")
        try:
            p.mkdir()
            return p
        except FileExistsError:
            n += 1


class _Book:
    """Workbook plus the 'Chart data' column cursor; series are written once and referenced by the charts."""

    def __init__(self, path: Path):
        self.wb = xlsxwriter.Workbook(str(path), {"constant_memory": False})
        self.summary = self.wb.add_worksheet("Summary")
        self.data = self.wb.add_worksheet("Chart data")
        self.summary.activate()
        self.col = 0
        self.title = self.wb.add_format({"bold": True, "font_size": 16})
        self.h = self.wb.add_format({"bold": True, "font_size": 12, "bottom": 1})
        self.bold = self.wb.add_format({"bold": True})
        self.err = self.wb.add_format({"font_color": "#C00000"})
        self.link = self.wb.add_format({"font_color": "blue", "underline": 1})
        self.date = self.wb.add_format({"num_format": "yyyy-mm-dd hh:mm:ss", "align": "left"})
        self.left = self.wb.add_format({"align": "left"})
        self.nums = {}
        self.summary.set_column(0, 0, 30)
        self.summary.set_column(1, 8, 17)
        self.summary.set_landscape()
        self.summary.set_paper(9)                   # A4 (the scale also fits Letter)
        self.summary.set_default_row(_ROW_PT)       # every row the same height on every printer
        self.summary.set_print_scale(PRINT_SCALE)   # fixed: manual page breaks are kept (not with fit-to-page)
        self.summary.set_margins(0.4, 0.4, 0.5, 0.5)
        self.summary.repeat_rows(0)
        self.summary.set_footer(f"&LMetriDeck {app_version()}&RPage &P of &N")
        self.breaks: list[int] = []
        self.page_start = 1                         # row 0 (the report title) repeats on every page
        self.last_row = 0

    def num(self, fmt: str, ch: int | None = None):
        """A number format; with `ch`, on that channel's row tint (cached by format and channel)."""
        key = (fmt, ch)
        if key not in self.nums:
            props = {"num_format": fmt}
            if _light(ch):
                props["bg_color"] = _row_tint(ch)
            self.nums[key] = self.wb.add_format(props)
        return self.nums[key]

    def _cached(self, key, props: dict):
        if key not in self.nums:
            self.nums[key] = self.wb.add_format(props)
        return self.nums[key]

    def chan(self, ch: int):
        """A key-number row's channel name: bold, in the channel's colour, on its row tint."""
        return self._cached(("chan", ch), {"bold": True, "font_color": _text_colour(ch),
                                           "bg_color": _row_tint(ch)})

    def tint(self, ch: int):
        """An empty cell on a channel's row tint."""
        return self._cached(("tint", ch), {"bg_color": _row_tint(ch)})

    def chan_title(self, ch):
        """A per-channel analysis heading in the channel's colour (plain bold for no or another channel)."""
        if not _light(ch):
            return self.bold
        return self._cached(("title", ch), {"bold": True, "font_color": _text_colour(ch)})

    def keep(self, row: int, height: int) -> None:
        """Start a new printed page at `row` if a block `height` rows tall would not fit on the current one.
        A block taller than a page starts on a new page and runs on (an event table)."""
        self.last_row = max(self.last_row, row + height)
        if row - self.page_start + min(height, _PAGE_ROWS) > _PAGE_ROWS and row > self.page_start:
            self.new_page(row)
        while row + height - self.page_start > _PAGE_ROWS and height > _PAGE_ROWS:
            # a long block: Excel would break it anyway; record where, so later blocks are placed right
            self.new_page(self.page_start + _PAGE_ROWS)
            if self.page_start >= row + height:
                break

    def new_page(self, row: int) -> None:
        if row > self.page_start:
            self.breaks.append(row)
            self.page_start = row

    def close(self) -> None:
        if self.breaks:
            self.summary.set_h_pagebreaks(self.breaks[:1023])
        self.summary.print_area(0, 0, max(self.last_row, 1), _LAST_COL)
        self.wb.close()

    def series(self, label: str, xh: str, yh: str, x: np.ndarray, y: np.ndarray) -> tuple[list, list]:
        c = self.col
        self.col += 2
        self.data.write(0, c, f"{label} {xh}", self.bold)
        self.data.write(0, c + 1, f"{label} {yh}", self.bold)
        self.data.write_column(1, c, _cells(x))
        self.data.write_column(1, c + 1, _cells(y))
        n = len(x)
        return ["Chart data", 1, c, n, c], ["Chart data", 1, c + 1, n, c + 1]

    def chart(self, row: int, title: str, label: str, x: np.ndarray, y: np.ndarray, xt: str, yt: str,
              log_x: bool = False, kind: str = "scatter", extra: list | None = None, x_min: float | None = None,
              x_format: str | None = None, colour: str | None = None, y2_title: str | None = None) -> int:
        """One chart at `row`. `extra`: more series [(label, x, y, colour)] on one secondary Y axis, titled
        `y2_title` (set once, so the axis carries the unit only when the series on it share one)."""
        cats, vals = self.series(label, xt, yt, x, y)
        line = {"width": 1.0, **({"color": colour} if colour else {})}
        if kind == "scatter":
            ch = self.wb.add_chart({"type": "scatter", "subtype": "straight"})
            ch.add_series({"name": label, "categories": cats, "values": vals, "marker": {"type": "none"},
                           "line": line})
        else:
            ch = self.wb.add_chart({"type": "column"})
            series = {"name": label, "categories": cats, "values": vals, "gap": 0}
            if colour:
                series["fill"] = {"color": colour}
            ch.add_series(series)
        for lab2, x2, y2, col2 in extra or []:
            c2, v2 = self.series(lab2, xt, y2_title or "", x2, y2)
            ch.add_series({"name": lab2, "categories": c2, "values": v2, "marker": {"type": "none"},
                           "line": {"width": 1.0, "color": col2}, "y2_axis": True})
        if extra and y2_title:
            ch.set_y2_axis({"name": y2_title})
        ch.set_title({"name": title})
        # axes cross at the minimum: the labels sit at the left and bottom edge, not through the trace
        xa = {"name": xt, "crossing": "min", "label_position": "low"}
        if log_x:
            xa["log_base"] = 10
        if x_min is not None:
            xa["min"] = x_min
        fin = x[np.isfinite(x)]                     # a gap (NaN) in the samples must not set the axis
        if len(fin):
            xa.setdefault("max", float(np.max(fin)))
            if not log_x:                           # round out to whole ticks: '-4 … 3', not '-3.99984 … 3.00016'
                lo, hi = float(np.min(fin)), float(np.max(fin))
                step = _nice_step((hi - lo) / 8)
                if step:
                    # a hair past a tick (8.0004 divisions) is not a whole extra tick
                    xa.update(min=math.floor(lo / step + 0.01) * step, max=math.ceil(hi / step - 0.01) * step,
                              major_unit=step)
                else:
                    xa.setdefault("min", lo)
        if x_format:
            xa["num_format"] = x_format
        ch.set_x_axis(xa)
        ch.set_y_axis({"name": yt, "crossing": "min", "label_position": "low",
                       "major_gridlines": {"visible": True, "line": {"color": "#D9D9D9"}}})
        ch.set_legend({"none": True} if not extra else {"position": "top"})
        ch.set_size({"width": 720, "height": _CHART_ROWS * 20})
        self.keep(row, _CHART_ROWS)
        self.summary.insert_chart(row, 0, ch)
        return row + _CHART_ROWS


def _link(book: _Book, row: int, fname: str) -> None:
    book.summary.write_url(row, 0, f"external:{fname}", book.link, string=fname)


def _light(ch) -> str | None:
    """A channel's light-theme colour: the trace colour of a waveform channel, the curve colour of a math
    channel ('M1'..'M4'); None for anything else."""
    if isinstance(ch, str):
        return colours.math_colour(ch, False) if ch in MATH_IDS else None
    return colours.trace(ch, False) if ch in _TRACE_CHANNELS else None


def _text_colour(ch) -> str:
    """A channel's text colour on the report's white (the trace colour's darker partner)."""
    return colours.math_colour(ch, False) if isinstance(ch, str) else colours.text(ch, False)


def _row_tint(ch) -> str:
    """A very light tint of the channel colour (the channel text stays >= 4.5:1 on it)."""
    return colours.blend(_light(ch), "#ffffff", colours.REPORT_TINT)


def _chart_colour(ch, default: str | None = None) -> str | None:
    """A channel's chart colour: its light-theme colour (`default` for any other channel)."""
    return _light(ch) or default


def _ordered(traces: dict) -> list:
    """Waveform channels 1 to 4, then the math channels by id."""
    return sorted(traces, key=lambda k: (isinstance(k, str), k))


def _tag(ch) -> str:
    """A channel's file-name tag: 'ch1' for a waveform channel, 'm1' for a math channel."""
    return ch.lower() if isinstance(ch, str) else f"ch{ch}"


def _result_rows(res, trace_unit: str = "V") -> list[tuple[str, object, str]]:
    """(quantity, number or text, unit) for a non-spectrum result: numbers stay numbers in the sheet."""
    rows = []
    for k, v in res.summary.items():
        u = qty.unit(res.tool, res.params, k, trace_unit)
        if v is None:
            rows.append((qty.label(k), "–", ""))
        elif isinstance(v, bool) or not isinstance(v, (int, float)):
            rows.append((qty.label(k), str(v), ""))
        elif isinstance(v, int) and not u:
            rows.append((qty.label(k), v, ""))
        else:
            num, shown = qty.scaled(float(v), u, qty.digits_for(res.tool, k, res.summary))
            rows.append((qty.label(k), num, shown))
    return rows


def _record_block(book: _Book, rec: CaptureRecord, folder: Path, sections: dict[str, bool], row: int,
                  first: bool = False) -> int:
    ws, stem = book.summary, rec.npz.stem
    if not first:
        book.new_page(row)                          # every capture starts on a new printed page
    book.keep(row, 11)
    ws.write_string(row, 0, rec.name, book.title)
    ws.set_row(row, 24)
    row += 2
    try:
        cap: Capture = rec.load_capture()
        if not cap.traces:
            raise ValueError("it holds no channels")
    except Exception as e:  # noqa: BLE001 - one unreadable capture must not stop the export
        ws.write_string(row, 0, f"Could not read {rec.npz.name}: {type(e).__name__}: {e}", book.err)
        return row + 3
    ws.write_string(row, 0, "Acquisition")
    imported = rec.settings.get("Import format")
    ws.write_string(row, 1, f"Imported from {rec.settings.get('Source file', 'a file')} ({imported})" if imported
                    else "Meter capture" if qty.is_fluke_settings(rec.settings) else cap.freshness_label)
    row += 1
    if rec.damaged:
        ws.write_string(row, 0, rec.damaged, book.err)
        row += 1
    if imported and rec.settings.get("Import notes"):
        row += _write_text(ws, row, 0, f"Import: {rec.settings['Import notes']}")
    if cap.fresh is False:
        ws.write_string(row, 0, "The frame was downloaded at the recorded time. Its acquisition time is unknown.")
        row += 1
        ws.write_string(row, 0, "Voltage conversion uses the channel offsets read at download.")
        row += 1
    if rec.settings and (sections["setup"] or sections["generator"]) and not imported and not qty.is_fluke_settings(rec.settings):
        # a Fluke record's setup was read in the same hold as its traces: not a panel reading
        ws.write_string(row, 0, "Panel readings for reference. Settings at acquisition may differ.")
        row += 1
    row += 1
    first_tr = cap.traces[min(cap.traces)]
    t = first_tr.time_from_trigger
    t_scale, t_unit = time_unit(float(t[-1] - t[0]) / 2 if len(t) > 1 else 1.0)
    defs = parse_defs(rec.math)
    by_id = {d.id: d for d in defs}

    def input_name(ch: int) -> str:
        """The input channel as this capture names it: 'CH1' on the scope, 'A' on a meter."""
        unit = cap.traces[ch].unit if ch in cap.traces else "V"
        return qty.short_channel_label(ch, rec.settings, unit=unit)

    def name_of(ch) -> str:
        """…and a math channel as its id and name: 'M1 CH1 × CH2'."""
        if isinstance(ch, str):
            d = by_id.get(ch)
            return ch if d is None else f"{ch} {display_name(d, input_name)}"
        return input_name(ch)

    traces = all_traces(cap.traces, defs, input_name)   # the inputs, then the math channels that are available
    keys = _ordered(traces)
    units = {tr.unit for tr in traces.values()}
    shared_unit = units.pop() if len(units) == 1 else None

    def cell_of(ch) -> str:
        """…and with its unit when the channels do not all measure the same thing."""
        name = name_of(ch)
        return f"{name} ({traces[ch].unit})" if shared_unit is None and traces[ch].unit else name

    if any(tr.envelope is not None for tr in cap.traces.values()):
        ws.write_string(row, 0, "This record holds min/max pairs. Minimum, maximum and peak-to-peak are those of the "
                                "pairs; all other numbers are computed on the middle between them.")
        row += 1
    if sections["details"]:
        book.keep(row, 9)
        ws.write(row, 0, "Capture details", book.h)
        row += 1
        ws.write_string(row, 0, "Name")
        ws.write_string(row, 1, rec.name)
        ws.write_string(row + 1, 0, "Notes")
        row += _write_text(ws, row + 1, 1, rec.notes) - 1
        ws.write_string(row + 2, 0, "Date of the file" if imported else "Captured")
        ws.write_datetime(row + 2, 1, rec.created.replace(tzinfo=None), book.date)
        offset = rec.created.utcoffset()
        if offset is not None:
            ws.write_string(row + 2, 2, timezone(offset).tzname(None))
        for i, (k, v) in enumerate((("Points", qty.points(rec.points)),
                                    ("Channels", ", ".join(name_of(c) for c in rec.channels)),
                                    ("Sample rate", qty.eng(first_tr.srate, "Sa/s")),
                                    ("Record length", qty.eng(rec.points / first_tr.srate, "s")
                                     if first_tr.srate else "–")), 3):
            ws.write_string(row + i, 0, k)
            ws.write_string(row + i, 1, v)
        row += 7
        for ch, trace in sorted(cap.traces.items()):
            if trace.vdiv > 0:
                ws.write_string(row, 0, f"{name_of(ch)} waveform scale")
                ws.write_string(row, 1, f"{qty.eng(trace.vdiv, trace.unit)}/div")
                row += 1
        row += 1
    if sections["key_numbers"]:
        book.keep(row, 3 + len(traces))
        ws.write(row, 0, "Key numbers per channel", book.h)
        row += 1
        ws.write(row, 0, "Channel", book.bold)
        for j, lab in enumerate(_key_headers(shared_unit), 1):
            ws.write(row, j, lab, book.bold)
        row += 1
        for ch in keys:
            kn = analyses.key_numbers(traces[ch])
            ws.write_string(row, 0, cell_of(ch), book.chan(ch) if _light(ch) else None)
            for j, (k, _lab, scale, fmt) in enumerate(_KEY_COLS, 1):
                if kn.get(k) is not None:
                    ws.write_number(row, j, kn[k] * scale, book.num(_small(kn[k] * scale, fmt), ch))
                else:
                    ws.write_string(row, j, "–", book.tint(ch) if _light(ch) else None)
            row += 1
        row += 1
    if sections["setup"]:
        if qty.is_fluke_settings(rec.settings):
            rows = qty.readable_fluke_settings(rec.settings)
            book.keep(row, 2 + len(rows) if rows else 3)
            ws.write(row, 0, "Meter setup", book.h)
            row += 1
            if not rows:
                ws.write_string(row, 0, "(no settings were recorded with this capture)")
                row += 2
            else:
                for label, v in rows:
                    ws.write_string(row, 0, label)
                    ws.write_string(row, 1, v)
                    row += 1
                row += 1
        else:
            chans, other = setup_rows(rec.settings, {ch: tr.unit for ch, tr in cap.traces.items()})
            book.keep(row, 3 + len(chans) + len(other) if rec.settings else 3)
            ws.write(row, 0, "Instrument setup", book.h)
            row += 1
            if not rec.settings:
                ws.write_string(row, 0, "(no settings were recorded with this capture)")
                row += 2
            else:
                ws.write_row(row, 0, ["", *(name_of(n) for n in range(1, len(chans[0])))], book.bold)
                row += 1
                for cells in chans:
                    ws.write_row(row, 0, list(cells))
                    row += 1
                for label, v in other:
                    ws.write_string(row, 0, label)
                    ws.write_string(row, 1, v)
                    row += 1
                row += 1
    if sections["generator"]:
        gen = generator_rows(rec.settings) or [("(none recorded)", "")]
        book.keep(row, 2 + len(gen))
        ws.write(row, 0, "Generator settings", book.h)
        row += 1
        for k, v in gen:
            ws.write_string(row, 0, k)
            ws.write_string(row, 1, v)
            row += 1
        row += 1
    csv_names: list[str] = []
    omitted_deep_csv = rec.points > DEEP_CSV_LIMIT
    if not omitted_deep_csv:
        for ch in keys:
            name = f"{stem}_{_tag(ch)}.csv"
            write_trace_csv(folder / name, traces[ch])
            csv_names.append(name)
    x_title = f"Time ({t_unit}, 0 = trigger)"
    thinned = {ch: thin_minmax(*_drawn(tr)) for ch, tr in traces.items()}
    if sections["waveform_chart"]:
        book.keep(row, _CHART_ROWS * len(traces))              # the charts of one capture stay together
        for ch in keys:
            x, y = thinned[ch]
            row = book.chart(row, f"{name_of(ch)} waveform", f"{stem} {name_of(ch)}", x * t_scale, y, x_title,
                             qty.axis_title(traces[ch].unit), colour=_chart_colour(ch))
    if sections.get("waveform_overlay") and len(traces) > 1:
        x, y = thinned[keys[0]]

        def legend(c) -> str:
            """Each series names its unit in the legend, as the axes can carry only one unit each."""
            return f"{name_of(c)} ({traces[c].unit})" if traces[c].unit else name_of(c)

        rest_units = {traces[c].unit for c in keys[1:]}
        y2_title = qty.axis_title(next(iter(rest_units))) if len(rest_units) == 1 else "Other channels"
        extra = [(legend(c), thinned[c][0] * t_scale, thinned[c][1], _chart_colour(c, "#555555"))
                 for c in keys[1:]]
        row = book.chart(row, "All channels", legend(keys[0]), x * t_scale, y, x_title,
                         qty.axis_title(traces[keys[0]].unit), extra=extra,
                         y2_title=y2_title, colour=_chart_colour(keys[0]))
    tables = []
    if sections["analyses"] and rec.analyses:
        heading = True
        for i, e in enumerate(rec.analyses, 1):
            if not isinstance(e, dict):
                book.keep(row, 2 + heading)
                if heading:
                    ws.write(row, 0, "Analysis results", book.h)
                    row, heading = row + 1, False
                ws.write_string(row, 0, f"Skipped: not a valid analysis entry ({str(e)[:60]})", book.err)
                row += 2
                continue
            raw_ch = e.get("channel")
            ch = raw_ch if raw_ch in MATH_IDS else qty.normalize_channel(raw_ch)
            is_int_ch = ch is not None                 # an input channel or a math id
            res, problem = None, None
            trace_unit = traces[ch].unit if is_int_ch and ch in traces else "V"
            try:
                if not is_int_ch:
                    raise ValueError(f"invalid channel {raw_ch!r}")
                res = analyses.rerun({**e, "channel": ch}, cap, rec.math, name_of=name_of)
                problem = res.error
            except Exception as ex:          # one bad entry must not stop the export
                missing = name_of(ch) if is_int_ch else f"CH{raw_ch}"
                problem = "Could not run: " + (f"{missing} is not in this capture" if isinstance(ex, KeyError)
                                               else f"{type(ex).__name__}: {ex}")
            if problem:
                body = []
            elif res.spectrum is not None:
                body = qty.spectrum_rows(res.summary, res.spectrum.unit)
            else:
                body = _result_rows(res, trace_unit)
            warning = res.warning if res is not None and not problem else None
            book.keep(row, heading + 3 + len(body) + bool(warning) if body else heading + 3)    # title, header, rows, blank
            if heading:
                ws.write(row, 0, "Analysis results", book.h)
                row, heading = row + 1, False
            params = e.get("params") if isinstance(e.get("params"), dict) else None
            tool = e.get("tool")
            tool_name = tool if isinstance(tool, str) else str(tool or "unknown")
            ws.write_string(row, 0, qty.describe(tool_name, params, ch if is_int_ch else raw_ch,
                                                 label=name_of(ch) if is_int_ch else None),
                            book.chan_title(ch if is_int_ch else None))
            ws.write_string(row, 1, qty.describe_params(params, trace_unit))
            row += 1
            if problem:
                ws.write_string(row, 0, str(problem), book.err)
                row += 2
                continue
            if warning:
                ws.write_string(row, 0, warning, book.err)
                row += 1
            if res.spectrum is not None:
                ws.write_row(row, 0, list(qty.SPECTRUM_HEADERS), book.bold)
                row += 1
                for cells in body:
                    ws.write_row(row, 0, list(cells))
                    row += 1
            else:
                ws.write_row(row, 0, ["Quantity", "Value", "Unit"], book.bold)
                row += 1
                for label, value, u in body:
                    ws.write_string(row, 0, label)
                    if isinstance(value, (int, float)):
                        ws.write_number(row, 1, value, book.left)
                    else:
                        ws.write_string(row, 1, value, book.left)
                    ws.write_string(row, 2, u)
                    row += 1
            base = f"{stem}_{_tag(ch)}_{res.tool}_{i}"
            if res.events is not None:
                _write_events_csv(folder / f"{base}.csv", res.events)
                csv_names.append(f"{base}.csv")
                if sections["full_events"]:
                    tables.append((f"{name_of(ch)} {(e.get('params') or {}).get('kind', 'events')} events",
                                   res.events, trace_unit))
            if res.spectrum is not None:
                sp = res.spectrum
                _write_columns(folder / f"{base}.csv", _csv_line(["freq_hz", f"amplitude_{sp.unit}"]),
                               [sp.freq, sp.amplitude])
                csv_names.append(f"{base}.csv")
                if sections["spectrum_chart"] and len(sp.freq) > 1:
                    x, y = thin_log(sp.freq[1:], sp.amplitude[1:])         # bin 0 (DC) cannot sit on a log axis
                    x_min = 10 ** math.floor(math.log10(float(x[0]))) if len(x) and x[0] > 0 else None
                    row = book.chart(row + 1, f"{name_of(ch)} spectrum", f"{stem} {name_of(ch)} spectrum", x, y,
                                     "Frequency", f"Level ({sp.unit})", log_x=True, x_min=x_min,
                                     x_format=_FREQ_FORMAT, colour=_chart_colour(ch))
            if res.histogram is not None:
                edges, counts = np.asarray(res.histogram[0], float), np.asarray(res.histogram[1], float)
                bin_head = _csv_line(["bin_start_v" if trace_unit == "V" else f"bin_start_{trace_unit}", "count"])
                _write_columns(folder / f"{base}.csv", bin_head, [edges[:-1], counts])
                csv_names.append(f"{base}.csv")
                if sections["histogram_chart"]:
                    row = book.chart(row + 1, f"{name_of(ch)} histogram", f"{stem} {name_of(ch)} histogram",
                                     (edges[:-1] + edges[1:]) / 2, counts, qty.axis_title(trace_unit), "Samples",
                                     kind="column", colour=_chart_colour(ch))
            row += 1
    if sections["links"]:
        names = csv_names + [rec.npz.name]
        book.keep(row, 2 + len(names) + (1 if omitted_deep_csv else 0))
        ws.write(row, 0, "Data files", book.h)
        row += 1
        if omitted_deep_csv:
            ws.write_string(
                row,
                0,
                f"Raw CSV omitted ({qty.points(rec.points)} points > {qty.points(DEEP_CSV_LIMIT)}); "
                "full-resolution data is linked below.",
            )
            row += 1
        for name in names:
            _link(book, row, name)
            row += 1
        row += 1
    for title, events, unit in tables:
        room = max(_EXCEL_ROWS - row - 3, 0)          # leave a row for the truncation note
        shown = events[:room]
        widths = [abs(ev.width) for ev in shown if ev.width]
        w_scale, w_unit = time_unit(float(np.median(widths)) if widths else 1.0)
        book.keep(row, 3 + len(shown))
        ws.write_string(row, 0, title, book.h)
        row += 1
        ws.write_row(row, 0, ["Kind", "Sample index", f"Time ({t_unit})", f"Width / length ({w_unit})",
                              f"Level / peak ({unit})" if unit else "Level / peak"], book.bold)
        row += 1
        for ev in shown:
            ws.write_string(row, 0, str(ev.kind))
            ws.write_row(row, 1, [ev.index, float(f"{ev.time * t_scale:.6g}"), float(f"{ev.width * w_scale:.6g}"),
                                  float(f"{ev.value:.5g}")])
            row += 1
        if len(events) > room:
            ws.write_string(row, 0, f"Truncated: {len(events) - room} more events are in the CSV file.", book.err)
            row += 1
        row += 1
    book.last_row = max(book.last_row, row)
    return row + 1


def _write_csv_file(path: Path, rows: list[list]) -> None:
    text_buf = io.StringIO()
    writer = csv.writer(text_buf, lineterminator="\r\n")
    for r in rows:
        writer.writerow(["" if v is None else v for v in r])
    raw = text_buf.getvalue()
    try:
        path.write_bytes(raw.encode("ascii"))
    except UnicodeEncodeError:
        path.write_bytes(b"\xef\xbb\xbf" + raw.encode("utf-8"))


_DAMAGED = (OSError, ValueError, KeyError, TypeError, AttributeError)


def _damaged_block(book: _Book, item: LcrSweepRecord | LcrBatchRecord, why: Exception, row: int, *, first: bool) -> int:
    """In place of a saved measurement that cannot be read: the report says so, and the rest is in it."""
    ws = book.summary
    if not first:
        book.new_page(row)
    ws.write_string(row, 0, item.name, book.title)
    ws.write_string(row + 1, 0, f"NOT IN THIS REPORT: {item.path.name} cannot be read ({type(why).__name__}: {why})", book.bold)
    book.last_row = max(book.last_row, row + 2)
    return row + 3


def _lcr_sweep_block(
    book: _Book,
    item: SweepResult | LcrSweepRecord,
    folder: Path,
    sections: dict[str, bool],
    row: int,
    *,
    index: int,
    first: bool = False,
) -> int:
    from metrideck.instruments.openlcr.workflows import SweepResult, main_quantity

    try:
        sweep = item if isinstance(item, SweepResult) else item.load()
    except _DAMAGED as exc:
        return _damaged_block(book, item, exc, row, first=first)
    title = item.name if isinstance(item, LcrSweepRecord) else (sweep.name or f"LCR sweep {index}")
    notes = item.notes if isinstance(item, LcrSweepRecord) else (sweep.notes or "")
    ws = book.summary
    if not first:
        book.new_page(row)
    book.keep(row, 12 + len(sweep.points))
    ws.write_string(row, 0, title, book.title)
    ws.set_row(row, 24)
    row += 2

    ws.write(row, 0, "LCR frequency sweep", book.h)
    row += 1
    meta = [
        ("Instrument", f"{sweep.identity.vendor} {sweep.identity.model} ({sweep.identity.firmware})"),
        ("Started", sweep.started),
        ("Function / Secondary", f"{sweep.func} / {sweep.sec} ({sweep.circuit})"),
        ("AC Level / Speed / DC Bias", f"{sweep.level_v:g} V · {sweep.speed} · {'ON' if sweep.bias else 'OFF'}"),
    ]
    if notes:
        meta.append(("Notes", notes))
    for k, v in meta:
        ws.write_string(row, 0, k)
        row += _write_text(ws, row, 1, v)
    row += 1

    prim_param, prim_unit = main_quantity(sweep.points)
    sec_param, sec_unit = main_quantity(sweep.points, secondary=True)
    prim_param, sec_param = prim_param or sweep.func, sec_param or sweep.sec
    mixed = (len({(p.param, p.unit) for p in sweep.points if p.value is not None}) > 1
             or len({(p.sec_param, p.sec_unit) for p in sweep.points if p.sec_value is not None}) > 1)
    headers = [
        "Frequency (Hz)",
        "State",
        "Primary" if mixed else f"{prim_param} ({prim_unit})" if prim_unit else prim_param,
        "Secondary" if mixed else f"{sec_param} ({sec_unit})" if sec_unit else sec_param,
        "|Z| (Ohm)",
        "Phase (deg)",
        *(("Primary is", "Secondary is") if mixed else ()),
    ]
    ws.write_row(row, 0, headers, book.bold)
    row += 1
    for pt in sweep.points:
        ws.write_number(row, 0, float(pt.freq_hz), book.num("#,##0"))
        ws.write_string(row, 1, pt.state)
        for col_idx, val in ((2, pt.value), (3, pt.sec_value), (4, pt.z_ohm), (5, pt.theta_deg)):
            if val is not None and math.isfinite(val):
                ws.write_number(row, col_idx, float(val), book.num("0.000E+00" if abs(val) < 1e-3 and val != 0 else "0.0000"))
            else:
                ws.write_string(row, col_idx, "–")
        if mixed:
            ws.write_string(row, 6, f"{pt.param} ({pt.unit})" if pt.unit else pt.param)
            ws.write_string(row, 7, f"{pt.sec_param} ({pt.sec_unit})" if pt.sec_unit else pt.sec_param)
        row += 1
    row += 1

    csv_name = f"lcr_sweep_{index}_{safe_name(title)}.csv"
    _write_csv_file(folder / csv_name, sweep.to_csv_rows())

    # Plot primary (Y1) and secondary (Y2) on a log-frequency X axis
    valid_pts = [p for p in sweep.points if p.freq_hz > 0 and p.value is not None and math.isfinite(p.value)
                 and (not mixed or (p.param, p.unit) == (prim_param, prim_unit))]
    if len(valid_pts) >= 2:
        fx = np.array([float(p.freq_hz) for p in valid_pts], dtype=float)
        py = np.array([float(p.value) for p in valid_pts], dtype=float)
        extra = []
        sec_pts = [p for p in valid_pts if p.sec_value is not None and math.isfinite(p.sec_value)
                   and (not mixed or (p.sec_param, p.sec_unit) == (sec_param, sec_unit))]
        if len(sec_pts) >= 2:
            sx = np.array([float(p.freq_hz) for p in sec_pts], dtype=float)
            sy = np.array([float(p.sec_value) for p in sec_pts], dtype=float)
            sec_label = f"{sec_param} ({sec_unit})" if sec_unit else sec_param
            extra.append((sec_label, sx, sy, "#D95F02"))
        prim_label = f"{prim_param} ({prim_unit})" if prim_unit else prim_param
        x_min = 10 ** math.floor(math.log10(float(fx.min())))
        row = book.chart(
            row,
            f"{title}: {prim_label} vs Frequency",
            prim_label,
            fx,
            py,
            "Frequency",
            prim_label,
            log_x=True,
            x_min=x_min,
            x_format=_FREQ_FORMAT,
            colour="#1F77B4",
            extra=extra or None,
            y2_title=(f"{sec_param} ({sec_unit})" if sec_unit else sec_param) if extra else None,
        )
        row += 1

    if sections["links"]:
        book.keep(row, 3)
        ws.write(row, 0, "Data files", book.h)
        row += 1
        _link(book, row, csv_name)
        row += 2

    book.last_row = max(book.last_row, row)
    return row + 1


def _lcr_batch_block(
    book: _Book,
    item: BatchResult | LcrBatchRecord,
    folder: Path,
    sections: dict[str, bool],
    row: int,
    *,
    index: int,
    first: bool = False,
) -> int:
    from metrideck.instruments.openlcr.workflows import BatchResult

    try:
        batch = item if isinstance(item, BatchResult) else item.load()
    except _DAMAGED as exc:
        return _damaged_block(book, item, exc, row, first=first)
    title = item.name if isinstance(item, LcrBatchRecord) else (batch.name or f"LCR batch {index}")
    notes = item.notes if isinstance(item, LcrBatchRecord) else (batch.notes or "")
    ws = book.summary
    if not first:
        book.new_page(row)
    book.keep(row, 12)
    ws.write_string(row, 0, title, book.title)
    ws.set_row(row, 24)
    row += 2

    ws.write(row, 0, "LCR component batch", book.h)
    row += 1
    spec = batch.spec
    low, high = spec.bounds()
    total = len(batch.rows)
    evaluated = batch.pass_count + batch.fail_count
    yield_str = f"{(100.0 * batch.pass_count / evaluated):.1f}%" if evaluated else "–"
    tol_desc = f"±{spec.tol_pct:g}% [{low:g}, {high:g}] {spec.unit}" if spec.tol_pct is not None else f"[{low:g}, {high:g}] {spec.unit}"
    meta = [
        ("Instrument", f"{batch.identity.vendor} {batch.identity.model} ({batch.identity.firmware})"),
        ("Started", batch.started),
        ("Nominal / Tolerance", f"{spec.nominal:g} {spec.unit} ({spec.param}) · {tol_desc}"),
        ("Summary", f"{total} parts: {batch.pass_count} PASS, {batch.fail_count} FAIL, {batch.open_count} OPEN (yield {yield_str})"),
    ]
    if spec.sec_max is not None or spec.sec_min is not None:
        meta.append(("Secondary limits", f"{spec.sec_param or 'AUTO'} min={spec.sec_min} max={spec.sec_max}"))
    if notes:
        meta.append(("Notes", notes))
    for k, v in meta:
        ws.write_string(row, 0, k)
        ws.write_string(row, 1, v)
        row += 1
    row += 1

    pass_fmt = book._cached(("batch_verdict", "PASS"), {"bold": True, "font_color": "#0F6E32", "bg_color": "#E6F4EA"})
    fail_fmt = book._cached(("batch_verdict", "FAIL"), {"bold": True, "font_color": "#B31412", "bg_color": "#FCE8E6"})
    open_fmt = book._cached(("batch_verdict", "OPEN"), {"bold": True, "font_color": "#9A6700", "bg_color": "#FEF7E0"})

    headers = ["Part", "State", "Primary", "Unit", "Secondary", "Verdict", "Reason"]
    ws.write_row(row, 0, headers, book.bold)
    row += 1
    for br in batch.rows:
        ws.write_string(row, 0, br.label)
        ws.write_string(row, 1, br.state)
        if br.value is not None and math.isfinite(br.value):
            ws.write_number(row, 2, float(br.value))
        else:
            ws.write_string(row, 2, "–")
        ws.write_string(row, 3, f"{br.param} ({br.unit})" if br.unit else br.param)
        if br.sec_value is not None and math.isfinite(br.sec_value):
            ws.write_string(row, 4, f"{br.sec_param}={br.sec_value:g} {br.sec_unit}".strip())
        else:
            ws.write_string(row, 4, "–")
        vfmt = {"PASS": pass_fmt, "FAIL": fail_fmt, "OPEN": open_fmt}.get(br.verdict, book.bold)
        ws.write_string(row, 5, br.verdict, vfmt)
        ws.write_string(row, 6, br.reason)
        row += 1
    row += 1

    csv_name = f"lcr_batch_{index}_{safe_name(title)}.csv"
    _write_csv_file(folder / csv_name, batch.to_csv_rows())
    if sections["links"]:
        book.keep(row, 3)
        ws.write(row, 0, "Data files", book.h)
        row += 1
        _link(book, row, csv_name)
        row += 2

    book.last_row = max(book.last_row, row)
    return row + 1


def _log_correlation_block(
    book: _Book,
    log_csv: Path,
    folder: Path,
    sections: dict[str, bool],
    row: int,
    *,
    first: bool = False,
) -> int:
    log_csv = Path(log_csv)
    ws = book.summary
    if not first:
        book.new_page(row)
    book.keep(row, 10)
    ws.write_string(row, 0, f"Log: {log_csv.name}", book.title)
    ws.set_row(row, 24)
    row += 2

    if not log_csv.is_file():
        ws.write_string(row, 0, f"Could not read {log_csv.name}: file not found", book.err)
        return row + 2

    shutil.copy2(log_csv, folder / log_csv.name)
    sidecar = log_csv.with_suffix(".json")
    journal = log_csv.with_suffix(".events.jsonl")
    meta: dict = {}
    if sidecar.is_file():
        shutil.copy2(sidecar, folder / sidecar.name)
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
    if journal.is_file():
        shutil.copy2(journal, folder / journal.name)

    row_times: dict[int, str] = {}
    with open(log_csv, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for idx, line in enumerate(reader):
            row_times[idx] = str(line.get("time") or line.get("timestamp") or line.get("elapsed_s") or "")
    total_rows = len(row_times)

    # Combine bookmarks and triggered waveforms from the .events.jsonl journal, keyed by row index
    by_row: dict[int, dict[str, list[str]]] = {}
    if journal.is_file():
        for raw_line in journal.read_text(encoding="utf-8").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
            kind = ev.get("kind")
            rnum = ev.get("row")
            if not isinstance(rnum, int):
                continue
            if kind == "bookmark":
                desc = ev.get("label") or ev.get("rule") or ev.get("reading") or "bookmark"
                val = ev.get("value")
                txt = f"{desc} ({val:g})" if isinstance(val, (int, float)) else str(desc)
                by_row.setdefault(rnum, {"events": [], "captures": []})["events"].append(txt)
            elif kind == "waveform":
                npz = str(ev.get("npz") or "")
                if npz:
                    entry = by_row.setdefault(rnum, {"events": [], "captures": []})
                    entry["captures"].append(npz)
                    if ev.get("trigger") and not entry["events"]:
                        trig = ev["trigger"]
                        entry["events"].append(str(trig.get("label") or trig.get("rule") or "triggered capture"))

    flagged: list[tuple[int, str, str, str]] = [
        (rnum, row_times.get(rnum, ""), "; ".join(info["events"]), ", ".join(info["captures"]))
        for rnum, info in sorted(by_row.items())
    ]

    ws.write(row, 0, "Correlated log & anomalies", book.h)
    row += 1
    ws.write_string(row, 0, "Log file")
    ws.write_string(row, 1, log_csv.name)
    row += 1
    if meta.get("name"):
        ws.write_string(row, 0, "Log name")
        ws.write_string(row, 1, str(meta["name"]))
        row += 1
    ws.write_string(row, 0, "Rows / Flagged events")
    ws.write_string(row, 1, f"{total_rows} rows, {len(flagged)} bookmarked/triggered")
    row += 2

    if flagged:
        ws.write_row(row, 0, ["Row", "Timestamp", "Events / Bookmarks", "Triggered capture"], book.bold)
        row += 1
        for rnum, ts, ev, cap_file in flagged[:200]:
            ws.write_number(row, 0, rnum)
            ws.write_string(row, 1, ts)
            ws.write_string(row, 2, ev or "–")
            ws.write_string(row, 3, cap_file or "–")
            row += 1
        if len(flagged) > 200:
            ws.write_string(row, 0, f"Truncated: {len(flagged) - 200} more flagged rows are in {log_csv.name}.", book.err)
            row += 1
        row += 1

    if sections["links"]:
        book.keep(row, 3)
        ws.write(row, 0, "Data files", book.h)
        row += 1
        _link(book, row, log_csv.name)
        row += 2

    book.last_row = max(book.last_row, row)
    return row + 1


def export_report(
    records: list[CaptureRecord],
    *,
    name: str,
    sections: dict[str, bool],
    reports_dir: Path,
    now: datetime | None = None,
    lcr_sweeps: list[SweepResult | LcrSweepRecord] | None = None,
    lcr_batches: list[BatchResult | LcrBatchRecord] | None = None,
    log_csvs: list[Path] | None = None,
) -> Path:
    """Write `<YYYY-MM-DD_HHMM>_<name>/` with the workbook, the CSVs and copies of the captures; return it."""
    now = now or datetime.now()
    sections = selection(sections)
    safe = safe_name(name)
    folder = _unique_folder(Path(reports_dir), f"{now:%Y-%m-%d_%H%M}_{safe}")
    xlsx = folder / f"{safe}.xlsx"
    try:                                                  # any failure: no half-written report left behind
        book = _Book(xlsx)
        book.summary.write_string(0, 0, name, book.title)
        book.summary.set_row(0, 24)
        book.summary.write(1, 0, f"Report created {now:%Y-%m-%d %H:%M}")
        row = 3
        first_block = True
        for log_csv in log_csvs or ():
            row = _log_correlation_block(book, Path(log_csv), folder, sections, row, first=first_block)
            first_block = False
        for rec in records:
            rec, sidecar_bytes = snapshot_sidecar(rec)
            if rec.npz.exists():
                shutil.copy2(rec.npz, folder / rec.npz.name)
            if sidecar_bytes is not None:
                (folder / rec.sidecar.name).write_bytes(sidecar_bytes)
            row = _record_block(book, rec, folder, sections, row, first=first_block)
            first_block = False
        for idx, sweep in enumerate(lcr_sweeps or (), 1):
            row = _lcr_sweep_block(book, sweep, folder, sections, row, index=idx, first=first_block)
            first_block = False
        for idx, batch in enumerate(lcr_batches or (), 1):
            row = _lcr_batch_block(book, batch, folder, sections, row, index=idx, first=first_block)
            first_block = False
        try:
            book.close()
        except (PermissionError, FileCreateError, OSError) as e:
            raise PermissionError(f"Cannot write {xlsx}: {getattr(e, 'strerror', None) or e}. "
                                  "Is it open in Excel?") from e
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder


def export_group_report(
    library: Library,
    group_id: str,
    *,
    name: str,
    sections: dict[str, bool],
    reports_dir: Path,
    log_csv: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Export every capture, OpenLCR sweep/batch, and correlated log CSV in `group_id` into one report."""
    captures = library.captures_in_group(group_id)
    sweeps = [
        rec for rec in library.list_lcr_sweeps()
        if isinstance(rec.group, dict) and rec.group.get("id") == group_id
    ]
    batches = [
        rec for rec in library.list_lcr_batches()
        if isinstance(rec.group, dict) and rec.group.get("id") == group_id
    ]
    logs: list[Path] = []
    if log_csv is not None and Path(log_csv).is_file():
        logs.append(Path(log_csv))
    else:
        for rec in captures:
            if isinstance(rec.group, dict) and rec.group.get("log"):
                candidate = Path(rec.group["log"])
                if candidate.is_file() and candidate not in logs:
                    logs.append(candidate)
    return export_report(
        captures,
        name=name,
        sections=sections,
        reports_dir=reports_dir,
        now=now,
        lcr_sweeps=sweeps,
        lcr_batches=batches,
        log_csvs=logs,
    )
