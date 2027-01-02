"""The report of a test run, made from its `RunRecord` and the files that it names, so it can be made again at any time. No Qt.

- HTML: one file with everything in it, its charts too. It needs no program but a browser, which also prints it or makes a PDF.
- Excel: the same numbers as numbers, to filter them and to calculate with them."""
from __future__ import annotations

import io
import math
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import colours
from ..config import atomic_write_bytes, atomic_write_text
from ..units import parse_eng, parse_unit
from . import svg
from .run_record import PLAN, UNFINISHED, GuardRecord, RunRecord, StepRecord, Value

HTML, EXCEL = "report.html", "report.xlsx"
MOST_CHARTS = 40                            # of each kind: a plan can have thousands of captures
_POINTS = 1500                              # of a trace in a chart
VERDICTS = {"PASS": "Every limit was met", "DONE": "Nothing was checked: no step has a limit", "FAIL": "A limit was not met",
            "ERROR": "Something did not work", "TRIPPED": "A guard made the whole bench safe", "ABORTED": "The run was stopped",
            UNFINISHED: "The run did not end properly"}
STATES = {"off": "off", "safe": "at its safe value", "unconfirmed": "switched off, but not confirmed: look at it",
          "may_be_on": "MAY STILL BE ON"}
STATUS = {"not_run": "not reached", "running": "did not end", "done": "done", "passed": "PASS", "failed": "FAIL", "error": "ERROR",
          "aborted": "stopped"}
_BAD = ("failed", "error", "aborted", "running")
_COLOURS = {"PASS": "green", "DONE": None, "ABORTED": "amber"}         # every other verdict is red
_LINES = ("#0077aa", "#b8860b", "#1d8a4c", "#8a2585", "#c2502b", "#555555")


# ---- what the record says, for both kinds of report ----------------------------------------------------------
def warnings(record: RunRecord) -> list[str]:
    """What nobody may overlook, the most urgent first."""
    found = [f"{out.name} may still be on{f': {out.detail}' if out.detail else ''}. Go and look at it." for out in record.not_off]
    found += [f"{out.name} was switched off, but cannot confirm it. Look at it." for out in record.outputs.values()
              if out.state == "unconfirmed"]
    if record.not_safe:
        found.append(f"The Safe State was not confirmed: {record.not_safe}. Look at the bench.")
    if record.verdict == UNFINISHED:
        found.append("The run did not end properly, for example because the PC stopped. This is what its journal says. What had been "
                     "switched on may still be on.")
    if record.simulated:
        found.append(f"Simulated instruments, which read what {record.sim} says: the result says nothing about a board." if record.sim
                     else "Simulated instruments, which know nothing of a board: the verdict means nothing.")
    if retried := [step.name for step in record.steps if step.passed_on_retry]:
        found.append(f"Passed only when it was repeated: {', '.join(retried)}")
    return found


def facts(record: RunRecord) -> list[tuple[str, str]]:
    checked = [value.ok for _step, value in checks(record)]
    reached = sum(step.status != "not_run" for step in record.steps)
    rows = [("Tested", record.uut or "not named"), ("Plan", record.plan), ("Operator", record.operator or "not named"),
            ("Started", _time(record.started)), ("Took", "unknown" if record.seconds is None else _duration(record.seconds)),
            ("Checks", f"{checked.count(True)} of {len(checked)} met" if checked else "none"),
            ("Steps", f"{reached} of {len(record.steps)} reached"), ("MetriDeck", record.version or "unknown"), ("Record", record.id)]
    if record.trip is not None:
        rows.insert(0, ("Guard", f"{record.trip.reason} {_seconds(record.trip.t)} after the start: {record.trip.why}"))
    return rows


def checks(record: RunRecord) -> Iterator[tuple[StepRecord, Value]]:
    """Every reading that had limits."""
    return ((step, value) for step in record.steps for value in step.values if value.ok is not None or limits_of(value))


