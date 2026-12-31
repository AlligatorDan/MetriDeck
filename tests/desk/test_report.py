import math
from datetime import datetime

import numpy as np
import pytest

from metrideck import colours, quantities as qty
from metrideck.records import analyses, report
from metrideck.records.library import Library
from metrideck.waveform import Capture, Trace

from .conftest import make_capture

openpyxl = pytest.importorskip("openpyxl")
NOW = datetime(2026, 11, 18, 14, 32)


def _record(tmp_path, cap=None, settings=None):
    lib = Library(tmp_path / "caps")
    return lib, lib.save_capture(cap or make_capture(), name="run", settings=settings or {})


def _text(path):
    wb = openpyxl.load_workbook(path)
    return wb, "\n".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)


def test_thin_minmax_keeps_extremes():
    t = np.arange(1_000_000) / 1e6
    v = np.zeros(1_000_000)
    v[123_457] = 9.0
    v[700_001] = -7.0
    tt, vv = report.thin_minmax(t, v)
    assert len(tt) <= 5000 and len(tt) == len(vv)
    assert vv.max() == 9.0 and vv.min() == -7.0
    assert np.all(np.diff(tt) >= 0)
    t2, v2 = report.thin_minmax(t[:100], v[:100])
    assert len(t2) == 100


def test_csv_full_resolution_past_one_million(tmp_path):
    n = 1_200_000
    tr = Trace(1, np.linspace(0, 1, n), 1e6, 1.0, 0.0)
    p = tmp_path / "big.csv"
    report.write_trace_csv(p, tr)
    lines = p.read_text().splitlines()
    assert len(lines) == n + 1
    assert lines[0] == "time_s,volts"


def test_default_selection_and_saved_overlay():
    d = report.selection({})
    assert d["details"] and d["links"] and not d["histogram_chart"] and not d["full_events"] and not d["generator"]
    s = report.selection({"histogram_chart": True, "details": False, "bogus": True})
    assert s["histogram_chart"] and not s["details"] and "bogus" not in s
    assert set(s) == set(report.SECTIONS)


