"""The report of a test run: nothing that went wrong is missing from it, and nothing in a record can change the page."""
from __future__ import annotations

import io
import json
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime

import numpy as np
import pytest
from click.testing import CliRunner

from metrideck import FakeLCR
from metrideck.cli import main
from metrideck.config import DeskConfig
from metrideck.records import run_report, svg
from metrideck.records.run_record import (JOURNAL, PLAN, RECORD, GuardRecord, OutputRecord, RoleRecord, RunRecord, StepRecord,
                                          TripRecord, Value)
from metrideck.records.run_report import sweep_charts, sweep_values, swept_number, to_excel, to_html, warnings, write_excel, write_html
from metrideck.waveform import Capture, Trace

from .conftest import capture_at

openpyxl = pytest.importorskip("openpyxl")


def value(number, *, low=4.9, high=5.1, name="dmm.vdc", unit="V") -> Value:
    return Value(name, number, unit, low, high, ok=None if low is high is None else number is not None and low <= number <= high,
                 why="no answer" if number is None else "")


def step(name, *values, status=None, **more) -> StepRecord:
    bad = any(v.ok is False for v in values)
    return StepRecord(name, "measure", "dmm.vdc", status=status or ("failed" if bad else "passed"), why="too low" if bad else "",
                      attempts=1, started=1.0, seconds=0.5, values=list(values), **more)


def run(folder, *steps, verdict="PASS", **more) -> RunRecord:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PLAN).write_text("name: p  # <b>", "utf-8")
    record = RunRecord(id=folder.name, plan="Buck board", uut="SN-001", started="2027-01-02T10:00:00.000+01:00", seconds=75.0, version="0.6.0",
                       verdict=verdict, steps=list(steps), folder=folder, **more)
    record.save()
    return record


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<style>.*?</style>|<[^>]+>", " ", html, flags=re.S))


def cells(data: bytes, sheet: str) -> list[tuple]:
    return list(openpyxl.load_workbook(io.BytesIO(data))[sheet].iter_rows(values_only=True))


# ---- what has to be in it ------------------------------------------------------------------------------------
def test_a_run_that_passed(tmp_path):
    record = run(tmp_path / "r", step("vout", value(5.02)), roles={"dmm": RoleRecord("dmm", "meter", "bench dmm", "owon-xdm1041", serial="A1")})
    page = text_of(to_html(record))
    for words in ("PASS", "Every limit was met", "SN-001", "1 of 1 met", "5.02 V", "4.9 to 5.1 V", "1 min 15 s", "bench dmm", "A1",
                  "name: p # &lt;b&gt;"):
        assert words in page, words
    assert "What went wrong" not in page and "Simulated" not in page


@pytest.mark.parametrize("verdict, record_has, words", [
    ("ERROR", {"outputs": {"rail": OutputRecord("rail", "may_be_on", "no answer")}}, "rail may still be on: no answer. Go and look at it."),
    ("PASS", {"outputs": {"ch3": OutputRecord("ch3", "unconfirmed")}}, "ch3 was switched off, but cannot confirm it"),
    ("TRIPPED", {"not_safe": "fixture"}, "The Safe State was not confirmed: fixture"),
    ("UNFINISHED", {}, "The run did not end properly"),
    ("PASS", {"simulated": True}, "the verdict means nothing"),
    ("PASS", {"simulated": True, "sim": "good.yaml"}, "the result says nothing about a board")])
def test_what_nobody_may_overlook_is_in_both_reports(tmp_path, verdict, record_has, words):
    record = run(tmp_path / "r", step("vout", value(5.0)), verdict=verdict, **record_has)
    page = text_of(to_html(record))
    assert words in page and page.index(words) < page.index("Checks")
    assert any(words in str(cell) for row in cells(to_excel(record), "Summary") for cell in row)


def test_what_may_be_on_comes_first():
    record = RunRecord(simulated=True, not_safe="x", outputs={"a": OutputRecord("a", "off"), "b": OutputRecord("b", "may_be_on")})
    assert warnings(record)[0].startswith("b may still be on")