def limits_of(value: Value | GuardRecord) -> str:
    """`4.9 to 5.1 V`, `at most 80`, `closed`, or nothing."""
    if value.must_be is not None:
        return value.must_be
    unit = f" {value.unit}" if value.unit else ""
    if value.min is not None and value.max is not None:
        return f"{value.min:.6g} to {value.max:.6g}{unit}"
    return f"at least {value.min:.6g}{unit}" if value.min is not None else f"at most {value.max:.6g}{unit}" if value.max is not None else ""


def reading(value: Value) -> str:
    unit = f" {value.unit}" if value.unit and value.value is not None else ""
    shown = "no value" if value.value is None else f"{value.value:.6g}" if _is_number(value.value) else str(value.value)
    return shown + unit


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _time(text: str) -> str:
    try:
        return f"{datetime.fromisoformat(text):%Y-%m-%d %H:%M:%S %z}".strip()
    except ValueError:
        return text or "unknown"


def _duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.3g} s"
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min {rest} s" if hours else f"{minutes} min {rest} s"


def _seconds(seconds: float | None) -> str:
    return "" if seconds is None else f"{seconds:.3f} s"


# ---- sweeps --------------------------------------------------------------------------------------------------
_ROUND = re.compile(r"\[([^\[\]]*)\]")


def sweep_values(name: str) -> dict[str, str]:
    """`load[i_out=0.5,v_in=12].vout` -> what was swept, and its value in this step."""
    return dict(pair.partition("=")[::2] for inside in _ROUND.findall(name) for pair in re.split(r",(?=[A-Za-z_]\w*=)", inside)
                if "=" in pair)


def swept_number(text: str) -> tuple[float, str] | None:
    """`500m`, `1.59k` or `50 mV` as a number with its unit, or None."""
    number, _, unit = text.strip().partition(" ")
    try:
        if not unit:
            return parse_eng(number), ""
        known = parse_unit(unit)
        return None if known is None else (float(number) * known[1], known[0])
    except ValueError:
        return None


@dataclass
class SweepCurve:
    label: str = ""                                                 # the values of what else was swept
    x: list[float] = field(default_factory=list)
    y: list[float] = field(default_factory=list)
    bad: list[int] = field(default_factory=list)                    # which of them did not meet their limits


@dataclass
class SweepChart:
    """One reading against what was swept."""

    name: str
    reading: str
    unit: str
    swept: str
    swept_unit: str
    curves: list[SweepCurve]
    limits: tuple[float | None, float | None]                       # if they are the same for all

    @property
    def title(self) -> str:
        return f"{self.name}: {self.reading} against {self.swept}"


def sweep_charts(record: RunRecord) -> list[SweepChart]:
    """A chart for each reading of a sweep that has numbers at two values of it at least. With several sweeps in each other the
    innermost one is the axis, and each combination of the others is a curve."""
    found: dict[tuple[str, str, str], list[tuple[dict[str, str], Value]]] = {}
    for step in record.steps:
        if not (swept := sweep_values(step.name)):
            continue
        for value in step.values:
            if _is_number(value.value):
                found.setdefault((_ROUND.sub("", step.name), value.name, value.unit or ""), []).append((swept, value))
    charts = []
    for (name, read, unit), points in found.items():
        axis = next((key for key in reversed(points[0][0]) if _is_axis([swept.get(key, "") for swept, _value in points])), None)
        if axis is None:
            continue
        curves: dict[str, SweepCurve] = {}
        x_unit = ""
        for swept, value in points:
            x, x_unit = swept_number(swept[axis]) or (math.nan, "")
            label = ", ".join(f"{key} = {text}" for key, text in swept.items() if key != axis)
            curve = curves.setdefault(label, SweepCurve(label))
            if value.ok is False:
                curve.bad.append(len(curve.x))
            curve.x.append(x)
            curve.y.append(float(value.value))                      # type: ignore[arg-type]
        bounds = {(value.min, value.max) for _swept, value in points}
        charts.append(SweepChart(name, read, unit, axis, x_unit, list(curves.values()), bounds.pop() if len(bounds) == 1 else (None, None)))
    return charts