def test_export_folder_layout(tmp_path):
    lib, rec = _record(tmp_path)
    out = report.export_report([rec], name="bench run", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    assert out.name == "2026-11-18_1432_bench run"
    names = {p.name for p in out.iterdir()}
    stem = rec.npz.stem
    assert {f"{stem}_ch1.csv", f"{stem}_ch2.csv", rec.npz.name} <= names
    xlsx = next(out.glob("*.xlsx"))
    wb = openpyxl.load_workbook(xlsx)
    assert wb.sheetnames == ["Summary", "Chart data"]
    assert all(ws.sheet_state == "visible" for ws in wb)
    assert wb.active.title == "Summary"
    assert len(wb["Summary"]._charts) >= 2
    links = [c.hyperlink.location or c.hyperlink.target for ws in wb for r in ws.iter_rows() for c in r if c.hyperlink]
    assert any(f"{stem}_ch1.csv" in l for l in links) and any(f"{stem}_ch2.csv" in l for l in links)
    _, txt = _text(xlsx)
    assert "CH1" in txt and "Peak-to-peak (V)" in txt


@pytest.mark.parametrize("fresh,label", [(False, "Frozen frame"), (None, "Freshness unknown")])
def test_export_retains_acquisition_status_and_labels_panel_readings(tmp_path, fresh, label):
    cap = make_capture()
    cap.fresh = fresh
    _, rec = _record(tmp_path, cap, settings={":CHANnel1:SCALe": "0.01"})
    out = report.export_report([rec], name="provenance", sections=report.selection({"details": False}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        assert label in txt
        assert "Panel readings for reference" in txt
        assert ("channel offsets read at download" in txt) is (fresh is False)
    finally:
        wb.close()


def test_folder_name_literal(tmp_path):
    _, rec = _record(tmp_path)
    out = report.export_report([rec], name="bench_run", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    assert out.name == "2026-11-18_1432_bench_run"


def test_analysis_sections_from_sidecar(tmp_path):
    lib, rec = _record(tmp_path)
    cap = rec.load_capture()
    for tool, ch, p in (("events", 1, {"kind": "pulses", "width_gt": 1e-5}), ("spectrum", 2, {"unit": "dBV"})):
        lib.add_analysis(rec, analyses.entry(analyses.run(cap.channel(ch), tool, p)))
    # an entry whose channel is missing must not abort the export
    lib.add_analysis(rec, {"tool": "events", "channel": 4, "params": {"kind": "pulses"}, "summary": {}, "error": None})
    out = report.export_report([rec], name="a", sections=report.selection({}), reports_dir=tmp_path / "rep", now=NOW)
    stem = rec.npz.stem
    names = {p.name for p in out.iterdir()}
    assert f"{stem}_ch1_events_1.csv" in names and f"{stem}_ch2_spectrum_2.csv" in names
    wb, txt = _text(next(out.glob("*.xlsx")))
    assert "Count" in txt and "Fundamental" in txt and "THD" in txt and "CH4" in txt
    assert "Find events – pulses, CH1" in txt and "wider than 10 µs" in txt
    assert len(wb["Summary"]._charts) >= 3


def test_optional_sections_off_by_default(tmp_path):
    lib, rec = _record(tmp_path, settings={":DDS:FREQ": "1000"})
    cap = rec.load_capture()
    lib.add_analysis(rec, analyses.entry(analyses.run(cap.channel(1), "stats", {"kind": "histogram"})))
    lib.add_analysis(rec, analyses.entry(analyses.run(cap.channel(1), "events", {"kind": "pulses", "width_gt": 1e-5})))
    out = report.export_report([rec], name="a", sections=report.selection({}), reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    assert len(wb["Summary"]._charts) == 2          # waveform only
    assert "Generator" not in txt
    on = report.selection({"histogram_chart": True, "full_events": True, "generator": True})
    out2 = report.export_report([rec], name="b", sections=on, reports_dir=tmp_path / "rep", now=NOW)
    wb2, txt2 = _text(next(out2.glob("*.xlsx")))
    assert len(wb2["Summary"]._charts) == 3
    assert "Generator" in txt2 and "1 kHz" in txt2


def test_existing_folder_gets_suffix(tmp_path):
    _, rec = _record(tmp_path)
    a = report.export_report([rec], name="x", sections=report.selection({}), reports_dir=tmp_path / "rep", now=NOW)
    b = report.export_report([rec], name="x", sections=report.selection({}), reports_dir=tmp_path / "rep", now=NOW)
    c = report.export_report([rec], name="x", sections=report.selection({}), reports_dir=tmp_path / "rep", now=NOW)
    assert (a.name, b.name, c.name) == ("2026-11-18_1432_x", "2026-11-18_1432_x_2", "2026-11-18_1432_x_3")


def test_locked_xlsx_raises_clear_error(tmp_path, monkeypatch):
    real = report._unique_folder

    def blocked(reports_dir, base):
        f = real(reports_dir, base)
        (f / "x.xlsx").mkdir()              # a real write failure: the target path is a directory
        return f
    monkeypatch.setattr(report, "_unique_folder", blocked)
    _, rec = _record(tmp_path)
    with pytest.raises(PermissionError, match=r"x\.xlsx"):
        report.export_report([rec], name="x", sections=report.selection({}), reports_dir=tmp_path / "rep", now=NOW)
    assert list((tmp_path / "rep").iterdir()) == []


def test_user_text_is_literal(tmp_path):
    lib = Library(tmp_path / "caps")
    rec = lib.save_capture(make_capture(), name="=1+1", notes="http://x", settings={":DDS:FREQ": "=2+2"})
    out = report.export_report([rec], name="lit", sections=report.selection({"generator": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    ws = openpyxl.load_workbook(next(out.glob("*.xlsx")))["Summary"]
    cells = {c.value: c for r in ws.iter_rows() for c in r if c.value is not None}
    for text in ("=1+1", "http://x", "=2+2"):
        assert cells[text].data_type == "s" and cells[text].hyperlink is None


def test_full_events_truncated_at_row_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "_EXCEL_ROWS", 80)
    lib, rec = _record(tmp_path, make_capture(points=40000, freq=1e3))
    cap = rec.load_capture()
    lib.add_analysis(rec, analyses.entry(analyses.run(cap.channel(1), "events", {"kind": "pulses", "width_gt": 1e-5})))
    out = report.export_report([rec], name="t", sections=report.selection({"full_events": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    ws = openpyxl.load_workbook(next(out.glob("*.xlsx")))["Summary"]
    assert ws.max_row <= 80
    assert any("Truncated" in str(c.value) for r in ws.iter_rows() for c in r if c.value)


# ---- final review ----------------------------------------------------------------------

def test_failure_before_close_removes_partial_folder(tmp_path, monkeypatch):
    _, rec = _record(tmp_path)

    def full(path, trace):
        raise OSError("disk full")
    monkeypatch.setattr(report, "write_trace_csv", full)
    with pytest.raises(OSError, match="disk full"):
        report.export_report([rec], name="x", sections=report.selection({}), reports_dir=tmp_path / "rep", now=NOW)
    assert list((tmp_path / "rep").iterdir()) == []


def test_corrupt_npz_with_sidecar_is_an_error_line(tmp_path):
    lib, bad = _record(tmp_path)
    good = lib.save_capture(make_capture(), name="good", settings={})
    bad.npz.write_bytes(b"not a zip")
    out = report.export_report([bad, good], name="r", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    assert "Could not read" in txt and bad.npz.name in txt
    assert f"{good.npz.stem}_ch1.csv" in {p.name for p in out.iterdir()}
    assert "good" in txt


def test_non_dict_analysis_entries_are_error_lines(tmp_path):
    lib, rec = _record(tmp_path)
    lib.add_analysis(rec, analyses.entry(analyses.run(rec.load_capture().channel(1), "measurements", {})))
    rec = lib.list_captures()[0]
    raw = __import__("json").loads(rec.sidecar.read_text("utf-8"))
    raw["analyses"] = ["junk", 3] + raw["analyses"]
    rec.sidecar.write_text(__import__("json").dumps(raw), "utf-8")
    rec = lib.list_captures()[0]
    out = report.export_report([rec], name="r", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    assert txt.count("not a valid analysis entry") == 2
    assert "Frequency" in txt                 # the good entry after them is still reported


def test_export_uses_the_sidecar_as_it_is_now(tmp_path):
    """An analysis run after the caller got its record still goes into the report (stale-record bug)."""
    lib, rec = _record(tmp_path)
    stale = lib.list_captures()[0]                      # the Report tab's list, made before the analysis
    lib.add_analysis(rec, analyses.entry(analyses.run(rec.load_capture().channel(1), "measurements", {})))
    assert stale.analyses == []
    out = report.export_report([stale], name="a", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    _, txt = _text(next(out.glob("*.xlsx")))
    assert "Measurements, CH1" in txt and "Rise time (10–90 %)" in txt


def test_setup_section_and_number_formats(tmp_path):
    settings = {":CHANnel1:SCALe": "2", ":CHANnel1:COUPling": "DC", ":CHANnel1:PROBe": "10",
                ":CHANnel1:DISPlay": "1", ":TIMebase:SCALe": "0.0005", ":TRIGger:EDGe:SOURce": "CHANnel1",
                ":TRIGger:EDGe:LEVel": "2.48", ":TRIGger:EDGe:SLOPe": "RISe", ":TRIGger:SWEep": "AUTO"}
    _, rec = _record(tmp_path, settings=settings)
    out = report.export_report([rec], name="a", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    for text in ("Instrument setup", "2 V/div", "10×", "500 µs/div", "2.48 V", "rising", "auto", "4 k"):
        assert text in txt, text
    ws = wb["Summary"]
    cap_cell = next(c for r in ws.iter_rows() for c in r if c.value == "Captured")
    assert isinstance(ws.cell(cap_cell.row, 2).value, datetime)
    assert ws.page_setup.orientation == "landscape" and int(ws.page_setup.scale) == report.PRINT_SCALE


def test_thin_log_keeps_low_decades_and_peaks():
    f = np.arange(1, 200_001) * 10.0                    # 10 Hz .. 2 MHz
    a = np.full(len(f), -100.0)
    a[199] = -9.0                                       # 2 kHz
    ff, aa = report.thin_log(f, a)
    assert len(ff) <= 2000 and -9.0 in aa
    assert np.sum(ff < 10_000) > 300                    # the low decades keep their detail


def _anchors(ws):
    return sorted(c.anchor._from.row for c in ws._charts)


def test_pages_never_split_a_chart_and_each_capture_starts_a_page(tmp_path):
    lib = Library(tmp_path / "caps")
    recs = []
    for i in range(3):
        rec = lib.save_capture(make_capture(), name=f"run {i}", settings={":TIMebase:SCALe": "0.0005"})
        for e in ({"tool": "measurements", "channel": 1, "params": {}},
                  {"tool": "spectrum", "channel": 1, "params": dict(analyses.DEFAULT_SPECTRUM)},
                  {"tool": "stats", "channel": 1, "params": {"kind": "periods"}}):
            rec = lib.add_analysis(rec, e)
        recs.append(rec)
    out = report.export_report(recs, name="pages", sections=report.selection({"waveform_overlay": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb = openpyxl.load_workbook(next(out.glob("*.xlsx")))
    ws = wb["Summary"]
    breaks = sorted(b.id for b in ws.row_breaks.brk)            # a break after row id (1-based)
    pages = [1] + [b + 1 for b in breaks]                       # first row of each page, 1-based
    for start, end in zip(pages, pages[1:] + [ws.max_row + 1]):
        assert end - start <= report._PAGE_ROWS, (start, end)
    titles = [c.row for row in ws.iter_rows() for c in row if c.value in ("run 0", "run 1", "run 2")
              and c.column == 1 and c.font.sz == 16]
    assert all(r in pages for r in titles[1:]), (titles, pages)
    for top in [r + 1 for r in _anchors(ws)]:                   # chart rows top .. top + 15
        page = max(p for p in pages if p <= top)
        nxt = min([p for p in pages if p > page] or [10 ** 9])
        assert top + report._CHART_ROWS - 1 < nxt, (top, pages)


def test_report_numbers_in_display_units(tmp_path):
    lib, rec = _record(tmp_path)
    rec = lib.add_analysis(rec, {"tool": "stats", "channel": 1, "params": {"kind": "periods"}})
    out = report.export_report([rec], name="u", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    assert "Number (SI units)" not in txt and "Unit" in txt
    assert "Time (ms, 0 = trigger)" in txt or "Time (µs, 0 = trigger)" in txt

def test_nice_step_and_frequency_axis_format():
    assert report._nice_step(0.875) == 1 and report._nice_step(0.15) == 0.2 and report._nice_step(3) == 5
    assert report._nice_step(0) == 0
    assert "0.##" not in report._FREQ_FORMAT


# ---- colour ------------------------------------------------------------------------------------

def _hex(c):
    return c[-6:].upper()


def test_key_numbers_and_headings_in_channel_colours(tmp_path):
    from metrideck import colours
    lib, rec = _record(tmp_path)
    cap = rec.load_capture()
    rec = lib.add_analysis(rec, analyses.entry(analyses.run(cap.channel(2), "measurements", {})))
    rec = lib.add_analysis(rec, {"tool": "measurements", "params": {}})          # no channel recorded
    out = report.export_report([rec], name="c", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    ws = openpyxl.load_workbook(next(out.glob("*.xlsx")))["Summary"]
    col_a = {}
    for row in ws.iter_rows(max_col=1):
        if row[0].value is not None:
            col_a.setdefault(str(row[0].value), row[0])
    start = col_a["Key numbers per channel"].row
    for ch, text in ((1, "8A6500"), (2, "00628C")):
        cell = next(ws.cell(r, 1) for r in range(start, start + 5) if ws.cell(r, 1).value == f"CH{ch}")
        tint = _hex(colours.blend(colours.trace(ch, False), "#ffffff", colours.REPORT_TINT))
        assert cell.font.b and _hex(cell.font.color.rgb) == text
        assert _hex(cell.fill.fgColor.rgb) == tint
        nums = [ws.cell(cell.row, c) for c in range(2, 8) if isinstance(ws.cell(cell.row, c).value, (int, float))]
        assert nums and all(_hex(n.fill.fgColor.rgb) == tint and n.number_format != "General" for n in nums)
    heading = col_a["Measurements, CH2"]
    assert heading.font.b and _hex(heading.font.color.rgb) == "00628C"
    plain = col_a["Measurements, CHNone"]                # (describe() has no wording for a missing channel)
    assert plain.font.b and (plain.font.color is None or plain.font.color.type == "theme")      # default colour


def test_four_channel_report_colours_c_and_d(tmp_path):
    """A four-input capture: C and D get their own colours in the key-number rows (the name, the tint of the
    row) and in the charts' series, as A and B do. Only the channels the app colours are tinted."""
    import zipfile

    from metrideck import colours
    lib, rec = _record(tmp_path, cap=make_capture(channels=(1, 2, 3, 4)))
    out = report.export_report([rec], name="four", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    xlsx = next(out.glob("*.xlsx"))
    ws = openpyxl.load_workbook(xlsx)["Summary"]
    start = next(row[0].row for row in ws.iter_rows(max_col=1) if row[0].value == "Key numbers per channel")
    for ch in (3, 4):
        cell = next(ws.cell(r, 1) for r in range(start, start + 6) if ws.cell(r, 1).value == f"CH{ch}")
        tint = _hex(colours.blend(colours.trace(ch, False), "#ffffff", colours.REPORT_TINT))
        assert cell.font.b and _hex(cell.font.color.rgb) == _hex(colours.text(ch, False))
        assert _hex(cell.fill.fgColor.rgb) == tint
        nums = [ws.cell(cell.row, c) for c in range(2, 8) if isinstance(ws.cell(cell.row, c).value, (int, float))]
        assert nums and all(_hex(n.fill.fgColor.rgb) == tint for n in nums)
    with zipfile.ZipFile(xlsx) as z:
        chart_xml = "\n".join(z.read(n).decode("utf-8") for n in z.namelist()
                              if n.startswith("xl/charts/chart") and n.endswith(".xml")).upper()
    for ch in (3, 4):
        assert _hex(colours.trace(ch, False)) in chart_xml


# ---- units, A/B labels, envelopes ----------------------------------------------------------------

METER_SETTINGS = {"Instrument": "Fluke 123", "Channel 1 label": "A", "Channel 2 label": "B",
                  "Serial port": "COM6"}


def _meter_capture(unit="A", envelope=False, channels=(1, 2), points=4000):
    """A Fluke-like capture: the meter's unit and, with `envelope`, min/max pairs around a midpoint."""
    t = np.arange(points) / 1e6
    lo = np.where(np.sin(2 * np.pi * 1e3 * t) >= 0, 1.5, -0.5)
    hi = lo + 1.0
    traces = {}
    for ch in channels:
        traces[ch] = Trace(ch, (lo + hi) / 2 if envelope else lo.copy(), 1e6, 0.0, 0.0,
                           sample_resolution=0.001, unit=unit, envelope=(lo, hi) if envelope else None)
    return Capture(traces, True, datetime(2026, 11, 18, 9, 30, 15))


def _chart_axis_texts(xlsx):
    import re
    import zipfile
    out = []
    with zipfile.ZipFile(xlsx) as z:
        for name in sorted(n for n in z.namelist() if n.startswith("xl/charts/chart") and n.endswith(".xml")):
            out += re.findall(r"<a:t>(.*?)</a:t>", z.read(name).decode("utf-8"))
    return out


def test_report_labels_units_csv_header(tmp_path):
    lib, rec = _record(tmp_path, _meter_capture(envelope=True), settings=METER_SETTINGS)
    out = report.export_report([rec], name="bench", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    for ch in (1, 2):
        csv = next(p for p in out.iterdir() if p.name.endswith(f"_ch{ch}.csv"))
        raw = csv.read_bytes()
        assert raw.startswith(b"time_s,value_A,value_A_min,value_A_max\n"), raw[:40]    # the meter's unit, not 'volts'
        assert len(csv.read_bytes().splitlines()) == 4001            # every sample, plus the header
    wb, txt = _text(next(out.glob("*.xlsx")))
    for text in ("A", "B", "A, B", "Peak-to-peak (A)", "Minimum (A)", "Maximum (A)", "Frequency (Hz)"):
        assert text in txt, text
    assert "CH1" not in txt and "volts" not in txt.lower()
    assert "computed on the middle between them" in txt                # min/max: what the numbers are
    wb.close()
    _, vrec = _record(tmp_path / "scope", make_capture(), settings={})
    out2 = report.export_report([vrec], name="scope", sections=report.selection({}),
                                reports_dir=tmp_path / "rep2", now=NOW)
    csv = next(p for p in out2.iterdir() if p.name.endswith("_ch1.csv"))
    assert csv.read_bytes().startswith(b"time_s,volts\n")             # A1: a scope capture keeps its header
    wb2, txt2 = _text(next(out2.glob("*.xlsx")))
    assert "Peak-to-peak (V)" in txt2 and "CH1, CH2" in txt2
    wb2.close()


def test_csv_header_with_a_non_ascii_unit_is_utf8(tmp_path):
    p = tmp_path / "ohm.csv"
    report.write_trace_csv(p, Trace(1, np.array([1.0, 2.5]), 1e6, 0.0, 0.0, unit="Ω"))
    raw = p.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")                            # Excel needs the mark to read UTF-8
    assert raw[3:].split(b"\n", 1)[0] == b"time_s,value_\xce\xa9"     # 'Ω' as UTF-8
    assert raw.decode("utf-8-sig").splitlines()[0] == "time_s,value_Ω"
    body = raw.decode("utf-8-sig").splitlines()[1:]
    assert [ln.split(",")[1] for ln in body] == ["1", "2.5"]     # the values, with time relative to the trigger


def test_report_mixed_units_label_each_row(tmp_path):
    cap = Capture({1: Trace(1, np.array([0.0, 5.0] * 20), 1e6, 1.0, 0.0, unit="V"),
                   2: Trace(2, np.array([0.0, 2.0] * 20), 1e6, 0.0, 0.0, sample_resolution=0.01, unit="A")},
                  True, datetime(2026, 11, 18, 9, 30, 15))
    lib, rec = _record(tmp_path, cap, settings=METER_SETTINGS)
    out = report.export_report([rec], name="mix", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    _, txt = _text(next(out.glob("*.xlsx")))
    assert "A (V)" in txt and "B (A)" in txt                 # no unit in the header when the rows differ


def test_report_chart_axes_use_unit(tmp_path):
    lib, rec = _record(tmp_path, _meter_capture(), settings=METER_SETTINGS)
    cap = rec.load_capture()
    lib.add_analysis(rec, analyses.entry(analyses.run(cap.channel(1), "stats", {"kind": "histogram"})))
    out = report.export_report([rec], name="a", sections=report.selection({"histogram_chart": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    texts = _chart_axis_texts(next(out.glob("*.xlsx")))
    assert "Amps (A)" in texts and "A waveform" in texts and "A histogram" in texts
    assert "Volts (V)" not in texts and "CH1 waveform" not in texts
    _, vrec = _record(tmp_path / "scope", make_capture(), settings={})
    out2 = report.export_report([vrec], name="a", sections=report.selection({}), reports_dir=tmp_path / "rep2",
                                now=NOW)
    assert _chart_axis_texts(next(out2.glob("*.xlsx"))) == [
        "CH1 waveform", "Time (ms, 0 = trigger)", "Volts (V)",
        "CH2 waveform", "Time (ms, 0 = trigger)", "Volts (V)"]           # A1: today's titles, in order


def test_report_fluke_setup_table_uses_readable_names_and_values(tmp_path):
    settings = {
        **METER_SETTINGS,
        "Fluke identity": "FLUKE 123;V02.04;2009-01-12;English,French",
        ":CHANnel1:COUPling": "DC",
        ":CHANnel2:COUPling": "AC",
        ":CHANnel1:SCALe": "0.5",
        ":CHANnel2:SCALe": "2",
        ":CHANnel1:POSition": "-3",
        ":CHANnel2:POSition": "1",
        "Fluke first sample (s from trigger)": "-2e-05",
        "Fluke waveform clock": "20261201 193920",
        "A range": "500 mV/div",
        "B range": "2 V/div",
        "A position": "-3.00 div",
        "B position": "+1.00 div",
        "Timebase": "500 µs/div",
    }
    _, rec = _record(tmp_path, _meter_capture(unit="V"), settings=settings)
    out = report.export_report([rec], name="fluke", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        for wanted in ("Fluke 123 · firmware V02.04 (2009-01-12)", "A coupling", "B coupling",
                       "First sample", "-20 µs from trigger", "Meter clock", "2026-12-01 19:39:20",
                       "500 mV/div", "2 V/div", "A position", "-3.00 div", "B position", "+1.00 div",
                       "500 µs/div"):
            assert wanted in txt, wanted
        for raw_key in (":CHANnel1:COUPling", ":CHANnel1:SCALe", ":CHANnel1:POSition",
                        ":CHANnel2:POSition", "Channel 1 label",
                        "Fluke identity", "Fluke first sample", "Fluke waveform clock"):
            assert raw_key not in txt, raw_key
    finally:
        wb.close()


def test_report_fluke_acquisition_never_says_freshness_unknown(tmp_path):
    cap = _meter_capture(unit="V")
    cap.fresh = None
    _, rec = _record(tmp_path, cap, settings=METER_SETTINGS)
    out = report.export_report([rec], name="fluke_fresh", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        assert "Freshness unknown" not in txt
        assert "Meter capture" in txt
        assert "Panel readings for reference" not in txt     # read in the same hold as the traces
    finally:
        wb.close()


def test_report_missing_channel_on_b_only_fluke_capture_uses_input_name(tmp_path):
    cap = _meter_capture(unit="V", channels=(2,))
    b_only_settings = {"Instrument": "Fluke 123", "Channel 2 label": "B", "Serial port": "COM6"}
    lib, rec = _record(tmp_path, cap, settings=b_only_settings)
    lib.add_analysis(rec, {"tool": "measurements", "channel": 1, "params": {}, "summary": {"vpp": 1.0}})
    out = report.export_report([rec], name="b_only", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        assert "Measurements, A" in txt
        assert "A is not in this capture" in txt
        assert "CH1" not in txt
    finally:
        wb.close()


def test_invalid_channel_in_saved_analysis_is_reported_and_export_continues(tmp_path):
    import json

    lib, rec = _record(tmp_path)
    rec = lib.add_analysis(rec, analyses.entry(analyses.run(rec.load_capture().channel(1), "measurements", {})))
    raw = json.loads(rec.sidecar.read_text("utf-8"))
    raw["analyses"] = [
        {"tool": "measurements", "channel": [], "params": {}},
        {"tool": "events", "channel": "x", "params": {"kind": "pulses"}},
        {"tool": "measurements", "channel": True, "params": {}},
    ] + raw["analyses"]
    rec.sidecar.write_text(json.dumps(raw), "utf-8")
    rec = lib.list_captures()[0]

    out = report.export_report([rec], name="bad_ch", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        assert txt.count("Could not run:") >= 3
        assert "Measurements, CH[]" in txt
        assert "Find events – pulses, CHx" in txt
        assert "Frequency" in txt
    finally:
        wb.close()


def test_numeric_string_channel_in_saved_analysis_runs_like_the_int(tmp_path):
    """N9: `"channel": "1"` was the form the old runner accepted with `int()`; the export must run it
    as channel 1 with its label and units, not write `Could not run: ValueError: invalid channel '1'`.
    Booleans, lists and non-numeric strings keep being rejected."""
    import json

    cap = make_capture()
    cap.traces[1] = Trace(1, cap.traces[1].volts, 1e6, 1.0, 0.0, unit="A")
    lib, rec = _record(tmp_path, cap=cap, settings={"Channel 1 label": "A"})
    rec = lib.add_analysis(rec, analyses.entry(analyses.run(rec.load_capture().channel(1), "measurements", {})))
    raw = json.loads(rec.sidecar.read_text("utf-8"))
    raw["analyses"] = [
        {"tool": "measurements", "channel": "1", "params": {}},
        {"tool": "measurements", "channel": "x", "params": {}},
        {"tool": "measurements", "channel": True, "params": {}},
        {"tool": "measurements", "channel": [], "params": {}},
    ] + raw["analyses"]
    rec.sidecar.write_text(json.dumps(raw), "utf-8")
    rec = lib.list_captures()[0]

    out = report.export_report([rec], name="str_ch", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        assert "invalid channel '1'" not in txt
        assert txt.count("Measurements, A") >= 2            # the int entry and the "1" entry both ran with label
        assert txt.count("Frequency") >= 2                  # both measurement result tables
        assert txt.count("RMS") >= 2 and "\nA\n" in txt     # trace unit A preserved
        assert "Could not run: ValueError: invalid channel 'x'" in txt
        assert "Could not run: ValueError: invalid channel True" in txt
        assert "Could not run: ValueError: invalid channel []" in txt
    finally:
        wb.close()


def test_report_section_wording():
    assert report.SECTIONS["waveform_overlay"][0] == "All channels in one chart"
    assert report.SECTIONS["setup"][0] == "Instrument setup (inputs, timebase, trigger)"
    assert report.SECTIONS["generator"][0] == "Generator settings (Hantek only)"


M1_PRODUCT = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}


def _math_cap():
    """CH1 0-5 V square, CH2 a 1 V sine measured in amps: M1 = CH1 x CH2 is in watts."""
    cap = make_capture()
    cap.traces[2] = Trace(2, cap.traces[2].volts, 1e6, 1.0, 0.0, unit="A")
    return cap


def test_report_includes_math_channel(tmp_path):
    import zipfile

    cap = _math_cap()
    lib, rec = _record(tmp_path, cap=cap)
    rec = lib.set_math(rec, [M1_PRODUCT])
    out = report.export_report([rec], name="math", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    xlsx = next(out.glob("*.xlsx"))
    wb = openpyxl.load_workbook(xlsx)
    labels = [c.value for r in wb["Summary"].iter_rows() for c in r if isinstance(c.value, str)]
    row = next(c.row for r in wb["Summary"].iter_rows() for c in r
               if isinstance(c.value, str) and c.value.startswith("M1 CH1 × CH2"))
    assert wb["Summary"].cell(row, 1).value == "M1 CH1 × CH2 (W)"   # mixed units: the unit is shown
    vpp = wb["Summary"].cell(row, 3).value                         # the peak-to-peak column
    assert vpp == pytest.approx(np.ptp(cap.traces[1].volts * cap.traces[2].volts), rel=0.05)
    with zipfile.ZipFile(xlsx) as z:
        charts = "".join(z.read(n).decode("utf-8") for n in z.namelist() if n.startswith("xl/charts/"))
    assert "M1 CH1 × CH2" in charts and colours.math_colour("M1", False)[1:].lower() in charts.lower()
    csv = out / f"{rec.npz.stem}_m1.csv"
    assert csv.exists()
    lines = csv.read_text("utf-8").splitlines()
    assert lines[0] == "time_s,value_W"
    assert len(lines) == cap.traces[1].volts.size + 1
    got = np.array([float(x.split(",")[1]) for x in lines[1:11]])
    assert np.allclose(got, cap.traces[1].volts[:10] * cap.traces[2].volts[:10], atol=1e-6)


def test_report_unavailable_math_skipped(tmp_path):
    lib, rec = _record(tmp_path, cap=make_capture(channels=(1,)))
    rec = lib.set_math(rec, [M1_PRODUCT])
    out = report.export_report([rec], name="math", sections=report.selection({}), reports_dir=tmp_path / "rep",
                               now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        assert "M1" not in txt and "Could not" not in txt
    finally:
        wb.close()
    assert not list(out.glob("*_m1.csv"))


def test_report_math_analysis_entry(tmp_path):
    cap = _math_cap()
    lib, rec = _record(tmp_path, cap=cap)
    rec = lib.set_math(rec, [M1_PRODUCT])
    res = analyses.rerun({"channel": "M1", "tool": "measurements", "params": {}}, cap, [M1_PRODUCT])
    assert res.error is None
    rec = lib.add_analysis(rec, analyses.entry(res, channel="M1", math=M1_PRODUCT))
    out = report.export_report([rec], name="math", sections=report.selection({"analyses": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    _, txt = _text(next(out.glob("*.xlsx")))
    assert "M1 CH1 × CH2" in txt and "Peak-to-peak" in txt
    assert "Could not run" not in txt


def test_report_math_analysis_without_its_definition_says_why(tmp_path):
    cap = _math_cap()
    lib, rec = _record(tmp_path, cap=cap)
    rec = lib.add_analysis(rec, analyses.entry(analyses.rerun({"channel": "M1", "tool": "measurements",
                                                               "params": {}}, cap, [M1_PRODUCT]),
                                               channel="M1", math=M1_PRODUCT))
    out = report.export_report([rec], name="math", sections=report.selection({"analyses": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    _, txt = _text(next(out.glob("*.xlsx")))
    assert "M1 is not defined" in txt



def _chart_xml(xlsx, chart_title):
    """The XML of the chart whose title is `chart_title`."""
    import zipfile

    with zipfile.ZipFile(xlsx) as z:
        for n in z.namelist():
            if n.startswith("xl/charts/"):
                xml = z.read(n).decode("utf-8")
                if f"<a:t>{chart_title}</a:t>" in xml:
                    return xml
    raise AssertionError(f"no chart titled {chart_title!r}")


def _axis_titles(xml):
    """(primary, secondary) value-axis titles: the vertical axes, left ('l') and right ('r'). An axis with no
    title gives None."""
    import re

    titles = {}
    for m in re.finditer(r"<c:valAx>.*?</c:valAx>", xml, re.S):
        block = m.group(0)
        pos = re.search(r'axPos val="(\w)"', block).group(1)
        found = re.findall(r"<a:t>(.*?)</a:t>", block)
        titles[pos] = found[0] if found else None
    return titles.get("l"), titles.get("r")


def test_non_finite_math_samples_export_as_gaps(tmp_path):
    """M1 = CH1 / CH2 is 0/0 (NaN) where both inputs are zero, and inf where only CH2 is. The single chart and
    the overlay, of a trace long enough to be thinned, must export their non-finite samples as blank cells
    inside the chart's own data range, not abort the workbook."""
    cap = make_capture(points=12_000)
    cap.traces[2] = Trace(2, cap.traces[2].volts, 1e6, 1.0, 0.0, unit="A")
    cap.traces[1].volts[::100] = 0.0
    cap.traces[2].volts[::100] = 0.0
    cap.traces[2].volts[50::100] = 0.0            # CH1 non-zero there: a division by zero (inf)
    lib, rec = _record(tmp_path, cap=cap)
    rec = lib.set_math(rec, [{"id": "M1", "expr": {"op": "div", "args": [{"ch": 1}, {"ch": 2}]}}])
    out = report.export_report([rec], name="nan", sections=report.selection({"waveform_overlay": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb = openpyxl.load_workbook(next(out.glob("*.xlsx")))
    data = wb["Chart data"]
    values = [c.value for r in data.iter_rows() for c in r]
    assert not [v for v in values if isinstance(v, float) and not math.isfinite(v)]
    stem = rec.npz.stem
    single = [c.column for c in data[1] if isinstance(c.value, str) and c.value.startswith(f"{stem} M1 ")
              and "Time" not in c.value]
    overlay = [c.column for c in data[1] if isinstance(c.value, str) and c.value.startswith("M1 ")
               and "Time" not in c.value]
    assert len(single) == 1 and len(overlay) == 1
    for kind, col in (("single chart", single[0]), ("overlay", overlay[0])):
        rows = [r for r in range(2, data.max_row + 1) if data.cell(r, col).value is not None]
        assert rows, kind
        inside = [data.cell(r, col).value for r in range(rows[0], rows[-1] + 1)]
        assert None in inside, kind                # a gap inside the trace's own data range
        assert all(isinstance(v, (int, float)) for v in inside if v is not None), kind
    _chart_xml(next(out.glob("*.xlsx")), "All channels")
    _chart_xml(next(out.glob("*.xlsx")), "M1 CH1 ÷ CH2 waveform")


def test_overlay_secondary_axis_title_and_legend_units(tmp_path):
    """CH1 in volts, CH2 in amps, M1 = CH1 x CH2 in watts: one secondary axis that cannot carry three units,
    so its title names no unit; the legend names each series' unit."""
    cap = _math_cap()
    lib, rec = _record(tmp_path, cap=cap)
    rec = lib.set_math(rec, [M1_PRODUCT])
    out = report.export_report([rec], name="math", sections=report.selection({"waveform_overlay": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    xml = _chart_xml(next(out.glob("*.xlsx")), "All channels")
    primary, secondary = _axis_titles(xml)
    assert primary == qty.axis_title("V")
    assert secondary == "Other channels"
    for legend in ("CH1 (V)", "CH2 (A)", "M1 CH1 × CH2 (W)"):
        assert f"<c:v>{legend}</c:v>" in xml


def test_overlay_secondary_axis_carries_a_shared_unit(tmp_path):
    lib, rec = _record(tmp_path, cap=make_capture())
    out = report.export_report([rec], name="v", sections=report.selection({"waveform_overlay": True}),
                               reports_dir=tmp_path / "rep", now=NOW)
    _, secondary = _axis_titles(_chart_xml(next(out.glob("*.xlsx")), "All channels"))
    assert secondary == qty.axis_title("V")


def test_custom_unit_csv_header_is_two_fields(tmp_path):
    import csv

    volts = np.linspace(0, 1, 5)
    p = tmp_path / "custom.csv"
    report.write_trace_csv(p, Trace(1, volts, 1e6, 1.0, 0.0, unit="m,s"))
    with open(p, encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["time_s", "value_m,s"]
    assert len(rows) == len(volts) + 1 and all(len(r) == 2 for r in rows)
    q = tmp_path / "ohm.csv"
    report.write_trace_csv(q, Trace(1, volts, 1e6, 1.0, 0.0, unit="Ω"))
    assert q.read_bytes().startswith(b"\xef\xbb\xbf")          # non-ASCII header: UTF-8 with a BOM
    with open(q, encoding="utf-8-sig", newline="") as f:
        assert next(csv.reader(f)) == ["time_s", "value_Ω"]


@pytest.mark.parametrize("unit", ["a\nb", "a\rb", "a\r\nb"])
def test_line_break_in_unit_stays_one_header_record(tmp_path, unit):
    """A CR or LF in a unit is quoted: the header is one record of two fields, and the data follows it."""
    import csv

    volts = np.linspace(0, 1, 4)
    p = tmp_path / "break.csv"
    report.write_trace_csv(p, Trace(1, volts, 1e6, 1.0, 0.0, unit=unit))
    with open(p, encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["time_s", f"value_{unit}"]
    assert len(rows) == len(volts) + 1 and all(len(r) == 2 for r in rows)


def test_dimensionless_csv_header_and_no_empty_parens(tmp_path):
    import csv
    volts = np.linspace(-0.5, 0.5, 4)
    p = tmp_path / "dimless.csv"
    report.write_trace_csv(p, Trace(0, volts, 1e6, 0.0, 0.0, unit=""))
    with open(p, encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["time_s", "value"]


def test_export_report_bundles_same_sidecar_it_rendered(tmp_path, monkeypatch):
    import json
    from metrideck.records import library, report
    from metrideck.waveform import Capture

    lib = library.Library(tmp_path / "lib")
    t = np.arange(200) / 1e5
    cap = Capture({1: Trace(1, np.sin(2 * np.pi * 1000 * t), 1e5, 1.0, 0.0, unit="V"),
                   2: Trace(2, np.cos(2 * np.pi * 1000 * t), 1e5, 0.5, 0.0, unit="A")}, triggered=True)
    rec = lib.save_capture(cap, name="cap", settings={})
    m1_mul = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
    m1_sub = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 1}]}}
    rec = lib.set_math(rec, [m1_mul])

    orig_block = report._record_block
    injected = False

    def rewrite_during_render(book, r, folder, sections, row, *, first=False):
        nonlocal injected
        if not injected:
            injected = True
            lib.set_math(r, [m1_sub])
        return orig_block(book, r, folder, sections, row, first=first)

    monkeypatch.setattr(report, "_record_block", rewrite_during_render)
    out = report.export_report([rec], name="rep", sections={"details": True}, reports_dir=tmp_path / "reports")
    bundled = json.loads((out / rec.sidecar.name).read_text(encoding="utf-8"))
    assert bundled["math"] == [m1_mul]


def test_report_skips_bad_entry_and_keeps_the_next(tmp_path, int_digit_limit):
    """P6: a stored channel of thousands of digits is one bad entry, not an aborted export."""
    import json

    lib, rec = _record(tmp_path)
    rec = lib.add_analysis(rec, analyses.entry(analyses.run(rec.load_capture().channel(1), "measurements", {})))
    raw = json.loads(rec.sidecar.read_text("utf-8"))
    raw["analyses"] = [{"tool": "measurements", "channel": "9" * 5000, "params": {}},
                       {"tool": "measurements", "channel": "0_1", "params": {}}] + raw["analyses"]
    rec.sidecar.write_text(json.dumps(raw), "utf-8")
    rec = lib.list_captures()[0]

    out = report.export_report([rec], name="huge_ch", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb, txt = _text(next(out.glob("*.xlsx")))
    try:
        assert txt.count("Could not run:") == 1
        assert txt.count("Frequency") >= 2                  # the "0_1" entry and the stored int entry ran
    finally:
        wb.close()