def test_a_pass_only_at_the_second_attempt_is_said(tmp_path):
    again = step("vout", value(5.0))
    again.attempts = 2
    page = text_of(to_html(run(tmp_path / "r", again)))
    assert "Passed only when it was repeated: vout" in page and "(attempt 2)" in page


def test_every_kind_of_failure_is_listed(tmp_path):
    record = run(tmp_path / "r", step("low", value(4.7)), step("none", value(None)), step("broken", status="error"),
                 step("cut", status="running"), step("later", status="not_run"), verdict="FAIL")
    html = to_html(record)
    wrong, listed = html[html.index("What went wrong"):html.index("<h2>Checks")], text_of(html[html.index("<h2>Checks"):])
    assert all(name in wrong for name in ("low", "none", "broken", "cut")) and "later" not in wrong
    assert "no value" in listed and "FAIL: no answer" in listed and "not reached" in listed
    rows = cells(to_excel(record), "Readings")
    assert [(r[0], r[2], r[7]) for r in rows[1:]] == [("low", 4.7, "FAIL"), ("none", None, "FAIL")]


def test_a_guard_that_tripped(tmp_path):
    guards = [GuardRecord("fixture.t", "THERMAL_TRIP", max=80.0, count=9, last=83.5, lowest=41.0, highest=83.5, shown_in="degC")]
    record = run(tmp_path / "r", step("soak", status="aborted"), verdict="TRIPPED", guards=guards,
                 trip=TripRecord("THERMAL_TRIP", "fixture.t", "fixture.t 83.5 degC", 83.5, "degC", 315.8))
    page = text_of(to_html(record))
    assert "THERMAL_TRIP 315.800 s after the start: fixture.t 83.5 degC" in page and "at most 80 41 degC 83.5 degC" in page


def test_of_a_run_that_only_has_its_journal(tmp_path):
    folder = tmp_path / "r"
    folder.mkdir()
    (folder / JOURNAL).write_text(json.dumps({
        "event": "run_started", "t": 0.0, "at": "2027-01-02T10:00:00+01:00", "id": "r", "plan": "p", "source": "", "sha256": "", "uut": "",
        "operator": "", "version": "1", "simulated": False, "roles": [], "steps": [{"name": "vout", "action": "measure"}]}) + "\n", "utf-8")
    record = RunRecord.load(folder)
    assert "UNFINISHED" in text_of(to_html(record)) and cells(to_excel(record), "Summary")[1][0] == "UNFINISHED"


def test_an_empty_record():
    assert "UNFINISHED" in to_html(RunRecord()) and to_excel(RunRecord())
    with pytest.raises(ValueError, match="no folder"):
        write_html(RunRecord())


# ---- what may not be in it -----------------------------------------------------------------------------------
NASTY = "<script>alert('x')</script>\"&"


def test_no_text_of_a_record_is_taken_for_html(tmp_path):
    bad = step(f"a{NASTY}[x=1].b", value(1.0, name=NASTY, unit=NASTY))
    more = step(f"a{NASTY}[x=2].b", value(2.0, name=NASTY, unit=NASTY))
    bad.why = bad.what = NASTY
    record = run(tmp_path / "r", bad, more, verdict="FAIL", why=NASTY, operator=NASTY, notes=[NASTY], guards=[GuardRecord(NASTY, NASTY, must_be=NASTY)],
                 roles={"r": RoleRecord(NASTY, NASTY, NASTY, NASTY)}, outputs={"o": OutputRecord(NASTY, NASTY, NASTY)})
    record.plan = record.uut = record.version = NASTY
    page = to_html(record)
    assert "<script" not in page and "default-src 'none'" in page
    assert set(re.findall(r"<(\w+)", page)) <= {"html", "head", "meta", "title", "style", "body", "h1", "h2", "h3", "p", "b", "div", "table", "thead",
                                               "tbody", "tr", "th", "td", "ul", "li", "pre", "figure", "svg", "path", "text", "rect", "circle"}