def _is_axis(texts: list[str]) -> bool:
    numbers = [swept_number(text) for text in texts]
    return None not in numbers and len({n[0] for n in numbers if n}) > 1 and len({n[1] for n in numbers if n}) == 1


# ---- the files of a run --------------------------------------------------------------------------------------
def file_path(record: RunRecord, name: str) -> Path:
    """Captures of a simulated run are in its folder, those of a real one in the Library."""
    path = Path(name)
    return path if path.is_absolute() or record.folder is None else record.folder / path


def _link(record: RunRecord, name: str, beside: Path) -> str:
    """From a report in the folder `beside`. Within the run's folder a relative one: the folder can be moved."""
    path = file_path(record, name).absolute()
    try:
        return quote(path.relative_to(beside.absolute()).as_posix())
    except ValueError:
        return path.as_uri()


def _pictures(record: RunRecord, step: StepRecord, name: str) -> list[str]:
    """The charts of a capture or a sweep of the LCR meter. Raises whatever reading a damaged file does."""
    from .find import open_record
    from .library import CaptureRecord, LcrSweepRecord

    saved = open_record(file_path(record, name))
    if saved.error:
        raise ValueError(saved.error)
    if isinstance(saved, CaptureRecord):
        return _capture_charts(saved, step.name)
    return _lcr_charts(saved, step.name) if isinstance(saved, LcrSweepRecord) else []


def _capture_charts(saved: Any, title: str) -> list[str]:
    """One chart for each unit."""
    from ..quantities import short_channel_label
    from .report import drawn, thin_minmax, time_unit

    traces = saved.load_capture().traces
    out = []
    for unit in dict.fromkeys(trace.unit for trace in traces.values()):
        lines = []
        for channel, trace in traces.items():
            if trace.unit == unit:
                times, values = thin_minmax(*drawn(trace), _POINTS)
                lines.append(svg.Line(short_channel_label(channel, saved.settings, unit=unit) + (" (clipped)" if trace.clipped else ""),
                                      times, values, colours.trace(channel, False)))
        span = max((float(line.x[-1] - line.x[0]) for line in lines if len(line.x)), default=0.0)
        scale, name = time_unit(span)
        scaled = [svg.Line(line.label, line.x * scale, line.y, line.colour) for line in lines]          # type: ignore[operator]
        out.append(_legend(lines) + svg.chart(scaled, title=title, x_name=f"Time from the trigger ({name})",
                                              y_name=", ".join(line.label for line in lines), y_unit=unit))
    return out


def _lcr_charts(saved: Any, title: str) -> list[str]:
    """The main value and the second one, each against the frequency."""
    from ..instruments.openlcr.workflows import main_quantity

    points, out = saved.load().points, []
    for second in (False, True):
        name, unit = main_quantity(points, secondary=second)
        of = [(p.freq_hz, p.sec_value if second else p.value) for p in points
              if ((p.sec_param, p.sec_unit) if second else (p.param, p.unit)) == (name, unit)]
        shown = [(float(f), float(v)) for f, v in of if f > 0 and v is not None and math.isfinite(v)]
        if len(shown) > 1:
            line = svg.Line(name, *zip(*shown), _LINES[second], points=True)                            # type: ignore[misc]
            out.append(svg.chart([line], title=f"{title}: {name}", x_name="Frequency", x_unit="Hz", y_name=name, y_unit=unit,
                                 log_x=svg.suits_log(line.x)))
    return out


# ---- HTML ----------------------------------------------------------------------------------------------------
_STYLE = """
:root{color-scheme:light}
body{font:15px/1.45 system-ui,'Segoe UI',sans-serif;color:#202020;background:#fff;max-width:1000px;margin:0 auto;padding:24px}
h1{font-size:25px;margin:0}h2{font-size:18px;margin:34px 0 8px}h3{font-size:15px;margin:20px 0 4px}
p{margin:6px 0}.quiet{color:#5f5f5f}
.verdict{border:2px solid;border-left-width:14px;padding:12px 18px;margin:16px 0}
.verdict b{font-size:28px;display:block;line-height:1.2}
.warn{border-left:6px solid #f5a623;background:#fff6e5;padding:8px 14px;margin:8px 0}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;vertical-align:top;padding:4px 10px 4px 0;border-bottom:1px solid #ddd;overflow-wrap:anywhere}
th{border-bottom:2px solid #888}td.n,th.n{text-align:right;white-space:nowrap;padding-right:18px}td.s{white-space:nowrap}
tr.bad td{background:#fdecea}tr.not_run td{color:#5f5f5f}
.facts{width:auto}.facts th{border:0;font-weight:normal;color:#5f5f5f;padding-right:24px;white-space:nowrap}.facts td{border:0}
svg{width:100%;height:auto;display:block}svg text{font:12px system-ui,'Segoe UI',sans-serif;fill:#333}
.key{margin:2px 0 0}.key span{margin-right:18px;white-space:nowrap}.key i{display:inline-block;width:18px;height:3px;margin-right:6px;vertical-align:middle}
figure{margin:0 0 18px;break-inside:avoid}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:12.5px/1.4 Consolas,monospace;background:#f6f6f6;padding:12px}
@media print{h2+.quiet{break-after:avoid}body{max-width:none;padding:0;font-size:11px}h2,h3{break-after:avoid}tr{break-inside:avoid}thead{display:table-header-group}
*{print-color-adjust:exact;-webkit-print-color-adjust:exact}}
""".strip()


def to_html(record: RunRecord, *, beside: Path | None = None) -> str:
    """The whole report as one page without scripts. `beside`: the folder it will be in, for its links to files (default: the
    folder of the run). A file that is missing or damaged is named in its place."""
    from .report import app_version

    beside = beside or record.folder or Path()
    colour = colours.text(_COLOURS.get(record.verdict, "red"), False)
    name = " · ".join(filter(None, (record.plan, record.uut)))
    parts = [f"<h1>{escape(record.plan or 'Test run')}</h1>", f'<p class="quiet">{escape(record.uut or "Test run")}</p>',
             f'<div class="verdict" style="border-color:{colour}"><b style="color:{colour}">{escape(record.verdict)}</b>'
             f"{escape(record.why or VERDICTS.get(record.verdict, ''))}</div>",
             *(f'<p class="warn">{escape(text)}</p>' for text in warnings(record)),
             '<table class="facts">' + "".join(f"<tr><th>{escape(k)}</th><td>{escape(v)}</td></tr>" for k, v in facts(record))
             + "</table>"]
    if bad := [step for step in record.steps if step.status in _BAD]:
        parts += ["<h2>What went wrong</h2>", _table(("Step", "", "Why"), (_row(
            [step.name, STATUS[step.status], step.why or "the run did not end properly"], step.status) for step in bad))]
    if rows := [_row([step.name, value.name, reading(value), limits_of(value), _judged(value)],
                     "failed" if value.ok is False else "", right=(2,)) for step, value in checks(record)]:
        parts += ["<h2>Checks</h2>", _table(("Step", "Reading", "Value", "Has to be", ""), rows, right=(2,))]
    parts += _sweeps_in_html(record)
    parts += _files_in_html(record, beside)
    if record.guards:
        parts += ["<h2>Guards</h2>", _table(("Reading", "Has to be", "Lowest", "Highest", "Last", "Readings", "If not"), (_row(
            [g.read, limits_of(g), _guard_number(g, g.lowest), _guard_number(g, g.highest), _guard_number(g, g.last), str(g.count),
             g.trip], "failed" if record.trip is not None and record.trip.read == g.read else "") for g in record.guards))]
    if record.outputs:
        parts += ["<h2>Outputs at the end</h2>", _table(("Output", "State", ""), (_row(
            [o.name, STATES.get(o.state, o.state), o.detail], "failed" if o.state in ("may_be_on", "unconfirmed") else "")
            for o in record.outputs.values()))]
    if record.roles:
        parts += ["<h2>Instruments</h2>", _table(("Role", "Instrument", "Model", "Channel", "Serial number", "Firmware"), (_row(
            [r.name, r.instrument, r.model, r.channel or "", r.serial, r.firmware]) for r in record.roles.values()))]
    if record.notes:
        parts += ["<h2>Notes</h2>", "<ul>" + "".join(f"<li>{escape(note)}</li>" for note in record.notes) + "</ul>"]
    if record.steps:
        parts += ["<h2>All steps</h2>", _table(("Step", "What", "Result", "", "Start", "Took"), (_row(
            [step.name, f"{step.action} {step.what}".strip(), _result(step), STATUS.get(step.status, step.status), _seconds(step.started),
             _seconds(step.seconds)], step.status, right=(4, 5), whole=3) for step in record.steps), right=(4, 5))]
    if (plan := _plan_text(record)) is not None:
        parts += ["<h2>The plan</h2>", f'<p class="quiet">SHA-256 {escape(record.sha256)}</p>', f"<pre>{escape(plan)}</pre>"]
    parts.append(f'<p class="quiet">Report made by MetriDeck {escape(app_version())} from the record {escape(record.id)}</p>')
    policy = "default-src 'none'; style-src 'unsafe-inline'"
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{escape(f'{record.verdict}: {name}')}</title><style>{_STYLE}</style></head>\n<body>\n" + "\n".join(parts)
            + "\n</body></html>\n")