def test_no_text_of_a_record_is_a_formula(tmp_path):
    record = run(tmp_path / "r", step("=1+1", value(5.0, name="=2+2")), why="=3+3", notes=["=4+4", "http://x.example"])
    book = openpyxl.load_workbook(io.BytesIO(to_excel(record)))
    found = [c for sheet in book for row in sheet.iter_rows() for c in row if str(c.value).startswith("=")]
    assert len(found) >= 4 and all(c.data_type == "s" for c in found)


# ---- sweeps --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name, swept", [
    ("vout", {}), ("load[i=0.5].vout", {"i": "0.5"}), ("a[x=1,y=2 V].b[z=on].c", {"x": "1", "y": "2 V", "z": "on"}), ("a[x=1, 2,y=3].b", {"x": "1, 2", "y": "3"})])
def test_what_was_swept(name, swept):
    assert sweep_values(name) == swept


@pytest.mark.parametrize("text, number", [("500m", (0.5, "")), ("1.59k", (1590.0, "")), ("50 mV", (0.05, "V")), ("on", None), ("", None),
                                          ("x V", None), ("5 apples", None)])
def test_a_swept_number(text, number):
    found = swept_number(text)
    assert found == (None if number is None else (pytest.approx(number[0]), number[1]))


def test_the_innermost_sweep_is_the_axis():
    record = RunRecord(steps=[step(f"v[v_in={v}].i[i_out={i}].vout", value(5.0 - i * v / 20)) for v in (10, 12) for i in (0.1, 0.5, 1.0)])
    [chart] = sweep_charts(record)
    assert (chart.name, chart.swept, chart.limits) == ("v.i.vout", "i_out", (4.9, 5.1))
    assert [(c.label, c.x, c.bad) for c in chart.curves] == [("v_in = 10", [0.1, 0.5, 1.0], [1, 2]), ("v_in = 12", [0.1, 0.5, 1.0], [1, 2])]


def test_a_sweep_of_words_has_no_axis():
    assert not sweep_charts(RunRecord(steps=[step(f"s[mode={mode}].vout", value(5.0)) for mode in ("slow", "fast")]))
    words = RunRecord(steps=[step(f"s[i={i},mode={m}].vout", value(5.0)) for i in (1, 2) for m in ("slow", "fast")])
    assert [(c.swept, [curve.label for curve in c.curves]) for c in sweep_charts(words)] == [("i", ["mode = slow", "mode = fast"])]


def test_limits_that_change_within_a_sweep_are_not_drawn():
    [chart] = sweep_charts(RunRecord(steps=[step("s[i=1].v", value(1.0, low=0, high=2)), step("s[i=2].v", value(2.0, low=1, high=3))]))
    assert chart.limits == (None, None)


def test_a_sweep_in_both_reports(tmp_path):
    record = run(tmp_path / "r", *(step(f"load[i_out={i}].vout", value(v)) for i, v in (("100m", 5.0), ("1.0", 4.7))), verdict="FAIL")
    page = to_html(record)
    assert page.count("<svg") == 1 and "load.vout: dmm.vdc against i_out" in page and "stroke-dasharray" in page and "l10 10" in page
    data = to_excel(record)
    assert [row[:4] for row in cells(data, "Readings")] == [("Step", "i_out", "Reading", "Value"), ("load[i_out=100m].vout", 0.1, "dmm.vdc", 5),
                                                           ("load[i_out=1.0].vout", 1, "dmm.vdc", 4.7)]
    assert cells(data, "Chart data")[1:] == [(0.1, 5, 0.1, 4.9, 0.1, 5.1), (1, 4.7, 1, 4.9, 1, 5.1)]
    assert len(openpyxl.load_workbook(io.BytesIO(data))["Charts"]._charts) == 1


# ---- captures ------------------------------------------------------------------------------------------------
def test_a_capture_of_the_library(tmp_path, library):
    saved = library.save_capture(capture_at(9), name="SN-001 ripple", settings={})
    record = run(tmp_path / "r", step("ripple", value(5.0), files=[str(saved.npz)]))
    page = to_html(record)
    assert page.count("<svg") == 1 and saved.npz.as_uri() in page and "CH1" in page and "cannot be shown" not in page