def _table(head: Iterable[str], rows: Iterable[str], *, right: tuple[int, ...] = ()) -> str:
    """`right`: the columns with numbers."""
    cells = "".join(f'<th{" class=n" if number in right else ""}>{escape(text)}</th>' for number, text in enumerate(head))
    return f"<table><thead><tr>{cells}</tr></thead><tbody>\n" + "\n".join(rows) + "\n</tbody></table>"


def _row(cells: Iterable[str], status: str = "", *, right: tuple[int, ...] = (), whole: int | None = None) -> str:
    """`whole`: a column whose short words are not broken."""
    kind = "bad" if status in _BAD else status
    return (f'<tr class="{kind}">' if kind else "<tr>") + "".join(
        f'<td{" class=n" if number in right else " class=s" if number == whole else ""}>{escape(text)}</td>' for number, text in enumerate(cells)) + "</tr>"


def _judged(value: Value) -> str:
    return "PASS" if value.ok else f"FAIL{f': {value.why}' if value.why and value.value is None else ''}"


def _result(step: StepRecord) -> str:
    said = ", ".join(f"{value.name} {reading(value)}" for value in step.values)
    if step.status in _BAD and step.why:
        said = step.why
    return said + (f" (attempt {step.attempts})" if step.attempts > 1 else "")


def _guard_number(guard: GuardRecord, value: float | str | None) -> str:
    unit = f" {guard.shown_in}" if guard.shown_in else ""
    return "" if value is None else f"{value:.6g}{unit}" if _is_number(value) else str(value)


def _plan_text(record: RunRecord) -> str | None:
    try:
        return None if record.folder is None else (record.folder / PLAN).read_text("utf-8", errors="replace")
    except OSError:
        return None


def _legend(lines: list[svg.Line]) -> str:
    return '<p class="key">' + "".join(f'<span><i style="background:{ln.colour}"></i>{escape(ln.label)}</span>' for ln in lines) + "</p>"


def _sweeps_in_html(record: RunRecord) -> list[str]:
    parts = []
    for chart in (charts := sweep_charts(record))[:MOST_CHARTS]:
        lines = [svg.Line(c.label, c.x, c.y, _LINES[n % len(_LINES)], points=True, bad=frozenset(c.bad)) for n, c in enumerate(chart.curves)]
        drawn = svg.chart(lines, title=chart.title, x_name=chart.swept, x_unit=chart.swept_unit, y_name=chart.reading, y_unit=chart.unit,
                          log_x=svg.suits_log(x for c in chart.curves for x in c.x), limits=chart.limits)
        parts.append(f"<figure><h3>{escape(chart.title)}</h3>{_legend(lines) if len(lines) > 1 else ''}{drawn}</figure>")
    if not parts:
        return []
    hints = ["A dashed red line is a limit, a red cross a reading that did not meet it."] if any(
        c.limits != (None, None) or any(curve.bad for curve in c.curves) for c in charts[:MOST_CHARTS]) else []
    if len(charts) > MOST_CHARTS:
        hints.append(f"Only the first {MOST_CHARTS} of {len(charts)} charts are drawn.")
    return ["<h2>Sweeps</h2>", *(f'<p class="quiet">{hint}</p>' for hint in hints), *parts]


def _files_in_html(record: RunRecord, beside: Path) -> list[str]:
    """Those of steps that went wrong come first if there are too many."""
    files = [(step, name) for step in record.steps for name in step.files]
    if not files:
        return []
    order = sorted(range(len(files)), key=lambda n: (files[n][0].status not in _BAD, n))
    chosen = sorted(order[:MOST_CHARTS])
    parts = ["<h2>Captures</h2>"]
    if record.sim:
        parts.append('<p class="quiet">The simulation file changes what is read, not the waveforms of the simulated scope.</p>')
    for step, name in (files[n] for n in chosen):
        try:
            pictures = "".join(_pictures(record, step, name))
        except Exception as exc:  # noqa: BLE001 - a file can be damaged in any way, and the rest of the report does not depend on it
            pictures = f'<p class="warn">It cannot be shown: {escape(f"{type(exc).__name__}: {exc}")}</p>'
        parts.append(f"<figure><h3>{escape(step.name)}</h3>{pictures}"
                     f'<p class="quiet"><a href="{escape(_link(record, name, beside))}">{escape(Path(name).name)}</a></p></figure>')
    if left := len(files) - len(chosen):
        parts.append(f'<p class="quiet">{left} more {"is" if left == 1 else "are"} not drawn here. The record names every file.</p>')
    return parts


# ---- Excel ---------------------------------------------------------------------------------------------------
_CELL = 32_000                                                      # characters; Excel takes 32,767