def test_a_capture_in_the_folder_of_the_run_has_a_link_that_moves_with_it(tmp_path):
    from metrideck.records.library import Library

    folder = tmp_path / "r #1"
    saved = Library(folder / "captures").save_capture(capture_at(9), name="a", settings={})
    record = run(folder, step("ripple", files=[saved.npz.relative_to(folder).as_posix()]))
    assert 'href="captures/' in to_html(record)
    assert 'href="file:' in to_html(record, beside=tmp_path / "elsewhere")
    assert "%231/captures/" in to_html(record, beside=tmp_path)
    folder.rename(tmp_path / "moved")
    assert "<svg" in to_html(RunRecord.load(tmp_path / "moved"))


def test_volts_and_amps_are_not_on_one_axis(tmp_path, library):
    wave = np.sin(np.arange(400) / 10)
    both = Capture({1: Trace(1, wave, 1e6, 1.0, 0.0), 2: Trace(2, wave, 1e6, 1.0, 0.0, unit="A")}, True, datetime(2026, 12, 1))
    saved = library.save_capture(both, name="a", settings={})
    assert to_html(run(tmp_path / "r", step("s", files=[str(saved.npz)]))).count("<svg") == 2


def test_an_lcr_sweep(tmp_path, library):
    with FakeLCR() as meter:
        saved = library.save_lcr_sweep(meter.sweep((100, 1000, 10000), name="C4"))
    page = to_html(run(tmp_path / "r", step("c4", files=[str(saved.path)])))
    assert page.count("<svg") == 2 and "Frequency" in page and "cannot be shown" not in page


@pytest.mark.parametrize("damage", [lambda f: f.unlink(), lambda f: f.write_bytes(b""), lambda f: f.write_bytes(b"PK\x03\x04 no")])
def test_a_file_that_is_gone_or_damaged_is_named(tmp_path, library, damage):
    saved = library.save_capture(capture_at(9), name="a", settings={})
    damage(saved.npz)
    page = to_html(run(tmp_path / "r", step("ripple", value(5.0), files=[str(saved.npz)])))
    assert "It cannot be shown" in page and saved.npz.name in page and "1 of 1 met" in page


def test_with_too_many_captures_those_that_failed_are_drawn(tmp_path, library, monkeypatch):
    monkeypatch.setattr(run_report, "MOST_CHARTS", 2)
    saved = library.save_capture(capture_at(9), name="a", settings={})
    steps = [step(f"s{n}", value(4.0 if n == 4 else 5.0), files=[str(saved.npz)]) for n in range(5)]
    page = to_html(run(tmp_path / "r", *steps, verdict="FAIL"))
    assert page.count("<svg") == 2 and "<h3>s4</h3>" in page and "3 more are not drawn here" in page


# ---- the chart itself ----------------------------------------------------------------------------------------
def drawn(xs, ys, **more):
    return svg.chart([svg.Line("a", xs, ys, "#000000", points=True)], title="t", x_name="x", y_name="y", **more)


@pytest.mark.parametrize("xs, ys", [([1, 2], [5, 5]), ([1, 1], [0, 0]), ([0, 1], [1e-12, 2e-12]), ([0, 1], [-1e12, 1e12]), ([1, 2, 3], [1, math.nan, 2]),
                                    ([1, 2, 3], [math.inf, 1, 2]), ([0, 1e-9], [5, 5.0000001])])
def test_any_numbers_give_a_drawing_within_its_frame(xs, ys):
    root = ET.fromstring(drawn(xs, ys))
    marks = root.findall("circle")
    assert len(marks) == sum(map(math.isfinite, ys)) and "nan" not in ET.tostring(root, "unicode") and "inf" not in ET.tostring(root, "unicode")
    assert all(0 <= float(m.get("cx")) <= svg.WIDTH and 0 <= float(m.get("cy")) <= svg.HEIGHT for m in marks)
    assert 2 <= len(root.findall("text")) < 40


def test_nothing_to_draw():
    assert drawn([], []) == drawn([1], [math.nan]) == drawn([0, -1], [1, 2], log_x=True) == ""


def test_a_gap_is_not_bridged():
    path = ET.fromstring(drawn([1, 2, 3, 4, 5], [1, 2, math.nan, 2, 1])).findall("path")[-1].get("d")
    assert path.count("M") == 2


def test_a_logarithmic_axis():
    marks = ET.fromstring(drawn([100, 1000, 10000], [1, 2, 3], log_x=True, x_unit="Hz"))
    xs = [float(m.get("cx")) for m in marks.findall("circle")]
    assert xs[1] - xs[0] == pytest.approx(xs[2] - xs[1], abs=0.2) and "x (kHz)" in "".join(marks.itertext())
    assert svg.suits_log([100, 1000, 10000]) and not svg.suits_log([0, 1, 1000]) and not svg.suits_log([1, 1000]) and not svg.suits_log([1, 2, 3])


def test_ticks_say_which_numbers_they_stand_for():
    words = [t.text for t in ET.fromstring(drawn([0, 1], [4.7, 5.1], y_unit="V")).findall("text")]
    assert "4.7" in words and "5.0" in words and "y (V)" in words
    assert "10k" in [t.text for t in ET.fromstring(drawn([159, 1590, 15900], [1, 2, 3], log_x=True)).findall("text")]
    assert "y (mV)" in [t.text for t in ET.fromstring(drawn([0, 1], [0.001, 0.02], y_unit="V")).findall("text")]


# ---- metrideck report ----------------------------------------------------------------------------------------
def report(*args, code=0):
    result = CliRunner().invoke(main, ["--json", "report", *map(str, args)])
    assert result.exit_code == code, result.output
    return json.loads(result.stdout) if code == 0 else result.stderr


def test_the_report_of_a_run_by_name_folder_or_file():
    folder = DeskConfig().runs_dir / "2027-01-02_100000_Buck board_SN-001"
    run(folder, step("vout", value(5.0)))
    for text in (folder.name, folder, folder / RECORD):
        (folder / "report.html").unlink(missing_ok=True)
        [answer] = report(text)
        assert answer["verdict"] == "PASS" and (folder / "report.html").is_file() and (folder / "report.xlsx").is_file(), text


def test_reports_of_runs_into_another_folder(tmp_path):
    for name in ("a", "b"):
        run(tmp_path / name, step("vout", value(5.0)))
    report(tmp_path / "a", tmp_path / "b", "--out", tmp_path / "out")
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["a.html", "a.xlsx", "b.html", "b.xlsx"]
    assert not (tmp_path / "a" / "report.html").exists()


def test_what_a_report_of_a_run_refuses(tmp_path, library):
    library.save_capture(capture_at(9), name="Rail", settings={})
    run(tmp_path / "a", step("vout", value(5.0)))
    assert "either test runs or other records" in report(tmp_path / "a", "Rail", code=2)
    assert "no option but --out" in report(tmp_path / "a", "--name", "x", code=2)
    (tmp_path / "a" / RECORD).write_text("{", "utf-8")
    assert report(tmp_path / "a", code=2)


def test_runs_are_listed_and_a_damaged_one_is_named():
    runs = DeskConfig().runs_dir
    run(runs / "1", step("vout", value(5.0)))
    run(runs / "2", step("vout", value(4.0)), verdict="FAIL", simulated=True)
    run(runs / "3", step("vout", value(5.0)))
    (runs / "3" / RECORD).write_text("{", "utf-8")
    (runs / "no run").mkdir()
    assert [(r["kind"], r["name"], r["verdict"]) for r in report("--list")] == [("run", "2", "FAIL"), ("run", "1", "PASS")]
    plain = CliRunner().invoke(main, ["report", "--list"])
    assert "2  FAIL (simulated)" in plain.stdout and "left out 3" in plain.stderr


def test_a_workbook_that_is_open_in_excel(tmp_path, monkeypatch):
    record = run(tmp_path / "r", step("vout", value(5.0)))

    def refuse(*_args):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(run_report, "atomic_write_bytes", refuse)
    with pytest.raises(PermissionError, match="Is it open in Excel"):
        write_excel(record)