def to_excel(record: RunRecord, *, beside: Path | None = None) -> bytes:
    """A workbook: the summary, every reading with what was swept in columns of its own, the steps, the bench, and a chart for each
    reading of a sweep."""
    import xlsxwriter

    beside = beside or record.folder or Path()
    memory = io.BytesIO()
    book = xlsxwriter.Workbook(memory, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False,
                                        "strings_to_numbers": False})
    styles = {"title": {"bold": True, "font_size": 16}, "head": {"bold": True, "bottom": 1}, "wrap": {"text_wrap": True, "valign": "top"},
              "bad": {"font_color": colours.text("red", False), "bold": True}, "link": {"font_color": "blue", "underline": 1},
              "bad_top": {"font_color": colours.text("red", False), "bold": True, "valign": "top"},
              "verdict": {"bold": True, "font_size": 16, "valign": "top", "font_color": colours.text(_COLOURS.get(record.verdict, "red"), False)}}
    formats = {name: book.add_format(style) for name, style in styles.items()}

    def put(sheet: Any, row: int, column: int, value: Any, style: str | None = None) -> None:
        if _is_number(value):
            sheet.write_number(row, column, value, formats.get(style or ""))
        elif value not in (None, ""):
            sheet.write_string(row, column, str(value)[:_CELL], formats.get(style or ""))

    def table(sheet: Any, row: int, head: list[str], rows: Iterable[list[Any]], *, bad: int | None = None) -> int:
        """`bad`: the column that says PASS or FAIL. Returns the row behind it."""
        for column, text in enumerate(head):
            put(sheet, row, column, text, "head")
        for cells in rows:
            row += 1
            for column, value in enumerate(cells):
                put(sheet, row, column, value, "bad" if column == bad and value not in ("PASS", "done", "not reached", "") else None)
        return row + 2

    summary = book.add_worksheet("Summary")
    summary.set_column(0, 0, 34)
    summary.set_column(1, 1, 60)
    summary.set_column(2, 5, 18)
    put(summary, 0, 0, record.plan or "Test run", "title")
    put(summary, 1, 0, record.verdict, "verdict")
    put(summary, 1, 1, record.why or VERDICTS.get(record.verdict, ""), "wrap")
    row = 3
    for text in warnings(record):
        put(summary, row, 0, "Look out", "bad_top")
        put(summary, row, 1, text, "wrap")
        row += 1
    for name, text in facts(record):
        put(summary, row, 0, name)
        put(summary, row, 1, text, "wrap")
        row += 1
    if wrong := [[step.name, step.why or "the run did not end properly", STATUS[step.status]] for step in record.steps if step.status in _BAD]:
        table(summary, row + 1, ["What went wrong", "Why", ""], wrong, bad=2)

    readings = book.add_worksheet("Readings")
    swept = list(dict.fromkeys(key for step in record.steps for key in sweep_values(step.name)))
    head = ["Step", *swept, "Reading", "Value", "Unit", "At least", "At most", "Must be", "Result", "Why", "Start (s)"]
    rows = []
    for step in record.steps:
        here = sweep_values(step.name)
        for value in step.values:
            rows.append([step.name, *(_cell_of(here.get(key)) for key in swept), value.name, value.value, value.unit, value.min, value.max,
                         value.must_be, {True: "PASS", False: "FAIL"}.get(value.ok, ""), value.why, step.started])       # type: ignore[call-overload]
    table(readings, 0, head, rows, bad=len(swept) + 7)
    readings.set_column(0, 0, 42)
    readings.set_column(1, len(swept), 14)
    readings.set_column(len(swept) + 1, len(swept) + 1, 24)
    readings.set_column(len(swept) + 2, len(head), 12)
    readings.set_column(len(swept) + 8, len(swept) + 8, 48)
    readings.freeze_panes(1, 1)
    readings.autofilter(0, 0, max(len(rows), 1), len(head) - 1)

    steps = book.add_worksheet("Steps")
    table(steps, 0, ["Step", "Action", "What", "Result", "Why", "Attempts", "Start (s)", "Took (s)", "File"], (
        [s.name, s.action, s.what, STATUS.get(s.status, s.status), s.why, s.attempts or None, s.started, s.seconds] for s in record.steps), bad=3)
    for number, step in enumerate(record.steps, 1):
        for column, name in enumerate(step.files, 8):
            link = f"external:{_excel_link(record, name, beside)}"
            if steps.write_url(number, column, link, formats["link"], Path(name).name[:255]) != 0:          # (too long for Excel)
                put(steps, number, column, name)
    for column, width in enumerate((42, 16, 70, 12, 60, 10, 10, 10, 40)):
        steps.set_column(column, column, width)
    steps.freeze_panes(1, 1)

    bench = book.add_worksheet("Bench")
    bench.set_column(0, 0, 30)
    bench.set_column(1, 8, 20)
    row = table(bench, 0, ["Role", "Instrument", "Model", "Channel", "Serial number", "Firmware"], (
        [r.name, r.instrument, r.model, r.channel, r.serial, r.firmware] for r in record.roles.values()))
    row = table(bench, row, ["Output", "State at the end", "Detail"], (
        [o.name, STATES.get(o.state, o.state), o.detail] for o in record.outputs.values()))
    row = table(bench, row, ["Guard", "Has to be", "Lowest", "Highest", "Last", "Unit", "Readings", "If not"], (
        [g.read, limits_of(g), g.lowest, g.highest, g.last, g.shown_in, g.count, g.trip] for g in record.guards))
    table(bench, row, ["Notes"], ([note] for note in record.notes))

    if charts := sweep_charts(record)[:MOST_CHARTS]:
        _excel_charts(book, charts)
    for sheet in book.worksheets():                                 # (on paper: as wide as a page, and as many pages as it takes)
        sheet.set_landscape()
        sheet.fit_to_pages(1, 0)
    book.close()
    return memory.getvalue()


def _cell_of(text: str | None) -> Any:
    number = None if text is None else swept_number(text)
    return text if number is None else number[0]


def _excel_link(record: RunRecord, name: str, beside: Path) -> str:
    path = file_path(record, name).absolute()
    return str(path.relative_to(beside.absolute())) if path.is_relative_to(beside.absolute()) else str(path)


def _excel_charts(book: Any, charts: list[SweepChart]) -> None:
    sheet, data = book.add_worksheet("Charts"), book.add_worksheet("Chart data")
    column = 0
    for number, chart in enumerate(charts):
        drawn = book.add_chart({"type": "scatter", "subtype": "straight_with_markers"})
        for n, curve in enumerate(chart.curves):
            label = curve.label or chart.reading
            data.write_string(0, column, f"{chart.swept}{f' ({chart.swept_unit})' if chart.swept_unit else ''}")
            data.write_string(0, column + 1, f"{chart.title}{f', {curve.label}' if curve.label else ''}{f' ({chart.unit})' if chart.unit else ''}")
            data.write_column(1, column, curve.x)
            data.write_column(1, column + 1, curve.y)
            last, colour = len(curve.x), _LINES[n % len(_LINES)]
            drawn.add_series({"name": label, "categories": ["Chart data", 1, column, last, column],
                              "values": ["Chart data", 1, column + 1, last, column + 1], "line": {"color": colour, "width": 1.25},
                              "marker": {"type": "circle", "size": 5, "fill": {"color": colour}, "border": {"color": colour}}})
            column += 2
        ends = [min(x for curve in chart.curves for x in curve.x), max(x for curve in chart.curves for x in curve.x)]
        for word, bound in zip(("at least", "at most"), chart.limits):
            if bound is not None:
                data.write_string(0, column, f"{chart.swept}, {word}")
                data.write_column(1, column, ends)
                data.write_column(1, column + 1, [bound, bound])
                drawn.add_series({"name": word, "categories": ["Chart data", 1, column, 2, column],
                                  "values": ["Chart data", 1, column + 1, 2, column + 1], "marker": {"type": "none"},
                                  "line": {"color": colours.text("red", False), "width": 1, "dash_type": "dash"}})
                column += 2
        log = svg.suits_log(x for curve in chart.curves for x in curve.x)
        drawn.set_title({"name": chart.title, "name_font": {"size": 12}})
        drawn.set_x_axis({"name": f"{chart.swept}{f' ({chart.swept_unit})' if chart.swept_unit else ''}", "crossing": "min",
                          "label_position": "low", **({"log_base": 10} if log else {})})
        drawn.set_y_axis({"name": f"{chart.reading}{f' ({chart.unit})' if chart.unit else ''}", "crossing": "min", "label_position": "low"})
        drawn.set_legend({"position": "bottom"} if len(chart.curves) > 1 or chart.limits != (None, None) else {"none": True})
        drawn.set_size({"width": 720, "height": 300})
        sheet.insert_chart(number * 16, 0, drawn)


# ---- writing them --------------------------------------------------------------------------------------------
def write_html(record: RunRecord, path: str | Path | None = None) -> Path:
    """Default: `report.html` in the folder of the run."""
    path = _where(record, path, HTML)
    atomic_write_text(path, to_html(record, beside=path.parent))
    return path


def write_excel(record: RunRecord, path: str | Path | None = None) -> Path:
    """Default: `report.xlsx` in the folder of the run."""
    path = _where(record, path, EXCEL)
    data = to_excel(record, beside=path.parent)
    try:
        atomic_write_bytes(path, data)
    except PermissionError as exc:
        raise PermissionError(f"Cannot write {path}: {exc.strerror or exc}. Is it open in Excel?") from exc
    return path


def _where(record: RunRecord, path: str | Path | None, name: str) -> Path:
    if path is not None:
        return Path(path)
    if record.folder is None:
        raise ValueError("the record has no folder, so say where the report goes")
    return record.folder / name


__all__ = ["EXCEL", "HTML", "to_excel", "to_html", "write_excel", "write_html"]
