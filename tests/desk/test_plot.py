"""WaveformView: responsiveness, cursors, zoom (Qt offscreen)."""
import os
import time
from datetime import datetime

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from metrideck.desk.plot import WaveformView  # noqa: E402
from metrideck.waveform import Capture, Trace  # noqa: E402

from .conftest import make_capture  # noqa: E402


def _math(op="sub", a=1, b=2, mid="M1"):
    args = [{"ch": a}] if b is None else [{"ch": a}, {"ch": b}]
    return {"id": mid, "expr": {"op": op, "args": args}}


def _diff(v, a=1, b=2):
    """M1 = a - b, the old A - B toggle."""
    v.set_math([_math("sub", a, b)])



def test_big_capture_view_is_responsive(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    cap = make_capture(points=4_000_000)
    t0 = time.perf_counter()
    v.show_capture(cap)
    assert time.perf_counter() - t0 < 1.5
    assert len(v.curves) == 2
    for c in v.curves.values():
        assert c.opts["downsampleMethod"] == "peak"
        assert c.opts["autoDownsample"] is True
        assert c.opts["clipToView"] is True


def test_cursor_readout(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())          # 1 MSa/s, CH1 square at 1 kHz, 0..5 V
    v.set_cursors(0.0, 0.0005)
    text = v.readout_text()
    assert "Time" in text and "CH1 (V)" in text and "CH2 (V)" in text
    assert "500.0 µs" in text and "2.000 kHz" in text
    assert v.readout.toolTip() == "Drag the A and B cursors on the plot"
    v.set_cursors(-0.00025, 0.0)
    text = v.readout_text()
    assert "250.0 µs" in text and "4.000 kHz" in text
    v.clear()
    assert v.readout_text() == ""
    assert not v.readout.isVisible()


def test_zoom_to(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    v.zoom_to(-0.001, 0.0015)
    (x0, x1), _ = v.plot.viewRange()
    assert x0 == pytest.approx(-0.001) and x1 == pytest.approx(0.0015)


def test_theme_colours_and_trigger_marker(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.apply_theme(False)
    assert v.plot.backgroundBrush().color().name() == "#ffffff"
    v.apply_theme(True)
    assert v.plot.backgroundBrush().color().name() == "#1e1e1e"
    assert v.trigger_marker.value() == 0


def test_each_channel_has_its_own_axis_title_and_trigger_level(qtbot):
    from metrideck.desk.plot import capture_title
    v = WaveformView()
    qtbot.addWidget(v)
    cap = make_capture()
    settings = {":CHANnel1:SCALe": "2", ":CHANnel1:COUPling": "DC", ":CHANnel2:SCALe": "0.5",
                ":TRIGger:EDGe:SOURce": "CHANnel1", ":TRIGger:EDGe:LEVel": "2.5"}
    v.set_info(capture_title("bench", cap), settings)
    v.show_capture(cap)
    assert v.curves[1].getViewBox() is v.plot.getPlotItem().vb
    assert v.curves[2].getViewBox() is v.vb2               # CH2 scaled on its own (right) axis
    assert "CH1 (V) · 2 V/div · DC" in v.plot.getAxis("left").labelText
    assert "500 mV/div" in v.plot.getAxis("right").labelText
    assert v.level_marker.isVisible() and v.level_marker.value() == 2.5
    assert "bench" in v.plot.getPlotItem().titleLabel.text and "points" in v.plot.getPlotItem().titleLabel.text
    assert "CH1 (V)" in v.readout_text() and "CH2 (V)" in v.readout_text()
    v.set_emphasis(2)
    assert v.curves[1].opts["pen"].color().name() != v.colours[1] and v.curves[2].opts["pen"].color().name() == v.colours[2]


def test_scope_divisions_shared_grid_and_fit(qtbot):
    from metrideck.desk.plot import DIVS, division_range
    v = WaveformView()
    qtbot.addWidget(v)
    cap = make_capture()
    v.show_capture(cap)
    for ch, vb in ((1, v.plot.getPlotItem().vb), (2, v.vb2)):
        lo, hi = division_range(cap.traces[ch])
        assert hi - lo == pytest.approx(2 * DIVS * cap.traces[ch].vdiv)
        y0, y1 = vb.viewRange()[1]
        assert y0 <= lo and y1 >= hi and (y1 - y0) < 1.1 * (hi - lo)
    v.fit()
    y0, y1 = v.vb2.viewRange()[1]
    v2 = cap.traces[2].volts
    assert y0 < v2.min() and y1 > v2.max() and (y1 - y0) < 1.5 * (v2.max() - v2.min())
    v.reset_view()
    assert not v.fitted


def test_light_theme_cursors_title_and_empty_state(qtbot):
    from PySide6.QtGui import QColor
    v = WaveformView()
    qtbot.addWidget(v)
    v.show()
    assert v.empty_label.isVisible() and not v.cursors[0].isVisible()
    v.set_info("bench", {})
    v.show_capture(make_capture())
    assert not v.empty_label.isVisible() and v.cursors[0].isVisible()
    v.apply_theme(False)
    a = QColor(v.cursors[0].pen.color())
    assert a.lightness() < 100                          # dark on the white plot
    assert "#202020" in v.plot.getPlotItem().titleLabel.text or \
        v.plot.getPlotItem().titleLabel.opts.get("color") in ("#202020", QColor("#202020"))


def test_level_line_hidden_for_other_trigger_modes_and_dimmed(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    s = {":TRIGger:EDGe:SOURce": "CHANnel1", ":TRIGger:EDGe:LEVel": "2.5", ":TRIGger:MODE": "EDGE"}
    v.set_info("x", s)
    v.show_capture(make_capture())
    assert v.level_marker.isVisible()
    v.set_emphasis(2)
    assert v.level_marker.pen.color().name() != v.colours[1]
    v.set_info("x", {**s, ":TRIGger:MODE": "PULSe"})
    assert not v.level_marker.isVisible()


def test_a_long_record_is_decimated_but_keeps_its_envelope(qtbot):
    """The screen shows the whole record, but not a copy of it: the pairs keep every extreme."""
    import numpy as np
    from metrideck.desk.plot import MAX_PAIRS
    from metrideck.waveform import Capture, Trace

    n = 200_000
    volts = np.zeros(n)
    volts[12345] = 7.0                     # a peak
    volts[60000] = -3.0                    # and a dip
    cap = Capture({1: Trace(1, volts, 1e6, 1.0, 0.0)}, True)
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(cap)
    x, y = v.curves[1].getOriginalDataset()
    assert len(x) <= 2 * MAX_PAIRS                     # not a copy of the record
    assert y.min() == volts.min() and y.max() == volts.max()      # its envelope is kept
    block = -(-n // MAX_PAIRS)                         # samples per block
    assert x[0] == pytest.approx(-(n // 2) / 1e6, abs=block / 1e6)
    assert x[-1] == pytest.approx((n - 1 - n // 2) / 1e6, abs=block / 1e6)
    shown_x, shown_y = v.curves[1].getData()           # what the screen draws
    assert shown_y.min() == volts.min() and shown_y.max() == volts.max()

def _span(cap):
    from metrideck.desk.plot import _time_span
    return _time_span(next(iter(cap.traces.values())))


def test_time_axis_stays_within_the_capture(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(800, 400)
    cap = make_capture()
    v.show_capture(cap)
    t0, t1 = _span(cap)
    vb = v.plot.getPlotItem().vb
    v.plot.setXRange(t0 - 10 * (t1 - t0), t1 + 10 * (t1 - t0), padding=0)       # zoom out past the record
    x0, x1 = vb.viewRange()[0]
    assert x0 >= t0 - 1e-12 and x1 <= t1 + 1e-12
    v.zoom_to(t0, t0 + (t1 - t0) / 10)
    vb.translateBy(x=-(t1 - t0))                                               # pan past the start
    assert vb.viewRange()[0][0] >= t0 - 1e-12
    vb.translateBy(x=10 * (t1 - t0))                                           # and past the end
    assert vb.viewRange()[0][1] <= t1 + 1e-12


def test_time_limits_follow_a_new_capture(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(800, 400)
    v.show_capture(make_capture(points=1000))
    wide = make_capture(points=8000)
    v.show_capture(wide)
    t0, t1 = _span(wide)
    x0, x1 = v.plot.getPlotItem().vb.viewRange()[0]
    assert x0 == pytest.approx(t0) and x1 == pytest.approx(t1)


def test_cursors_stay_within_the_capture(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    cap = make_capture()
    v.show_capture(cap)
    t0, t1 = _span(cap)
    v.cursors[0].setValue(t0 - 1.0)
    v.cursors[1].setValue(t1 + 1.0)
    assert v.cursors[0].value() == pytest.approx(t0) and v.cursors[1].value() == pytest.approx(t1)


def test_view_mode_buttons_show_which_is_active(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    assert v.reset_button.isCheckable() and v.fit_button.isCheckable()
    assert v.reset_button.isChecked() and not v.fit_button.isChecked()
    v.fit()                                                  # also what the F shortcut calls
    assert v.fit_button.isChecked() and not v.reset_button.isChecked()
    v.fit_button.click()                                     # clicking the active one keeps it active
    assert v.fit_button.isChecked() and v.fitted
    v.reset_button.click()
    assert v.reset_button.isChecked() and not v.fit_button.isChecked() and not v.fitted


@pytest.mark.parametrize("dark", [True, False])
def test_active_view_mode_is_filled(qtbot, dark):
    from metrideck import colours
    v = WaveformView()
    qtbot.addWidget(v)
    v.apply_theme(dark)
    on_fill, on_text = colours.TOGGLE_ON[dark]
    for b in (v.reset_button, v.fit_button):
        css = b.styleSheet()
        assert ":checked" in css and on_fill in css and on_text in css
    assert colours.contrast(on_text, on_fill) >= 4.5
    assert colours.contrast(on_fill, colours.WINDOW[dark]) >= 3.0           # the active one stands out


def test_clear_restores_pyqtgraphs_own_unlimited_range(qtbot):
    from metrideck.desk.plot import NO_LIMIT
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    v.clear()
    limits = v.plot.getPlotItem().vb.state["limits"]
    assert limits["xLimits"] == [-NO_LIMIT, NO_LIMIT]          # None breaks pyqtgraph once an axis is in log mode
    assert limits["xRange"] == [None, None]


# ---- units, A/B labels and min/max envelopes ---------------------------------------------------------

FLUKE_SETTINGS = {"Instrument": "Fluke 123", "Channel 1 label": "A", "Channel 2 label": "B",
                  ":CHANnel1:COUPling": "DC"}
GOLDEN = "golden_hantek_task5.txt"                 # the Hantek text as of 8ac9316 (see tools/…)
GOLDEN_NOW = datetime(2026, 11, 18, 14, 32)
GOLDEN_SETTINGS = {":CHANnel1:SCALe": "2", ":CHANnel1:COUPling": "DC", ":CHANnel2:SCALe": "0.5",
                   ":TIMebase:SCALe": "0.0005", ":TRIGger:EDGe:SOURce": "CHANnel1",
                   ":TRIGger:EDGe:LEVel": "2.5", ":TRIGger:EDGe:SLOPe": "RISe", ":TRIGger:MODE": "EDGE",
                   ":TRIGger:SWEep": "AUTO", ":DDS:FREQ": "1000", ":DDS:TYPE": "SQUare",
                   ":DDS:SWITch": "1"}


def _meter_capture(unit="A", envelope=None, channels=(1,), points=2000):
    """A Fluke-like capture: the meter's unit on the trace, an envelope band when given."""
    t = np.arange(points) / 1e6
    lo = np.where(np.sin(2 * np.pi * 1e3 * t) >= 0, 2.0, 0.0)
    if envelope is not None:
        lo = np.full(points, -envelope)
    hi = lo if envelope is None else np.full(points, envelope)
    mid = (lo + hi) / 2 if envelope is not None else lo
    traces = {ch: Trace(ch, mid, 1e6, 0.0, 0.0, sample_resolution=0.001, unit=unit,
                        envelope=None if envelope is None else (lo, hi)) for ch in channels}
    return Capture(traces, True, datetime(2026, 11, 18, 9, 30, 15))


def _golden_sections():
    import pathlib
    text = (pathlib.Path(__file__).parent / GOLDEN).read_text("utf-8")
    out = {}
    for block in text.split("\n\n"):
        head, _, body = block.partition("\n")
        if head.startswith("[") and head.endswith("]"):
            out[head[1:-1]] = body.removesuffix("\n")
    return out


def test_plot_axis_label_and_unit(qtbot):
    from metrideck.desk.plot import channel_label, short_channel_label
    assert channel_label(1, None) == "CH1 (V)"                      # today's text, for every existing call
    assert channel_label(1, {":CHANnel1:SCALe": "2"}) == "CH1 (V) · 2 V/div"
    assert short_channel_label(1, None) == "CH1" and short_channel_label(1, {}) == "CH1"
    assert short_channel_label(1, FLUKE_SETTINGS) == "A"
    assert channel_label(1, FLUKE_SETTINGS, unit="A") == "A (A) · DC"
    assert channel_label(2, FLUKE_SETTINGS, unit="Ω") == "B (Ω)"
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_info("meter", FLUKE_SETTINGS)
    v.show_capture(_meter_capture())
    assert v.plot.getAxis("left").labelText == "A (A) · DC"
    assert v.plot.getAxis("right").labelText == ""                  # no input B in this capture
    assert v.curves[1].name() == "A"                                # the legend name follows the capture too


def test_plot_envelope_band_and_fit_to_bounds(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(_meter_capture(envelope=5.0))                    # ±5 V band around a 0 V midpoint
    assert 1 in v.bands and 1 in v.curves
    _x, band = v.bands[1].getData()
    assert band.min() == -5.0 and band.max() == 5.0                 # the band is drawn
    _x, line = v.curves[1].getData()
    assert np.all(line == 0.0)                                      # and the line is the midpoint
    v.fit()
    lo, hi = v.plot.getPlotItem().vb.viewRange()[1]
    assert lo <= -5.0 and hi >= 5.0                                 # Fit sees the band, not the midpoint


def test_cursor_values_use_unit(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_info("meter", FLUKE_SETTINGS)
    v.show_capture(_meter_capture())
    v.set_cursors(0.0001, 0.0007)
    text = v.readout_text()
    assert "A (A)" in text                                         # named A, and amperes, not volts
    assert "2.000 A" in text and "0.000 A" in text and "-2.000 A" in text
    assert "(V)" not in text and " V" not in text
    v2 = WaveformView()
    qtbot.addWidget(v2)
    v2.show_capture(make_capture())                                 # a scope capture keeps 'CH1 (V)'
    v2.set_cursors(0.0001, 0.0007)
    assert "CH1 (V)" in v2.readout_text() and "A (A)" not in v2.readout_text()


def test_hantek_text_unchanged(qtbot, tmp_path):
    """A1: a scope capture's plot titles, per-channel CSV file and report text are exactly what they were
    before the unit work. tests/desk/golden_hantek_task5.txt was generated at 8ac9316 by
    tools/hantek_text_golden.py, so this compares against the old output, not against the new code."""
    openpyxl = pytest.importorskip("openpyxl")
    import re
    import zipfile
    from metrideck.records import report
    from metrideck.records.library import Library
    from metrideck.desk.plot import capture_title

    golden = _golden_sections()
    cap = make_capture()
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_info(capture_title("bench", cap), GOLDEN_SETTINGS)
    v.show_capture(cap)
    shown = {"left": v.plot.getAxis("left").labelText, "right": v.plot.getAxis("right").labelText,
             "bottom": v.plot.getAxis("bottom").labelText, "title": v.title(),
             "curves": ", ".join(c.name() for c in v.curves.values())}
    golden_plot = {k: val for k, val in (line.partition("=")[::2] for line in golden["plot"].splitlines())
                   if k != "readout"}
    assert shown == golden_plot
    readout = v.readout_text()
    assert "CH1 (V)" in readout and "CH2 (V)" in readout
    assert "799.8 µs" in readout and "1.250 kHz" in readout and "5.000 V" in readout

    lib = Library(tmp_path / "caps")
    rec = lib.save_capture(cap, name="run", notes="first", settings=GOLDEN_SETTINGS)
    csv = tmp_path / "ch1.csv"
    report.write_trace_csv(csv, rec.load_capture().channel(1))
    raw = csv.read_bytes()
    lines = golden["trace-csv"].splitlines()
    assert raw[:3].hex() == lines[0].partition("=")[2]      # no byte-order mark: plain ASCII as today
    assert len(raw) == int(lines[1].partition("=")[2])      # byte for byte the same file
    assert raw.decode("ascii").splitlines()[:3] == lines[2:]

    folder = report.export_report([rec], name="bench run", sections=report.selection({}),
                                  reports_dir=tmp_path / "rep", now=GOLDEN_NOW)
    xlsx = next(folder.glob("*.xlsx"))
    wb = openpyxl.load_workbook(xlsx)
    cells = "\n".join(str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value is not None)
    assert cells == golden["report-summary"]
    labels = "\n".join(str(c.value) for c in wb["Chart data"][1] if c.value is not None)
    assert labels == golden["chart-data-labels"]
    with zipfile.ZipFile(xlsx) as z:
        charts = [(name, re.findall(r"<a:t>(.*?)</a:t>", z.read(name).decode("utf-8")))
                  for name in sorted(z.namelist()) if name.startswith("xl/charts/chart") and name.endswith(".xml")]
    assert "\n".join("\n".join([n, *t]) for n, t in charts) == golden["chart-axes"]


def test_fluke_scope_view_uses_recorded_scale_centered_on_zero(qtbot):
    t = np.arange(500) / 1e6
    v1 = 0.2 + 0.1 * np.sin(2 * np.pi * 1e3 * t)
    v2 = 0.5 + 0.2 * np.cos(2 * np.pi * 1e3 * t)
    cap = Capture({
        1: Trace(1, v1, 1e6, 0.0, -0.3, sample_resolution=1e-3, unit="V"),
        2: Trace(2, v2, 1e6, 0.0, -0.7, sample_resolution=1e-3, unit="V"),
    }, True, datetime(2026, 12, 1, 19, 39, 20), fresh=None)
    settings = {
        "Instrument": "Fluke 123",
        "Channel 1 label": "A",
        "Channel 2 label": "B",
        ":CHANnel1:SCALe": "0.5",
        ":CHANnel2:SCALe": "2.0",
    }
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_capture_info("Fluke 123 A+B", cap, settings)
    v.show_capture(cap)
    left_lo, left_hi = v.plot.getPlotItem().vb.viewRange()[1]
    right_lo, right_hi = v.vb2.viewRange()[1]
    assert -2.2 <= left_lo <= -1.95 and 1.95 <= left_hi <= 2.2
    assert -8.5 <= right_lo <= -7.9 and 7.9 <= right_hi <= 8.5

    v.fit()
    fit_left_lo, fit_left_hi = v.plot.getPlotItem().vb.viewRange()[1]
    fit_right_lo, fit_right_hi = v.vb2.viewRange()[1]
    assert fit_left_lo > -1.0 and fit_left_hi < 1.0
    assert fit_right_lo > -1.0 and fit_right_hi < 1.0
    assert (fit_left_lo, fit_left_hi) != (left_lo, left_hi)

    v.reset_view()
    assert v.plot.getPlotItem().vb.viewRange()[1] == pytest.approx([left_lo, left_hi])


def test_fluke_title_shows_capture_time_and_keeps_channel_labels_when_fresh_is_none(qtbot):
    from metrideck.desk.plot import capture_title
    from metrideck.quantities import is_fluke_settings

    ts = datetime(2026, 12, 1, 19, 39, 20)
    cap = Capture({
        1: Trace(1, np.array([0.0, 2.0, 0.0, 2.0]), 5_000_000, 0.0, 0.0, sample_resolution=1e-3, unit="V"),
        2: Trace(2, np.array([0.0, 1.0, 0.0, 1.0]), 5_000_000, 0.0, 0.0, sample_resolution=1e-3, unit="V"),
    }, True, ts, fresh=None)
    settings = {"Instrument": "Fluke 123", "Channel 1 label": "A", "Channel 2 label": "B",
                ":CHANnel1:SCALe": "0.5", ":CHANnel1:COUPling": "DC"}
    assert is_fluke_settings(settings) is True
    assert is_fluke_settings({":CHANnel1:SCALe": "2"}) is False
    assert is_fluke_settings(None) is False

    title = capture_title("Fluke 123 A+B", cap, settings)
    assert "2026-12-01 19:39:20" in title
    assert "Freshness unknown" not in title

    v = WaveformView()
    qtbot.addWidget(v)
    v.set_capture_info("Fluke 123 A+B", cap, settings)
    v.show_capture(cap)
    assert "2026-12-01 19:39:20" in v.title()
    assert "Freshness unknown" not in v.title()
    assert "Panel reference" not in v.title()
    tip = v.plot.getPlotItem().titleLabel.toolTip()
    assert "Freshness unknown" not in tip and "no acquisition freshness metadata" not in tip
    assert v.plot.getAxis("left").labelText.startswith("A (V)")
    v.set_cursors(0.0, 2e-7)
    assert "A (V)" in v.readout_text() and "B (V)" in v.readout_text()

    # Legacy Hantek capture with fresh=None keeps "Freshness unknown"
    hantek_legacy = make_capture()
    hantek_legacy.fresh = None
    assert "Freshness unknown" in capture_title("old", hantek_legacy)


# ---- C1: aligned cursor readout grid ------------------------------------------------------------------

def test_cursor_readout_grid_cells_do_not_shift_when_dragging(qtbot):
    from PySide6.QtWidgets import QApplication
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(900, 500)
    v.show()
    # 10 samples at 1 MHz (-5 µs .. 4 µs): 1.000 V at -2 µs, -10.00 V at 1 µs, 4.510 V at 2 µs
    volts = np.array([0.0, 0.0, 0.0, 1.0, 0.0, 0.0, -10.0, 4.51, -0.0125, 0.0])
    cap = Capture({1: Trace(1, volts, 1e6, 2.0, 0.0)}, True)
    v.show_capture(cap)
    v.set_cursors(-2e-6, 2e-6)
    QApplication.processEvents()
    before_geom = [(cell.x(), cell.width()) for cell in v.readout_value_cells()]
    before_h = v.readout.height()
    assert before_geom
    assert "1.000 V" in v.readout_text()
    assert "4.510 V" in v.readout_text()

    # Drag Cursor A to -10.00 V and Cursor B to -12.50 mV
    v.cursors[0].setValue(1e-6)
    v.cursors[1].setValue(3e-6)
    QApplication.processEvents()
    after_geom = [(cell.x(), cell.width()) for cell in v.readout_value_cells()]
    assert after_geom == before_geom
    assert v.readout.height() == before_h
    assert "-10.00 V" in v.readout_text()
    assert "-12.50 mV" in v.readout_text()


def test_cursor_readout_trailing_zeros_single_channel_fluke_headers_and_zero_dt(qtbot):
    from PySide6.QtWidgets import QApplication
    # Scope single-channel capture: one channel column CH1 (V), trailing zeros, Δt = 0 -> '–'
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(900, 500)
    v.show()
    volts = np.array([0.0, 4.51, -0.0125, 1.0])
    cap = Capture({1: Trace(1, volts, 1e6, 1.0, 0.0)}, True)
    v.show_capture(cap)
    v.set_cursors(-2e-6, -1e-6)
    QApplication.processEvents()
    lines = v.readout_text().splitlines()
    assert lines[0].split("\t") == ["", "Time", "CH1 (V)"]
    assert "0.000 V" in lines[1]
    assert "4.510 V" in lines[2]
    assert "CH2" not in v.readout_text()
    geom_nonzero = [(c.x(), c.width()) for c in v.readout_value_cells()]

    # Δt = 0 shows '–' for 1/Δt and keeps identical cell geometry
    v.set_cursors(0.0, 0.0)
    QApplication.processEvents()
    lines_zero = v.readout_text().splitlines()
    assert lines_zero[4].split("\t") == ["1/Δt", "–"]
    assert "-12.50 mV" in lines_zero[1]
    assert [(c.x(), c.width()) for c in v.readout_value_cells()] == geom_nonzero

    # Fluke 2-channel capture with V and A units shows 'A (V)' and 'B (A)'
    cap_fluke = Capture({
        1: Trace(1, np.array([0.0, 4.51, 1.0, 0.0]), 1e6, 0.0, 0.0, unit="V"),
        2: Trace(2, np.array([0.0, 0.5, -0.0125, 0.0]), 1e6, 0.0, 0.0, unit="A"),
    }, True)
    v.set_info("meter", FLUKE_SETTINGS)
    v.show_capture(cap_fluke)
    v.set_cursors(-1e-6, 0.0)
    headers = v.readout_text().splitlines()[0].split("\t")
    assert headers == ["", "Time", "A (V)", "B (A)"]
    assert v.colours[1] in v._readout_headers[1].styleSheet()
    assert v.colours[2] in v._readout_headers[2].styleSheet()
    v.apply_theme(False)
    assert v.colours[1] in v._readout_headers[1].styleSheet()

    # Dropping back to 1 channel removes the B column
    v.show_capture(cap)
    assert v.readout_text().splitlines()[0].split("\t") == ["", "Time", "A (V)"]


def test_cursor_readout_missing_out_of_span_nan_empty_and_single_ch2(qtbot):
    from PySide6.QtWidgets import QApplication
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(900, 500)
    v.show()

    # Two channels with different spans: CH1 [-5 µs, +4 µs], CH2 [-1 µs, +1 µs]
    tr1 = Trace(1, np.arange(10, dtype=float), 1e6, 2.0, 0.0, trigger_offset=5)
    tr2 = Trace(2, np.array([1.0, 2.0, 3.0]), 1e6, 2.0, 0.0, trigger_offset=1)
    cap = Capture({1: tr1, 2: tr2}, True)
    v.show_capture(cap)

    # In span for both: [-1 µs, +1 µs]
    v.set_cursors(-1e-6, 1e-6)
    QApplication.processEvents()
    geom_in = [(c.x(), c.width()) for c in v.readout_value_cells()]
    assert v._value_at(tr2, -1e-6) == pytest.approx(1.0)
    assert v._value_at(tr2, 1e-6) == pytest.approx(3.0)

    # Cursor A outside CH2 on the left (-4 µs): CH2 A is '–' and CH2 Δ is '–'
    assert v._value_at(tr2, -4e-6) is None
    v.set_cursors(-4e-6, 0.0)
    QApplication.processEvents()
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[2:] == ["1.000 V", "–"]
    assert lines[2].split("\t")[2:] == ["5.000 V", "2.000 V"]
    assert lines[3].split("\t")[2:] == ["4.000 V", "–"]
    assert [(c.x(), c.width()) for c in v.readout_value_cells()] == geom_in

    # Cursor B outside CH2 on the right (+4 µs): CH2 B is '–' and CH2 Δ is '–'
    assert v._value_at(tr2, 4e-6) is None
    v.set_cursors(0.0, 4e-6)
    QApplication.processEvents()
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[2:] == ["5.000 V", "2.000 V"]
    assert lines[2].split("\t")[2:] == ["9.000 V", "–"]
    assert lines[3].split("\t")[2:] == ["4.000 V", "–"]
    assert [(c.x(), c.width()) for c in v.readout_value_cells()] == geom_in

    # NaN and inf samples (e.g. Fluke TrendPlot gaps / envelopes): shown as '–' and delta is '–'
    tr_gap = Trace(1, np.array([1.0, np.nan, 3.0, np.inf]), 1e6, 2.0, 0.0, trigger_offset=0,
                   envelope=(np.array([0.5, np.nan, 2.5, np.inf]), np.array([1.5, np.nan, 3.5, np.inf])))
    v.show_capture(Capture({1: tr_gap}, True))
    assert v._value_at(tr_gap, 1e-6) is None
    assert v._value_at(tr_gap, 3e-6) is None
    v.set_cursors(1e-6, 2e-6)
    QApplication.processEvents()
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[2] == "–"
    assert lines[2].split("\t")[2] == "3.000 V"
    assert lines[3].split("\t")[2] == "–"

    v.set_cursors(0.0, 3e-6)
    QApplication.processEvents()
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[2] == "1.000 V"
    assert lines[2].split("\t")[2] == "–"
    assert lines[3].split("\t")[2] == "–"

    # Empty trace: _value_at returns None, show_capture raises no exception
    empty_tr = Trace(1, np.array([], dtype=float), 1e6, 2.0, 0.0, trigger_offset=0)
    assert v._value_at(empty_tr, 0.0) is None
    v.show_capture(Capture({1: empty_tr}, True))
    QApplication.processEvents()
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[2] == "–"
    assert lines[2].split("\t")[2] == "–"
    assert lines[3].split("\t")[2] == "–"

    # Single-channel CH2-only capture: only CH2 column is present
    ch2_only = Capture({2: Trace(2, np.array([0.0, 2.5, 5.0]), 1e6, 2.0, 0.0, trigger_offset=1)}, True)
    v.set_info("scope", {})
    v.show_capture(ch2_only)
    v.set_cursors(-1e-6, 1e-6)
    QApplication.processEvents()
    lines = v.readout_text().splitlines()
    assert lines[0].split("\t") == ["", "Time", "CH2 (V)"]
    assert "CH1" not in v.readout_text()


def test_cursor_off_the_record_shows_dash(qtbot):
    """CH2's record ends at +1 µs while the capture runs to +4 µs: a cursor past CH2's last
    sample shows '–' for CH2 and for the delta."""
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({
        1: Trace(1, np.arange(1.0, 11.0), 1e6, 2.0, 0.0, trigger_offset=5),        # -5 .. +4 µs
        2: Trace(2, np.array([1.0, 2.0, 3.0, 4.0]), 1e6, 2.0, 0.0, trigger_offset=2),  # -2 .. +1 µs
    }, True))
    v.set_cursors(0.0, 2e-6)
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[-1] == "3.000 V"      # CH2 at 0 µs: its third sample
    assert lines[2].split("\t")[-1] == "–"            # +2 µs is past CH2's last sample (+1 µs)
    assert lines[3].split("\t")[-1] == "–"            # the delta needs both cursors on the record

    # Within one sample of an endpoint but off the record: still '–', not the endpoint's value
    v.set_cursors(0.0, 1.25e-6)                       # +1.25 µs rounds onto CH2's last sample (+1 µs)
    lines = v.readout_text().splitlines()
    assert lines[2].split("\t")[-1] == "–"
    assert lines[3].split("\t")[-1] == "–"
    v.set_cursors(-2.25e-6, 0.0)                      # -2.25 µs rounds onto CH2's first sample (-2 µs)
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[-1] == "–"
    assert lines[3].split("\t")[-1] == "–"

    # Exactly on an endpoint is a valid reading
    v.set_cursors(-2e-6, 1e-6)
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[-1] == "1.000 V"      # CH2's first sample
    assert lines[2].split("\t")[-1] == "4.000 V"      # CH2's last sample
    assert lines[3].split("\t")[-1] == "3.000 V"      # the delta of the two endpoints


def test_cursor_on_nan_sample_shows_dash(qtbot):
    """A cursor on a NaN sample of a math trace shows '–' for the trace and for the delta."""
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({
        1: Trace(1, np.array([1.0, 2.0, 3.0, 4.0]), 1e6, 2.0, 0.0, trigger_offset=2),
        2: Trace(2, np.array([1.0, 2.0, np.nan, 4.0]), 1e6, 2.0, 0.0, trigger_offset=2),
    }, True))
    _diff(v)                                          # M1 = CH1 - CH2: NaN at the trigger sample
    v.set_cursors(0.0, 1e-6)
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[-1] == "–"            # M1 at 0 µs: NaN sample
    assert lines[2].split("\t")[-1] == "0.000 V"      # M1 at +1 µs: 4.0 - 4.0
    assert lines[3].split("\t")[-1] == "–"


@pytest.mark.parametrize("value,unit,expected", [
    (9.9994e-13, "s", "9.999e-13 s"),
    (9.9996e-13, "s", "1.000 ps"),
    (-1.234e-13, "s", "-1.234e-13 s"),
    (1e-15, "s", "1.000e-15 s"),
    (1e15, "Hz", "1.000e+15 Hz"),
    (-1e15, "Hz", "-1.000e+15 Hz"),
    (9.9996e11, "Hz", "1.000e+12 Hz"),
    (9.9994e11, "Hz", "999.9 GHz"),
    (1e-6, "°C", "1.000e-06 °C"),
    (-1e-6, "°C", "-1.000e-06 °C"),
    (0.0001234, "%", "1.234e-04 %"),
    (-0.0001234, "%", "-1.234e-04 %"),
    (1e-15, "°C", "1.000e-15 °C"),
    (12345.0, "°C", "1.234e+04 °C"),
    (0.001, "°C", "0.001000 °C"),
    (-0.001, "°C", "-0.001000 °C"),
    (-100.0, "dBV", "-100.0 dBV"),
    (0.0, "V", "0.000 V"),
    (0.0, "°C", "0.000 °C"),
    (-12.5e-3, "V", "-12.50 mV"),
    (4.51, "V", "4.510 V"),
    (1e-120, "s", "1.000e-120 s"),
    (-0.03101, "", "-0.03101"),          # F7: dimensionless, never an SI prefix
])
def test_fmt_cursor_fits_column_width_and_keeps_trailing_zeros(qtbot, value, unit, expected):
    from PySide6.QtGui import QFontMetrics
    from PySide6.QtWidgets import QWidget
    from metrideck.desk.plot import _column_width, _fmt_cursor, _tabular_font

    host = QWidget()
    qtbot.addWidget(host)
    hdr_font = host.font()
    val_font = _tabular_font(hdr_font)
    fm_val = QFontMetrics(val_font)

    text = _fmt_cursor(value, unit)
    assert text == expected
    col_w = _column_width((unit,), f"CH1 ({unit})" if unit else "CH1", val_font, hdr_font)
    assert fm_val.horizontalAdvance(text) <= col_w
    assert fm_val.horizontalAdvance("–") <= col_w


def test_readout_grid_stable_for_extreme_scientific_values(qtbot):
    from PySide6.QtWidgets import QApplication
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(900, 500)
    v.show()
    tr = Trace(1, np.array([25.0, 25.0 + 1e-15, 25.001]), 1e6, 1.0, 0.0, trigger_offset=0, unit="°C")
    v.show_capture(Capture({1: tr}, True))
    v.set_cursors(0.0, 2e-6)
    QApplication.processEvents()
    geom_before = [(c.x(), c.width()) for c in v.readout_value_cells()]
    h_before = v.readout.height()

    # Very small dt -> 1/dt = 1e15 Hz, and b - a ~ 1e-15 °C (scientific notation)
    v.set_cursors(0.0, 1e-15)
    QApplication.processEvents()
    assert "1.000e+15 Hz" in v.readout_text()
    assert [(c.x(), c.width()) for c in v.readout_value_cells()] == geom_before
    assert v.readout.height() == h_before


def test_cursor_readout_empty_unit_omits_empty_parens(qtbot):
    from metrideck.desk.plot import channel_label
    assert channel_label(1, None, unit="") == "CH1"
    v = WaveformView()
    qtbot.addWidget(v)
    cap = Capture({1: Trace(1, np.array([1.0, 2.0, 3.0]), 1e6, 1.0, 0.0, unit="")}, True)
    v.show_capture(cap)
    v.set_cursors(-1e-6, 0.0)
    assert v.readout_text().splitlines()[0].split("\t") == ["", "Time", "CH1"]
    assert "CH1 ()" not in v.readout_text()
    assert v.plot.getAxis("left").labelText == "CH1"


# ---- D1: channel show/hide ----------------------------------------------------------------------------

def test_channel_show_hide_preserves_ranges_and_restores(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    cap = _meter_capture(unit="V", envelope=5.0, channels=(1, 2), points=2000)
    settings = {":CHANnel1:SCALe": "2", ":CHANnel2:SCALe": "1",
                ":TRIGger:EDGe:SOURce": "CHANnel2", ":TRIGger:EDGe:LEVel": "1.0"}
    v.set_info("scope", settings)
    v.show_capture(cap)
    v.zoom_to(-0.0005, 0.0005)
    v.set_cursors(-0.0002, 0.0002)

    assert set(v.channel_buttons) == {1, 2}
    assert v.channel_buttons[1].isCheckable() and v.channel_buttons[1].isChecked()
    assert v.channel_buttons[2].isCheckable() and v.channel_buttons[2].isChecked()
    assert v.channel_buttons[1].text() == "CH1"
    assert v.channel_buttons[2].text() == "CH2"
    assert v.channel_buttons[2].toolTip() == "Show or hide CH2"
    assert v.channel_visible(1) and v.channel_visible(2)
    assert v.level_marker.isVisible() and v.level_marker.value() == pytest.approx(1.0)

    x_before = v.plot.getPlotItem().vb.viewRange()[0]
    y1_before = v.plot.getPlotItem().vb.viewRange()[1]
    c_before = [c.value() for c in v.cursors]

    # Hide CH2 via button click
    v.channel_buttons[2].click()
    assert not v.channel_visible(2)
    assert not v.channel_buttons[2].isChecked()
    assert not v.curves[2].isVisible()
    assert not v.bands[2].isVisible()
    assert not v.level_marker.isVisible()
    assert v.curves[1].isVisible() and v.bands[1].isVisible()
    assert "CH2 (V)" not in v.readout_text()
    assert "CH1 (V)" in v.readout_text()
    assert v.plot.getAxis("right").labelText == ""
    assert v.plot.getAxis("right").style["showValues"] is False
    assert v.plot.getPlotItem().vb.viewRange()[0] == pytest.approx(x_before)
    assert v.plot.getPlotItem().vb.viewRange()[1] == pytest.approx(y1_before)
    assert [c.value() for c in v.cursors] == pytest.approx(c_before)

    # Show CH2 again via public API
    v.set_channel_visible(2, True)
    assert v.channel_visible(2)
    assert v.channel_buttons[2].isChecked()
    assert v.curves[2].isVisible() and v.bands[2].isVisible()
    assert v.level_marker.isVisible()
    assert "CH2 (V)" in v.readout_text()
    assert "CH2 (V)" in v.plot.getAxis("right").labelText
    assert v.plot.getAxis("right").style["showValues"] is True
    assert not v.fitted
    assert v.plot.getPlotItem().vb.viewRange()[0] == pytest.approx(x_before)


def test_channel_visibility_survives_new_capture_and_absent_channels(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    v.set_channel_visible(2, False)
    assert not v.channel_visible(2)

    # New capture with same channels: CH2 remains hidden
    v.show_capture(make_capture(points=1000))
    assert set(v.channel_buttons) == {1, 2}
    assert not v.channel_visible(2)
    assert not v.channel_buttons[2].isChecked()
    assert not v.curves[2].isVisible()
    assert "CH2 (V)" not in v.readout_text()

    # One-channel capture: only CH1 has a button
    v.show_capture(Capture({1: Trace(1, np.zeros(100), 1e6, 1.0, 0.0)}, True))
    assert list(v.channel_buttons) == [1]

    # Two-channel capture returns: CH2 remembers it was hidden
    v.show_capture(make_capture())
    assert set(v.channel_buttons) == {1, 2}
    assert not v.channel_visible(2)
    assert not v.channel_buttons[2].isChecked()
    assert not v.curves[2].isVisible()


def test_fluke_channel_buttons_hide_all_emphasis_and_theme(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    cap = _meter_capture(unit="V", channels=(1, 2))
    v.set_info("meter", FLUKE_SETTINGS)
    v.show_capture(cap)
    assert v.channel_buttons[1].text() == "A"
    assert v.channel_buttons[2].text() == "B"
    assert v.channel_buttons[1].toolTip() == "Show or hide A"
    assert v.channel_buttons[2].toolTip() == "Show or hide B"
    assert v.colours[1] in v.channel_buttons[1].styleSheet()

    # Theme switch updates button colour
    v.apply_theme(False)
    assert v.colours[1] in v.channel_buttons[1].styleSheet()

    # Hide all channels: only Time column remains, empty_label stays hidden, set_emphasis doesn't unhide
    v.set_channel_visible(1, False)
    v.set_channel_visible(2, False)
    assert not v.empty_label.isVisible()
    headers = v.readout_text().splitlines()[0].split("\t")
    assert headers == ["", "Time"]
    v.set_emphasis(1)
    assert not v.curves[1].isVisible()
    assert not v.curves[2].isVisible()


def test_grid_stays_on_the_left_axis_when_only_c_and_d_are_on_it(qtbot):
    """A hidden and B, C and D shown: C and D share the left axis, so the one horizontal grid is there too."""
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture(channels=(1, 2, 3, 4)))
    v.set_channel_visible(1, False)
    assert v.plot.getAxis("left").grid and not v.plot.getAxis("right").grid
    assert v.plot.getAxis("left").labelText.startswith("C")


# ---- math channels: M1 = CH1 - CH2 (what the A - B toggle used to be) ----------------------------------

def test_math_sub_values_and_fluke_labels(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    t1 = Trace(1, np.array([1.0, 3.0, 5.0, 2.0]), 1e6, 2.0, 0.0, trigger_offset=1)
    t2 = Trace(2, np.array([0.5, 1.0, 2.0, 4.0]), 1e6, 2.0, 0.0, trigger_offset=1)
    v.show_capture(Capture({1: t1, 2: t2}, True))
    assert "M1" not in v.readout_text()
    assert v.math() == [] and v.math_status() == {}

    _diff(v)
    assert v._math_curves["M1"].isVisible()
    v.set_cursors(0.0, 1e-6)  # sample 1: 3.0 - 1.0 = 2.0; sample 2: 5.0 - 2.0 = 3.0; delta = 1.0
    lines = v.readout_text().splitlines()
    assert lines[0].split("\t") == ["", "Time", "CH1 (V)", "CH2 (V)", "M1 CH1 − CH2 (V)"]
    assert lines[1].split("\t")[-1] == "2.000 V"
    assert lines[2].split("\t")[-1] == "3.000 V"
    assert lines[3].split("\t")[-1] == "1.000 V"

    _diff(v, 2, 1)                                   # the other order is its own definition now
    lines = v.readout_text().splitlines()
    assert lines[0].split("\t")[-1] == "M1 CH2 − CH1 (V)"
    assert lines[1].split("\t")[-1] == "-2.000 V"
    assert lines[2].split("\t")[-1] == "-3.000 V"
    assert lines[3].split("\t")[-1] == "-1.000 V"

    _diff(v)                                         # Fluke A/B labels
    v.set_info("meter", FLUKE_SETTINGS)
    assert v.readout_text().splitlines()[0].split("\t")[-1] == "M1 A − B (V)"


def test_math_colour_curve_dashed_and_follows_theme(qtbot):
    from PySide6.QtCore import Qt
    from metrideck.colours import math_colour

    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    _diff(v)
    pen = v._math_curves["M1"].opts["pen"]
    assert pen.color().name() == math_colour("M1", True) == "#e070d8"
    assert pen.style() == Qt.DashLine
    assert math_colour("M1", True) in v._readout_headers["M1"].styleSheet()
    v.apply_theme(False)
    assert v._math_curves["M1"].opts["pen"].color().name() == math_colour("M1", False) == "#8a2585"
    assert math_colour("M1", False) in v._readout_headers["M1"].styleSheet()


def test_math_unavailable_for_mismatched_units_or_single_channel(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    _diff(v)                                         # defined before any capture

    cap_mismatch = Capture({
        1: Trace(1, np.array([1.0, 2.0]), 1e6, 1.0, 0.0, unit="V"),
        2: Trace(2, np.array([0.5, 1.0]), 1e6, 1.0, 0.0, unit="A"),
    }, True)
    v.show_capture(cap_mismatch)
    assert v.math_status()["M1"] == "CH1 and CH2 are in different units"
    assert v.math_traces() == {}
    assert "M1" not in v._math_curves or not v._math_curves["M1"].isVisible()
    assert "−" not in v.readout_text().splitlines()[0]

    v.show_capture(Capture({1: Trace(1, np.array([1.0, 2.0]), 1e6, 1.0, 0.0, unit="V")}, True))
    assert v.math_status()["M1"] == "needs CH2"
    assert "M1" not in v._math_curves or not v._math_curves["M1"].isVisible()


def test_math_different_srate_interpolation_and_nan(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    # CH1 at 2 MSa/s: [-1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0] us
    # CH2 at 1 MSa/s: [0.0, 1.0] us with values [1.0, 3.0] -> at 0.5 us interp is 2.0
    tr1 = Trace(1, np.array([0.0, 1.0, 5.0, 6.0, 7.0, 8.0, 9.0]), 2e6, 2.0, 0.0, trigger_offset=2)
    tr2 = Trace(2, np.array([1.0, 3.0]), 1e6, 2.0, 0.0, trigger_offset=0)
    v.show_capture(Capture({1: tr1, 2: tr2}, True))
    _diff(v)
    v.set_cursors(0.5e-6, 1.5e-6)  # 0.5 us is in common span (6.0 - 2.0 = 4.0 V); 1.5 us is outside tr2 -> '–'
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[-1] == "4.000 V"
    assert lines[2].split("\t")[-1] == "–"
    assert lines[3].split("\t")[-1] == "–"

    # NaN in either input gives NaN -> '–', and min/max envelopes use midpoints with no math band
    lo1, hi1 = np.array([1.0, 2.0, 3.0]), np.array([3.0, 4.0, 5.0])
    lo2, hi2 = np.array([0.0, np.nan, 1.0]), np.array([2.0, np.nan, 3.0])
    env_cap = Capture({
        1: Trace(1, (lo1 + hi1) / 2, 1e6, 2.0, 0.0, trigger_offset=0, envelope=(lo1, hi1)),
        2: Trace(2, (lo2 + hi2) / 2, 1e6, 2.0, 0.0, trigger_offset=0, envelope=(lo2, hi2)),
    }, True)
    v.show_capture(env_cap)
    assert set(v.bands) == {1, 2}
    v.set_cursors(0.0, 1e-6)
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[-1] == "1.000 V"  # (1+3)/2 - (0+2)/2 = 2.0 - 1.0
    assert lines[2].split("\t")[-1] == "–"        # NaN in CH2 -> '–'
    assert lines[3].split("\t")[-1] == "–"


def test_math_persists_across_captures_and_when_channels_hidden(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    cap1 = Capture({
        1: Trace(1, np.array([2.0, 4.0, 2.0]), 1e6, 1.0, 0.0, trigger_offset=1),
        2: Trace(2, np.array([1.0, 1.0, 1.0]), 1e6, 1.0, 0.0, trigger_offset=1),
    }, True)
    v.show_capture(cap1)
    _diff(v, 2, 1)

    # Survives a new capture (even after an intermediate 1-ch capture)
    v.show_capture(Capture({1: Trace(1, np.array([1.0, 2.0]), 1e6, 1.0, 0.0)}, True))
    assert v.math_status()["M1"] == "needs CH2"
    cap2 = Capture({
        1: Trace(1, np.array([0.0, 5.0, 0.0]), 1e6, 2.0, 0.0, trigger_offset=1),
        2: Trace(2, np.array([0.0, 1.0, 0.0]), 1e6, 2.0, 0.0, trigger_offset=1),
    }, True)
    v.show_capture(cap2)
    assert v.math_status()["M1"] is None
    assert v._math_curves["M1"].isVisible()
    v.set_cursors(0.0, 1e-6)
    assert v.readout_text().splitlines()[1].split("\t")[-1] == "-4.000 V"

    # Hiding CH1 and CH2 keeps math visible and in readout; Scope view keeps CH1's divisions, Fit fits to it
    v.set_channel_visible(1, False)
    v.set_channel_visible(2, False)
    assert v._math_curves["M1"].isVisible()
    assert v.readout_text().splitlines()[0].split("\t") == ["", "Time", "M1 CH2 − CH1 (V)"]
    y_scope = v.plot.getPlotItem().vb.viewRange()[1]
    assert y_scope[0] <= -8.0 and y_scope[1] >= 8.0  # CH1's 8 divisions (2 V/div -> -8..8 V)
    v.fit()
    y_fit = v.plot.getPlotItem().vb.viewRange()[1]
    assert y_fit[0] < -4.0 and y_fit[1] > 0.0 and y_fit[1] < 2.0


def test_math_bottom_bar_order_and_math_group_is_only_its_label(qtbot):
    from PySide6.QtWidgets import QApplication, QLabel

    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(900, 500)
    v.show()
    v.show_capture(make_capture())
    QApplication.processEvents()
    math_labels = [lbl for lbl in v.findChildren(QLabel) if lbl.text() == "Math:"]
    assert len(math_labels) == 1
    math_label = math_labels[0]
    assert math_label.isVisible()
    assert math_label.styleSheet() == v._show_label.styleSheet()
    assert v.channel_buttons[1].x() < v.channel_buttons[2].x() < math_label.x() < v.reset_button.x() < v.fit_button.x()
    assert not hasattr(v, "diff_button") and not hasattr(v, "flip_button")


def test_math_fit_covers_ch1_and_math(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    # CH1 in [0, 2] V, CH2 = 10 V -> M1 = [-10, -8] V; Fit must cover [-10, 2] V
    tr1 = Trace(1, np.array([0.0, 2.0, 0.0]), 1e6, 2.0, 0.0, trigger_offset=1)
    tr2 = Trace(2, np.array([10.0, 10.0, 10.0]), 1e6, 5.0, 0.0, trigger_offset=1)
    v.show_capture(Capture({1: tr1, 2: tr2}, True))
    _diff(v)
    v.fit()
    y0, y1 = v.plot.getPlotItem().vb.viewRange()[1]
    assert y0 <= -10.0 and y1 >= 2.0


# ---- Z3 & R2/R3: Fluke zero-marker positions and review fixes -----------------------------------------

def test_fluke_scope_view_follows_zero_markers_and_math_uses_ch1_divisions(qtbot):
    from metrideck.desk.plot import division_range

    tr1 = Trace(1, np.array([0.1, 0.6, 1.1, 0.6]), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V")
    tr2 = Trace(2, np.array([-2.0, 0.0, 2.0, 0.0]), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V")
    cap = Capture({1: tr1, 2: tr2}, True)

    # Without position: centred on 0 V
    s_no_pos = {"Instrument": "Fluke 123", "Channel 1 label": "A", "Channel 2 label": "B",
                ":CHANnel1:SCALe": "0.2", ":CHANnel2:SCALe": "2.0"}
    assert division_range(tr1, s_no_pos) == pytest.approx((-0.8, 0.8))

    # A at -3 div (200 mV/div) -> (-0.2, 1.4); B at +1 div (2 V/div) -> (-10, 6)
    s_pos = {**s_no_pos, ":CHANnel1:POSition": "-3", ":CHANnel2:POSition": "1"}
    assert division_range(tr1, s_pos) == pytest.approx((-0.2, 1.4))
    assert division_range(tr2, s_pos) == pytest.approx((-10.0, 6.0))

    # Hantek branch (tr.vdiv > 0) ignores :POSition
    hantek_tr = Trace(1, np.array([0.0, 1.0]), 1e6, 0.5, -0.25)
    assert division_range(hantek_tr, {":CHANnel1:POSition": "-3"}) == pytest.approx((-1.75, 2.25))

    v = WaveformView()
    qtbot.addWidget(v)
    v.set_capture_info("Fluke 123 A+B", cap, s_pos)
    v.show_capture(cap)
    left_lo, left_hi = v.plot.getPlotItem().vb.viewRange()[1]
    right_lo, right_hi = v.vb2.viewRange()[1]
    assert -0.25 <= left_lo <= -0.19 and 1.39 <= left_hi <= 1.45
    assert -10.4 <= right_lo <= -9.9 and 5.9 <= right_hi <= 6.4

    # A math trace in Scope view uses CH1's shifted divisions (even with A hidden)
    _diff(v)
    v.set_channel_visible(1, False)
    diff_lo, diff_hi = v.plot.getPlotItem().vb.viewRange()[1]
    assert diff_lo == pytest.approx(left_lo) and diff_hi == pytest.approx(left_hi)

    # Fit signals is unaffected by zero-marker positions
    v.set_channel_visible(1, True)
    v.set_math([])
    v.fit()
    fit_lo, fit_hi = v.plot.getPlotItem().vb.viewRange()[1]
    assert fit_lo > 0.0 and fit_hi < 1.3


def test_unknown_channel_visibility_and_math_curve_name_after_set_info(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())

    # R2: unknown channel numbers are skipped without KeyError
    v.set_channel_visible(3, False)
    v.set_channel_visible(3, True)

    # R3: the math curve's name updates when set_info() changes channel labels
    _diff(v)
    assert v._math_curves["M1"].opts["name"] == "M1 CH1 − CH2"
    v.set_info("meter", FLUKE_SETTINGS)
    assert v._math_curves["M1"].opts["name"] == "M1 A − B"
    _diff(v, 2, 1)
    assert v._math_curves["M1"].opts["name"] == "M1 B − A"


# ---- Fix 5 (S1–S4 & checked toggle width) -------------------------------------------------------------

def test_readout_grid_stays_compact_on_left_at_wide_width(qtbot):
    from PySide6.QtWidgets import QApplication

    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(1300, 700)
    v.show()
    v.show_capture(make_capture())
    v.set_cursors(-1e-6, 1e-6)
    QApplication.processEvents()

    min_w_two_ch = v.minimumSizeHint().width()
    spacing = v._readout_grid.horizontalSpacing()
    cells = [w for w in v._readout_rows[1][1:] if w is not None]
    assert len(cells) == 3  # Time, CH1, CH2
    for prev, curr in zip(cells, cells[1:]):
        gap = (curr.x() + curr.width()) - (prev.x() + prev.width())
        assert abs(gap - (curr.minimumWidth() + spacing)) <= 1
    assert cells[-1].x() + cells[-1].width() < 0.6 * v.width()
    three_col_right = cells[-1].x() + cells[-1].width()

    # Adding and removing math keeps the compact left-aligned grid and does not inflate minimum width
    _diff(v)
    QApplication.processEvents()
    assert v.minimumSizeHint().width() <= min_w_two_ch + 20
    diff_cells = [w for w in v._readout_rows[1][1:] if w is not None]
    assert len(diff_cells) == 4
    for prev, curr in zip(diff_cells, diff_cells[1:]):
        gap = (curr.x() + curr.width()) - (prev.x() + prev.width())
        assert abs(gap - (curr.minimumWidth() + spacing)) <= 1
    assert abs((diff_cells[-1].x() + diff_cells[-1].width()) - (three_col_right + diff_cells[-1].minimumWidth() + spacing)) <= 1
    assert v._readout_scroll.horizontalScrollBar().maximum() == 0

    # At minimum width with a wider readout (math on), horizontal scrollbar appears without squeezing columns
    v.resize(v.minimumSizeHint().width(), 500)
    QApplication.processEvents()
    assert v._readout_scroll.horizontalScrollBar().maximum() > 0
    for c in diff_cells:
        assert c.width() >= c.minimumWidth()

    v.resize(1300, 700)
    v.set_math([])
    QApplication.processEvents()
    cells_after = [w for w in v._readout_rows[1][1:] if w is not None]
    assert len(cells_after) == 3
    assert cells_after[-1].x() + cells_after[-1].width() < 0.6 * v.width()


def test_fluke_division_range_snaps_to_screen_pixel_and_clean_ticks(qtbot):
    from metrideck.desk.plot import division_range
    from metrideck.quantities import readable_fluke_settings

    tr_a = Trace(1, np.array([0.0, 1.0]), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V")
    tr_b = Trace(2, np.array([-2.0, 2.0]), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V")
    cap = Capture({2: tr_b}, True)

    # B at -250 counts (-250/252 = -0.99206... div) at 2 V/div snaps to -1.0 div -> (-6, 10)
    b_pos = -250 / 252
    s_b = {
        "Instrument": "Fluke 123",
        "Channel 2 label": "B",
        ":CHANnel2:SCALe": "2.0",
        ":CHANnel2:POSition": repr(b_pos),
    }
    assert division_range(tr_b, s_b) == pytest.approx((-6.0, 10.0))

    # Stored :POSition and readable "B position" remain unsnapped
    assert dict(readable_fluke_settings(s_b))["B position"] == "-0.99 div"

    v = WaveformView()
    qtbot.addWidget(v)
    v.set_capture_info("Fluke 123 B", cap, s_b)
    v.show_capture(cap)
    right_ticks = v.plot.getAxis("right")._tickLevels[0]
    assert [lbl for _val, lbl in right_ticks] == ["-6", "-4", "-2", "0", "2", "4", "6", "8", "10"]

    # A at +0.35 div at 1 V/div -> (-4.35, 3.65)
    s_a = {"Instrument": "Fluke 123", "Channel 1 label": "A", ":CHANnel1:SCALe": "1.0", ":CHANnel1:POSition": "0.35"}
    assert division_range(tr_a, s_a) == pytest.approx((-4.35, 3.65))


def test_b_only_fluke_record_names_the_missing_input(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    cap_b = _meter_capture(unit="V", channels=(2,))
    s_b_only = {"Instrument": "Fluke 123", "Channel 2 label": "B", ":CHANnel2:SCALe": "2.0"}
    v.set_math([_math("sub", 1, 2)])
    v.set_capture_info("Fluke 123 B", cap_b, s_b_only)
    v.show_capture(cap_b)
    assert v.math_status()["M1"] == "needs A"

    # Even without "Instrument", a single Fluke channel label identifies Fluke settings
    v.set_info("meter", {"Channel 2 label": "B"})
    assert v.math_status()["M1"] == "needs A"


def test_bottom_bar_glyphs_and_checked_button_widths(qtbot):
    import os
    from pathlib import Path
    from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics
    from PySide6.QtWidgets import QApplication

    added_ids: list[int] = []
    fonts_dir = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "Fonts"
    for face in ("segoeui.ttf", "segoeuib.ttf"):
        p = fonts_dir / face
        if p.is_file():
            fid = QFontDatabase.addApplicationFont(str(p))
            if fid >= 0:
                added_ids.append(fid)
    try:
        v = WaveformView()
        qtbot.addWidget(v)
        if added_ids:
            v.setFont(QFont("Segoe UI", 9))
        v.resize(1300, 700)
        v.show_capture(make_capture())
        v.show()
        QApplication.processEvents()

        # checked buttons with font-weight: 600 must fit their bold text inside padding + border
        def assert_bold_fits(btn, chrome: int) -> None:
            for weight in (QFont.Weight.DemiBold, QFont.Weight.Bold):
                bf = QFont(btn.font())
                bf.setWeight(weight)
                w = QFontMetrics(bf).horizontalAdvance(btn.text())
                assert btn.width() - chrome >= w, (
                    f"{btn.text()!r}: width {btn.width()} - chrome {chrome} < bold width {w}"
                )

        assert_bold_fits(v.reset_button, 25)
        v.fit()
        QApplication.processEvents()
        assert_bold_fits(v.fit_button, 26)
        assert_bold_fits(v.channel_buttons[1], 14)
        assert_bold_fits(v.channel_buttons[2], 14)
    finally:
        for fid in added_ids:
            QFontDatabase.removeApplicationFont(fid)


# ---- F8: decimation keeps final partial block and NaN-aware extrema -------------------------------

def test_band_decimation_includes_final_partial_block_and_nan_blocks(qtbot):
    from metrideck.desk.plot import MAX_PAIRS

    n = MAX_PAIRS + 1                               # 20,001: final sample sits in a 1-sample partial block
    lo = np.zeros(n)
    hi = np.zeros(n)
    mid = np.zeros(n)
    lo[0], hi[0] = np.nan, np.nan                   # block 0 has a NaN and finite extrema
    lo[1], hi[1] = -12.0, 35.0
    lo[2:4], hi[2:4] = np.nan, np.nan               # block 1 is all-NaN: must remain a gap
    lo[-1], hi[-1] = 42.0, 42.0                     # only 42 V peak is the final sample

    cap = Capture({1: Trace(1, mid, 1e6, 0.0, 0.0, unit="V", envelope=(lo, hi))}, True)
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(cap)

    _bx, by = v.bands[1].getData()
    assert np.isnan(by).any()
    finite_by = by[np.isfinite(by)]
    assert finite_by.max() == 42.0
    assert finite_by.min() == -12.0
    assert 35.0 in finite_by

    v.fit()
    y0, y1 = v.plot.getPlotItem().vb.viewRange()[1]
    assert y0 <= -12.0 and y1 >= 42.0


def test_math_decimation_includes_final_partial_block_and_nan_extrema(qtbot):
    from metrideck.desk.plot import MAX_PAIRS

    n = 2 * MAX_PAIRS + 1                           # 40,001: k=3, m=13,333, rem=2
    v1 = np.zeros(n)
    v2 = np.zeros(n)
    v2[0] = np.nan                                  # block 0: NaN at 0, +77 V at 1
    v1[1] = 77.0
    v1[30:80] = np.nan                              # multi-block all-NaN gap: stays NaN in rendered curve
    v1[-1] = 99.0                                   # final partial block: 99 V at the end

    tr1 = Trace(1, v1, 1e6, 1.0, 0.0, unit="V")
    tr2 = Trace(2, v2, 1e6, 1.0, 0.0, unit="V")
    cap = Capture({1: tr1, 2: tr2}, True)
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(cap)
    _diff(v)
    v.fit()

    _dx, dy = v._math_curves["M1"].getData()
    assert np.isnan(dy).any()
    finite_dy = dy[np.isfinite(dy)]
    assert finite_dy.max() == 99.0
    assert 77.0 in finite_dy

    _y0, y1 = v.plot.getPlotItem().vb.viewRange()[1]
    assert y1 >= 99.0

    # Undecimated cursor values at sample 0 (NaN), sample 1 (77 V), and last sample (99 V)
    t0 = -tr1.trigger_index / tr1.srate
    t1 = (1 - tr1.trigger_index) / tr1.srate
    t_last = (n - 1 - tr1.trigger_index) / tr1.srate
    v.set_cursors(t0, t1)
    assert "–" in v.readout_text() and "77.00 V" in v.readout_text()
    v.set_cursors(t1, t_last)
    assert "99.00 V" in v.readout_text()

    # Single-channel curve decimation also keeps both 77 V and 99 V in curve.getData() and Fit
    v_single = WaveformView()
    qtbot.addWidget(v_single)
    v_single.show_capture(Capture({1: Trace(1, v1.copy(), 1e6, 1.0, 0.0)}, True))
    v_single.fit()
    _cx, cy = v_single.curves[1].getData()
    assert np.isnan(cy).any()
    assert np.nanmax(cy) == 99.0 and 77.0 in cy[np.isfinite(cy)]
    assert v_single.plot.getPlotItem().vb.viewRange()[1][1] >= 99.0


# ---- N4: NaN gaps survive both downsampling passes ----------------------------------------------------

def _shown_view(qtbot, cap):
    """A WaveformView shown at a real size, so pyqtgraph's pixel pass actually downsamples the display."""
    from PySide6.QtWidgets import QApplication

    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(700, 500)
    v.show()
    qtbot.waitExposed(v)
    v.show_capture(cap)
    QApplication.processEvents()
    return v


def test_gaps_survive_the_pixel_downsample_on_a_shown_trace(qtbot):
    """N4: a 40,001-sample math trace (M1 = CH1 − CH2). A 3-sample gap sits exactly in one k=3 block: the first
    pass keeps it as two NaNs, but the custom pixel pass (ds~7) saw only mixed blocks and bridged it,
    leaving zero NaNs in what is rendered. The rendered data must still break at the gap, and the
    extrema and Fit must stay right (the F8 checks)."""
    from PySide6.QtWidgets import QApplication

    from metrideck.desk.plot import MAX_PAIRS

    n = 2 * MAX_PAIRS + 1                            # 40,001: k=3
    v1 = np.zeros(n)
    v2 = np.zeros(n)
    v1[5_001:5_004] = np.nan                         # exactly block 1667: two NaNs after pass 1
    v1[10] = 77.0
    v1[-1] = 99.0
    cap = Capture({1: Trace(1, v1, 1e6, 1.0, 0.0, unit="V"),
                   2: Trace(2, v2, 1e6, 1.0, 0.0, unit="V")}, True)
    v = _shown_view(qtbot, cap)
    _diff(v)
    v.fit()
    QApplication.processEvents()

    _dx, dy = v._math_curves["M1"].getData()                 # what is actually rendered, after both passes
    assert np.isnan(dy).any(), "the pixel pass bridged the NaN gap"
    finite = dy[np.isfinite(dy)]
    assert finite.max() == 99.0 and 77.0 in finite
    assert v.plot.getPlotItem().vb.viewRange()[1][1] >= 99.0

    _cx, cy = v.curves[1].getData()
    assert np.isnan(cy).any(), "the pixel pass bridged the gap on the channel curve too"


def test_band_never_bridges_a_gap_and_keeps_its_extrema(qtbot):
    """N4: a min/max band with a 2,000-sample gap. The filled band used one continuous path
    (connect='all'); it must be drawn as separate finite spans, with the extrema still in it."""
    from PySide6.QtWidgets import QApplication

    from metrideck.desk.plot import MAX_PAIRS

    n = MAX_PAIRS + 1
    lo = np.zeros(n)
    hi = np.zeros(n)
    mid = np.zeros(n)
    lo[2_000:4_000] = np.nan
    hi[2_000:4_000] = np.nan
    lo[100], hi[100] = -12.0, 35.0
    lo[-1], hi[-1] = 42.0, 42.0
    cap = Capture({1: Trace(1, mid, 1e6, 0.0, 0.0, unit="V", envelope=(lo, hi))}, True)
    v = _shown_view(qtbot, cap)
    v.fit()
    QApplication.processEvents()

    _bx, by = v.bands[1].getData()
    assert np.isnan(by).any(), "the band data bridges the gap"
    finite = by[np.isfinite(by)]
    assert finite.min() == -12.0 and finite.max() == 42.0 and 35.0 in finite

    path = v.bands[1].getPath()                      # the painter path: one subpath per finite span
    moves = sum(1 for i in range(path.elementCount()) if path.elementAt(i).isMoveTo())
    assert moves >= 2, "the filled band is one continuous path across the gap"
    y0, y1 = v.plot.getPlotItem().vb.viewRange()[1]
    assert y0 <= -12.0 and y1 >= 42.0


# ---- N5: decimating a deep record with sparse NaNs stays in bounded memory -----------------------------

def _peak_mb_and_time(fn):
    """Wall time of `fn` and `tracemalloc` peak temporary allocations (MiB)."""
    import tracemalloc

    tracemalloc.start()
    try:
        t0 = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - t0
        _, tm_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return elapsed, tm_peak / 2**20


def test_deep_record_decimation_bounded_time_and_memory(qtbot):
    """N5: 8,000,000 float64 points with a NaN every 113 samples. The NaN fallback used to copy nearly
    the whole record several times over on the GUI thread (~191 MiB / ~123 MiB measured at review).
    Each pass must keep its temporary allocations under 64 MiB."""
    from metrideck.desk.plot import _band_data, _display_data

    n = 8_000_000
    volts = np.zeros(n)
    volts[::113] = np.nan
    lo = np.where(np.arange(n) % 2, volts, -volts)
    hi = np.where(np.arange(n) % 2, -volts, volts)
    tr = Trace(1, volts, 1e6, 1.0, 0.0, unit="V")
    tr_env = Trace(1, volts, 1e6, 1.0, 0.0, unit="V", envelope=(lo, hi))

    t_disp, tm_disp = _peak_mb_and_time(lambda: _display_data(tr))
    t_band, tm_band = _peak_mb_and_time(lambda: _band_data(tr_env))
    assert tm_disp < 64.0, f"_display_data tracemalloc peaked at {tm_disp:.1f} MiB"
    assert tm_band < 64.0, f"_band_data tracemalloc peaked at {tm_band:.1f} MiB"
    assert t_disp < 20.0, f"_display_data took {t_disp:.2f} s"
    assert t_band < 20.0, f"_band_data took {t_band:.2f} s"


# ---- P3/P4: band decimation reduces each finite span separately; Fit sees one-sided extremes ---------

def _sparse_nan_band(n, every=113):
    """A ±1 V envelope whose two sides are both missing at every `every`-th sample."""
    lo = np.full(n, -1.0)
    hi = np.full(n, 1.0)
    lo[::every] = np.nan
    hi[::every] = np.nan
    return lo, hi


def _fill_area(bx: np.ndarray, by: np.ndarray) -> float:
    """Total shoelace area of the finite spans of a `_band_polygon` result."""
    ok = np.isfinite(bx) & np.isfinite(by)
    padded = np.concatenate(([False], ok, [False]))
    d = np.diff(padded.astype(np.int8))
    total = 0.0
    for s, e in zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)):
        x, y = bx[s:e], by[s:e]
        total += 0.5 * abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))))
    return total


def _fill_covers(bx: np.ndarray, by: np.ndarray, x0: float, x1: float) -> bool:
    """True if any edge of a closed fill subpath spans the open interval (x0, x1) in seconds: the fill
    draws over the interval even when no vertex sits inside it. An edge that only touches an end (a
    vertical edge at x0 or x1) is not a crossing; the 1 ps tolerance absorbs rounding at the ends."""
    tol = 1e-12
    ok = np.isfinite(bx) & np.isfinite(by)
    padded = np.concatenate(([False], ok, [False]))
    d = np.diff(padded.astype(np.int8))
    for s, e in zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)):
        pts = list(zip(bx[s:e], by[s:e]))
        pts.append(pts[0])                       # every subpath closes on itself
        for (xa, _), (xb, _) in zip(pts, pts[1:]):
            if min(xa, xb) < x1 - tol and max(xa, xb) > x0 + tol:
                return True
    return False


def test_band_fill_excludes_missing_samples(qtbot):
    """P3: 80,001 points, one k=5 block with samples 101-103 missing, and a gap at sample 105 that
    starts the next block. In each case the fill contains the valid samples on both sides of the gap,
    nothing at any missing location, and no polygon edge crosses the missing interval: a vertex-only
    check can pass while an edge spans the gap, and the collapsed midpoint used to draw such an edge."""
    n = 80_001
    for missing, before, after in (((101, 102, 103), 100.0, 104.0), ((105,), 104.0, 106.0)):
        lo = np.full(n, -1.0)
        hi = np.full(n, 1.0)
        lo[list(missing)] = np.nan
        hi[list(missing)] = np.nan
        cap = Capture({1: Trace(1, (lo + hi) / 2.0, 1e6, 1.0, 0.0, unit="V", trigger_offset=0,
                                envelope=(lo, hi))}, True)
        v = WaveformView()
        qtbot.addWidget(v)
        v.show_capture(cap)
        bx, by = v.bands[1].getData()            # the enclosed fill: closed polygons + NaN separators
        drawn = bx[np.isfinite(bx) & np.isfinite(by)] * 1e6
        for gap in missing:
            assert not np.any(np.isclose(drawn, float(gap))), f"the fill covers the missing sample at {gap} µs"
        assert not _fill_covers(bx, by, before * 1e-6, after * 1e-6), (
            f"a fill edge crosses the gap between {before} and {after} µs")
        assert np.any(np.isclose(drawn, before)) and np.any(np.isclose(drawn, after))


def test_band_keeps_run_boundary_samples(qtbot):
    """I1: a gap at a block boundary dropped the boundary sample of the neighbouring fully finite
    block, which emitted only its midpoint. A gap at sample 105 (k=5) must keep the run's last
    sample at 104 µs; a gap at sample 100 must keep the previous block's last sample at 99 µs; and
    the record's own endpoints survive a gap anywhere in the middle."""
    n = 80_001

    def drawn_us(gap_at):
        lo = np.full(n, -1.0)
        hi = np.full(n, 1.0)
        lo[gap_at] = np.nan
        hi[gap_at] = np.nan
        tr = Trace(1, np.zeros(n), 1e6, 1.0, 0.0, unit="V", trigger_offset=0, envelope=(lo, hi))
        v = WaveformView()
        qtbot.addWidget(v)
        v.show_capture(Capture({1: tr}, True))
        bx, by = v.bands[1].getData()
        return bx[np.isfinite(bx) & np.isfinite(by)] * 1e6

    drawn = drawn_us(105)
    assert np.any(np.isclose(drawn, 104.0)), "the run's last sample before a gap at a block edge was dropped"
    drawn = drawn_us(100)
    assert np.any(np.isclose(drawn, 99.0)), "the run's last sample before a gap at the record start was dropped"
    drawn = drawn_us(40_000)
    assert np.any(np.isclose(drawn, 0.0)), "the record's first sample was dropped"
    assert np.any(np.isclose(drawn, float(n - 1))), "the record's last sample was dropped"


def test_band_keeps_fill_with_sparse_nans(qtbot):
    """P3: 8,000,000 points with one NaN every 113 samples. Each jointly finite span keeps its own
    non-zero-width fill, so the band's polygons have non-zero total area; the collapsed midpoint
    left every retained point isolated between separators, with zero area."""
    from metrideck.desk.plot import _band_data, _band_polygon

    n = 8_000_000
    lo, hi = _sparse_nan_band(n)
    tr = Trace(1, np.zeros(n), 1e6, 1.0, 0.0, unit="V", envelope=(lo, hi))
    bt, blo, bhi = _band_data(tr)
    bx, by, _ = _band_polygon(bt, blo, bhi)
    assert _fill_area(bx, by) > 0.0, "the band lost its fill over valid spans"


def test_fit_sees_one_sided_spike(qtbot):
    """P4: a block whose lower envelope is all NaN and whose upper envelope holds one 80 V sample.
    Fit's top is ≥ 80 V: each side's finite samples give Fit its own bound, so a one-sided extreme
    is not dropped by the decimation."""
    n = 80_001                                   # k=5: samples 50,000-50,004 share block 10,000
    lo = np.zeros(n)
    hi = np.zeros(n)
    lo[50_000:50_005] = np.nan                   # that block's lower envelope is all missing
    hi[50_000] = 80.0                            # one 80 V sample on the upper envelope
    tr = Trace(1, np.zeros(n), 1e6, 1.0, 0.0, unit="V", trigger_offset=0, envelope=(lo, hi))
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({1: tr}, True))
    v.fit()
    _y0, y1 = v.plot.getPlotItem().vb.viewRange()[1]
    assert y1 >= 80.0


def test_band_decimation_time_budget(qtbot):
    """Guard against a big slowdown, not a benchmark: 2,000,000 points with one NaN every 113
    samples decimate in under 0.5 s (best of two runs)."""
    from metrideck.desk.plot import _band_data

    n = 2_000_000
    lo, hi = _sparse_nan_band(n)
    tr = Trace(1, np.zeros(n), 1e6, 1.0, 0.0, unit="V", envelope=(lo, hi))
    runs = []
    for _ in range(2):
        t0 = time.perf_counter()
        _band_data(tr)
        runs.append(time.perf_counter() - t0)
    best = min(runs)
    assert best < 0.5, f"band decimation of 2 M points took {best:.2f} s (runs: {runs})"


def test_band_keeps_run_interior_peak(qtbot):
    """I2: mixed-block decimation kept only a run's endpoints, dropping an interior peak that the
    pre-decimation row max had shown. Samples 100–102 jointly finite, 103 missing, an 80 V upper
    spike at 101: the drawn band must contain the spike at its own sample time, not just the run's
    1 V endpoints."""
    from metrideck.desk.plot import _band_data

    n = 80_001
    lo = np.full(n, -1.0)
    hi = np.full(n, 1.0)
    lo[103] = np.nan
    hi[103] = np.nan
    hi[101] = 80.0
    tr = Trace(1, np.zeros(n), 1e6, 1.0, 0.0, unit="V", trigger_offset=0, envelope=(lo, hi))
    bt, blo, bhi = _band_data(tr)
    assert np.any(np.isclose(bhi, 80.0)), "the run's interior peak was decimated away"
    assert np.any(np.isclose(bt[np.isclose(bhi, 80.0)] * 1e6, 101.0)), "the peak lost its sample time"
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({1: tr}, True))
    bx, by = v.bands[1].getData()
    drawn = by[np.isfinite(bx) & np.isfinite(by)]
    assert np.any(np.isclose(drawn, 80.0)), "the drawn band lost the interior peak"


def test_band_treats_infinity_as_missing(qtbot):
    """I3: an infinite envelope sample is missing, exactly like a NaN. An upper +inf at sample 102
    in an otherwise finite block (k=5) must not become a single infinite representative: the runs
    through 101 and from 103 survive, and no infinite point is emitted."""
    from metrideck.desk.plot import _band_data

    n = 80_001
    lo = np.full(n, -1.0)
    hi = np.full(n, 1.0)
    hi[102] = np.inf
    tr = Trace(1, np.zeros(n), 1e6, 1.0, 0.0, unit="V", trigger_offset=0, envelope=(lo, hi))
    bt, blo, bhi = _band_data(tr)
    assert not np.any(np.isinf(bt) | np.isinf(blo) | np.isinf(bhi)), "an infinite point was emitted"
    drawn = bt * 1e6
    for keep in (100.0, 101.0, 103.0, 104.0):
        assert np.any(np.isclose(drawn[np.isfinite(blo) & np.isfinite(bhi)], keep)), (
            f"the runs through the infinite sample lost {keep} µs")


def test_fit_keeps_bound_when_other_side_missing(qtbot):
    """I4: an all-NaN lower side and an upper side with an 80 V spike. Each side's bound stands on
    its own: the surviving upper bound reaches Fit even though the lower side has no finite sample,
    instead of the whole record falling back to the midpoint."""
    n = 80_001
    lo = np.full(n, np.nan)
    hi = np.zeros(n)
    hi[50_000] = 80.0
    tr = Trace(1, np.zeros(n), 1e6, 1.0, 0.0, unit="V", trigger_offset=0, envelope=(lo, hi))
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({1: tr}, True))
    v.fit()
    y0, y1 = v.plot.getPlotItem().vb.viewRange()[1]
    assert y1 >= 80.0, "the surviving upper bound was discarded"
    assert y0 <= 0.0, "the missing lower side did not fall back to the midpoint's floor"


def test_fit_one_sided_bound_never_reverses(qtbot):
    """I4 (review fix 2): a missing lower side with a 100 V midpoint and a finite 0 V upper bound,
    sharing the left axis with a 40-50 V trace on channel 3. The lower side's fallback must not reverse
    the pair, and Fit's range must include the surviving 0 V bound and the 50 V trace."""
    n = 1000
    lo = np.full(n, np.nan)
    hi = np.zeros(n)
    tr1 = Trace(1, np.full(n, 100.0), 1e6, 1.0, 0.0, unit="V", trigger_offset=0, envelope=(lo, hi))
    tr3 = Trace(3, np.where(np.arange(n) % 2, 40.0, 50.0), 1e6, 1.0, 0.0, unit="V", trigger_offset=0)
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({1: tr1, 3: tr3}, True))
    v.fit()
    y0, y1 = v.plot.getPlotItem().vb.viewRange()[1]
    assert y0 <= 0.0, f"Fit's range {y0:.2f}..{y1:.2f} V excludes the surviving 0 V bound"
    assert y1 >= 50.0, f"Fit's range {y0:.2f}..{y1:.2f} V excludes the 50 V trace"

# ---- channel names, four channels, one title format (GUI consistency task 3) -------------------------

def _four_channel_capture(a_volts: float = 1.0, c_volts: float = 5.0, *, visible=(1, 2, 3, 4)) -> Capture:
    """A ±a V on channel 1 and ±c V on channel 3 (the Fluke 190's C), with channels 2 and 4 as 0.5 V sines."""
    srate = 1e6
    t = np.arange(400) / srate
    sine = np.sin(2 * np.pi * 1e4 * t)
    traces = {1: Trace(1, a_volts * sine, srate, 0.0, 0.0),
              2: Trace(2, 0.5 * sine, srate, 0.0, 0.0),
              3: Trace(3, c_volts * sine, srate, 0.0, 0.0),
              4: Trace(4, 0.5 * sine, srate, 0.0, 0.0)}
    return Capture({ch: traces[ch] for ch in visible}, True, datetime(2026, 12, 6, 10, 0, 0))


def test_empty_meter_plot_names_inputs(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    _diff(v)
    assert v.math_status()["M1"] == "needs CH1"                # the Hantek's names until told otherwise
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    assert v.math_status()["M1"] == "needs A"


def test_channel_names_reach_buttons_and_math(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    v.show_capture(_four_channel_capture())
    assert [v.channel_buttons[ch].text() for ch in (1, 2, 3, 4)] == ["A", "B", "C", "D"]
    _diff(v, 2, 1)
    assert v.readout_text().splitlines()[0].split("\t")[-1] == "M1 B \u2212 A (V)"


def test_fit_includes_c_and_d(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(600, 400)
    v.show()
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    v.show_capture(_four_channel_capture(a_volts=1.0, c_volts=5.0))
    v.fit()
    lo, hi = v._views[1].viewRange()[1]
    assert lo <= -5 and hi >= 5


def test_left_axis_names_shared_channels(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    v.show_capture(_four_channel_capture(visible=(1, 2, 3, 4)))
    v.set_channel_visible(2, False)
    assert v.plot.getAxis("left").labelText.startswith("A, C, D (V)")
    assert v.plot.getAxis("right").labelText == ""
    v.set_channel_visible(3, False)
    v.set_channel_visible(4, False)
    assert v.plot.getAxis("left").labelText.startswith("A (V)")


def test_title_has_timestamp_for_hantek():
    from metrideck.desk.plot import capture_title
    cap = Capture({1: Trace(1, np.zeros(10), 1e6, 1.0, 0.0)}, True)
    assert capture_title("Capture 1", cap, {}).endswith(f"{cap.timestamp.astimezone():%Y-%m-%d %H:%M:%S}")


def test_math_on_left_names_visible_c_and_d(qtbot):
    """A hidden and M1 = A - B on: the left axis still names the visible C and D, with the math channel after
    them; with C and D hidden too, the math channel alone keeps today's label."""
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    v.show_capture(_four_channel_capture())
    v.set_channel_visible(1, False)
    _diff(v)
    assert v.plot.getAxis("left").labelText.startswith("C, D (V) \u00b7 M1 A \u2212 B")
    v.set_channel_visible(3, False)
    v.set_channel_visible(4, False)
    assert v.plot.getAxis("left").labelText == "M1 A \u2212 B (V)"


def test_lone_c_is_plain_and_ch1_and_ch2_keep_their_detail(qtbot):
    """V/div and coupling on the axis belong to CH1 and CH2 alone; a lone C (or D) is its name and unit."""
    settings = {":CHANnel1:SCALe": 2.0, ":CHANnel1:COUPling": "DC",
                ":CHANnel2:SCALe": 0.5, ":CHANnel2:COUPling": "DC",
                ":CHANnel3:SCALe": 2.0, ":CHANnel3:COUPling": "DC"}
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    v.set_info(None, settings)
    v.show_capture(_four_channel_capture(visible=(3,)))
    assert v.plot.getAxis("left").labelText == "C (V)"
    v.show_capture(_four_channel_capture(visible=(1,)))
    assert "2 V/div" in v.plot.getAxis("left").labelText
    v.show_capture(_four_channel_capture(visible=(2,)))
    assert v.plot.getAxis("right").labelText.startswith("B (V) \u00b7 500 mV/div")


# ---- math channels (task 3) ---------------------------------------------------------------------------

def _vi_capture(points=200):
    """CH1 in volts, CH2 in amps, on the same grid."""
    t = np.arange(points) / 1e6
    v1 = 2.0 + np.sin(2 * np.pi * 1e4 * t)
    v2 = 0.5 + 0.25 * np.cos(2 * np.pi * 1e4 * t)
    return Capture({1: Trace(1, v1, 1e6, 1.0, 0.0, unit="V", trigger_offset=0),
                    2: Trace(2, v2, 1e6, 0.5, 0.0, unit="A", trigger_offset=0)}, True)


def test_set_math_draws_curve_and_readout(qtbot):
    from metrideck.colours import math_colour

    v = WaveformView()
    qtbot.addWidget(v)
    cap = _vi_capture()
    v.show_capture(cap)
    v.set_math([_math("mul")])
    assert v.math_status() == {"M1": None}
    np.testing.assert_allclose(v.math_traces()["M1"].volts, cap.traces[1].volts * cap.traces[2].volts)
    assert v.math_traces()["M1"].unit == "W"
    assert v._math_curves["M1"].opts["pen"].color().name() == math_colour("M1", True)
    (axis, side), = v._math_sides                   # watts are on neither the axis of the volts nor of the amps
    assert v._math_curves["M1"] in side.addedItems and axis.linkedView() is side
    text = v.readout_text()
    assert "M1 CH1 × CH2 (W)" in text
    assert " W" in text.splitlines()[1]
    assert v.math() == [_math("mul")]


def test_set_math_does_not_emit_but_edit_math_does(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(_vi_capture())
    seen = []
    v.math_changed.connect(seen.append)
    v.set_math([_math("mul")])
    assert seen == []
    v.edit_math([_math("div")])
    assert seen == [[_math("div")]] and v.math() == [_math("div")]


def test_math_survives_show_capture(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(_vi_capture())
    v.set_math([_math("mul")])
    cap2 = _vi_capture()
    cap2.traces[1].volts[:] = 10.0
    v.show_capture(cap2)
    assert v.math() == [_math("mul")]
    np.testing.assert_allclose(v.math_traces()["M1"].volts, 10.0 * cap2.traces[2].volts)
    assert v._math_curves["M1"].isVisible()


def test_unavailable_math_has_no_curve(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({1: Trace(1, np.array([1.0, 2.0]), 1e6, 1.0, 0.0)}, True))
    v.set_math([_math("mul")])
    assert v.math_status()["M1"] == "needs CH2"
    assert v.math_traces() == {}
    assert "M1" not in v._math_curves or not v._math_curves["M1"].isVisible()
    assert "M1" not in v.readout_text()
    assert "M1" not in v._readout_headers


def test_all_nan_math_fit_does_not_raise(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    zero = Trace(2, np.zeros(50), 1e6, 1.0, 0.0, unit="V", trigger_offset=0)
    one = Trace(1, np.linspace(0, 1, 50), 1e6, 1.0, 0.0, unit="V", trigger_offset=0)
    v.show_capture(Capture({1: one, 2: zero}, True))
    v.set_math([_math("div")])
    assert np.isnan(v.math_traces()["M1"].volts).all()
    v.fit()
    v.reset_view()
    v.set_channel_visible(1, False)
    v.fit()
    v.reset_view()
    v.set_cursors(0.0, 1e-5)
    assert v.readout_text().splitlines()[1].split("\t")[-1] == "–"


def test_dimensionless_math_cursor_readout_has_no_si_prefix(qtbot):
    """F7: M1 = CH1 ÷ CH2 with equal units is dimensionless; the readout shows a plain number,
    never an SI prefix ('-31.01 m' reads as metres)."""
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({
        1: Trace(1, np.array([0.0, 0.0, -0.03101, 0.0]), 1e6, 1.0, 0.0, trigger_offset=2),
        2: Trace(2, np.ones(4), 1e6, 1.0, 0.0, trigger_offset=2),
    }, True))
    v.set_math([_math("div")])
    assert v.math_status()["M1"] is None
    assert v.math_traces()["M1"].unit == ""                    # equal units divide out: dimensionless
    v.set_cursors(0.0, 1e-6)
    lines = v.readout_text().splitlines()
    assert lines[1].split("\t")[-1] == "-0.03101"              # M1 at 0 µs: -0.03101 / 1.0
    assert lines[2].split("\t")[-1] == "0.000"                 # M1 at +1 µs: 0.0 / 1.0
    assert lines[3].split("\t")[-1] == "0.03101"               # the delta, likewise plain


def test_math_visible_toggle(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    _diff(v)
    assert v.math_visible("M1")
    v.set_math_visible("M1", False)
    assert not v.math_visible("M1")
    assert not v._math_curves["M1"].isVisible()
    assert "M1" not in v.readout_text() and "M1" not in v._readout_headers
    v.set_math_visible("M1", True)
    assert v._math_curves["M1"].isVisible() and "M1 CH1 − CH2 (V)" in v.readout_text()
    v.set_math_visible("M1", False)
    v.show_capture(make_capture())                  # a view-only choice that outlives a capture
    assert not v.math_visible("M1") and not v._math_curves["M1"].isVisible()


def test_live_skip_rule(qtbot, monkeypatch):
    v = WaveformView()
    qtbot.addWidget(v)
    now = [0.0]
    v._clock = lambda: now[0]
    cap = _vi_capture()
    v.set_capture_info(None, cap, None, live=True)
    v.show_capture(cap)
    v.set_math([_math("mul")])
    first = v.math_traces()["M1"].volts.copy()

    def slow_evaluate(*a, **k):
        now[0] += 5.0                               # one evaluation "takes" 5 s
        return real(*a, **k)

    from metrideck.desk import plot
    from metrideck.records import math_channels
    real = math_channels.evaluate
    monkeypatch.setattr(plot.mc, "evaluate", slow_evaluate)

    cap2 = _vi_capture()
    cap2.traces[1].volts[:] = 7.0
    now[0] += 0.1
    v.set_capture_info(None, cap2, None, live=True)
    v.show_capture(cap2)                            # the previous evaluation was quick: recomputed, now 5 s
    np.testing.assert_allclose(v.math_traces()["M1"].volts, 7.0 * cap2.traces[2].volts)
    assert not np.allclose(first, v.math_traces()["M1"].volts)

    cap3 = _vi_capture()
    cap3.traces[1].volts[:] = 9.0
    now[0] += 0.1
    v.set_capture_info(None, cap3, None, live=True)
    v.show_capture(cap3)                            # the last evaluation (5 s) outlasts half the gap: skipped
    np.testing.assert_allclose(v.math_traces()["M1"].volts, 7.0 * cap2.traces[2].volts)

    cap4 = _vi_capture()
    cap4.traces[1].volts[:] = 11.0                  # a frame no earlier one holds: set_info cannot precompute it
    now[0] += 0.1
    v.set_capture_info("saved", cap4, None)         # a saved capture always recomputes
    v.show_capture(cap4)
    np.testing.assert_allclose(v.math_traces()["M1"].volts, 11.0 * cap4.traces[2].volts)


def test_live_skip_recovers_at_a_steady_cadence(qtbot, monkeypatch):
    """One slow evaluation must not freeze the math: at most one frame in a row is skipped, and the cost
    is measured again each time it evaluates."""
    from metrideck.desk import plot
    from metrideck.records import math_channels

    v = WaveformView()
    qtbot.addWidget(v)
    now = [0.0]
    v._clock = lambda: now[0]
    cost = [5.0]
    real = math_channels.evaluate

    def evaluate(*a, **k):
        now[0] += cost[0]
        return real(*a, **k)

    monkeypatch.setattr(plot.mc, "evaluate", evaluate)
    v.set_math([_math("mul")])
    shown = []
    for i in range(1, 9):
        if i == 3:
            cost[0] = 0.0                           # the slow spell is over
        cap = _vi_capture()
        cap.traces[1].volts[:] = float(i)
        now[0] += 1.0                               # a steady one-second cadence
        v.set_capture_info(None, cap, None, live=True)
        v.show_capture(cap)
        shown.append(round(float(v.math_traces()["M1"].volts[0] / cap.traces[2].volts[0])))
    assert shown == [1, 1, 3, 4, 5, 6, 7, 8]        # frame 2 skipped once, then every frame evaluates


def test_math_names_follow_channel_names(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_channel_names({1: "A", 2: "B"})
    v.show_capture(make_capture())
    v.set_math([_math("mul")])
    assert "M1 A × B" in v.readout_text().splitlines()[0]


def test_math_emphasis_and_four_channels(qtbot):
    from metrideck.colours import math_colour

    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    v.set_math([_math("sub", 1, 2, "M1"), _math("add", 1, 2, "M2"),
                {"id": "M3", "expr": {"op": "neg", "args": [{"math": "M1"}]}},
                {"id": "M4", "expr": {"op": "abs", "args": [{"math": "M3"}]}}])
    assert set(v._math_curves) == {"M1", "M2", "M3", "M4"}
    assert [v._readout_headers[m].text() for m in ("M1", "M2", "M3", "M4")][2] == "M3 −M1 (V)"
    v.set_emphasis("M2")
    assert v._math_curves["M2"].opts["pen"].color().name() == math_colour("M2", True)
    assert v._math_curves["M1"].opts["pen"].color().name() != math_colour("M1", True)
    v.set_emphasis(1)
    assert v._math_curves["M2"].opts["pen"].color().name() != math_colour("M2", True)
    v.set_emphasis(None)
    assert v._math_curves["M4"].opts["pen"].color().name() == math_colour("M4", True)
    v.set_math([_math("sub", 1, 2, "M1")])         # removed ids lose their curve
    assert set(v._math_curves) == {"M1"}


def test_clear_keeps_math_definitions(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    _diff(v)
    v.clear()
    assert v.math() == [_math()] and v.math_traces() == {}
    assert not v._math_curves["M1"].isVisible()


def test_math_in_other_units_keeps_a_coloured_axis_label(qtbot):
    from metrideck.colours import math_colour

    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(_vi_capture())
    v.set_math([_math("mul")])                      # W, with CH1 (V) visible on the left axis
    (axis, side), = v._math_sides
    assert axis.labelText == "M1 CH1 × CH2 (W)" and axis.isVisible()
    assert axis.labelStyle["color"] == math_colour("M1", True)
    assert "M1" not in v.plot.getAxis("left").labelText
    v.set_channel_visible(1, False)                 # the left axis is free, and the math channel takes it
    assert v.plot.getAxis("left").labelText == "M1 CH1 × CH2 (W)"
    assert not axis.isVisible()
    v.set_math([_math("sub", 1, 1)])                # same unit as CH1 (V): with CH1, on its axis
    v.set_channel_visible(1, True)
    assert "M1" not in v.plot.getAxis("left").labelText
    assert not axis.isVisible() and v._math_curves["M1"] in v._views[1].addedItems


def test_math_in_other_units_does_not_squash_the_channel(qtbot):
    """12 V at 2 A is 24 W; at 400 V it is kilowatts, and the channel was a flat line beside them."""
    v = WaveformView()
    qtbot.addWidget(v)
    t = np.arange(1000) / 1e6
    wave = np.sin(2 * np.pi * 1e4 * t)
    v.show_capture(Capture({1: Trace(1, 400 * wave, 1e6, 100.0, 0.0, unit="V", trigger_offset=0),
                            2: Trace(2, 10 * wave, 1e6, 5.0, 0.0, unit="A", trigger_offset=0)}, True))
    before = v._views[1].viewRange()[1]
    v.set_math([_math("mul"), _math("div", mid="M2"), {"id": "M3", "expr": {"op": "abs", "args": [{"math": "M1"}]}}])
    assert v._views[1].viewRange()[1] == before
    axes = {ax.labelText: vb for ax, vb in v._math_sides if ax.isVisible()}
    assert len(axes) == 2                           # one for each unit: W for M1 and M3, and V/A for M2
    watts = next(vb for text, vb in axes.items() if "(W)" in text)
    assert v._math_curves["M1"] in watts.addedItems
    lo, hi = watts.viewRange()[1]
    assert lo <= 0 and 4000 <= hi <= 12000
    for vb in axes.values():                        # and the same time under every curve
        assert vb.viewRange()[0] == pytest.approx(v._views[1].viewRange()[0])


def test_math_in_other_units_names_itself_beside_c_and_d(qtbot):
    from metrideck.colours import math_colour

    v = WaveformView()
    qtbot.addWidget(v)
    v.set_channel_names({1: "A", 2: "B", 3: "C", 4: "D"})
    v.show_capture(_four_channel_capture())
    v.set_math([{"id": "M1", "expr": {"op": "integrate", "args": [{"ch": 1}]}}])      # V·s
    v.set_channel_visible(1, False)
    assert v.plot.getAxis("left").labelText.startswith("C, D (V)")
    (axis, _side), = v._math_sides
    assert axis.labelText == "M1 \u222b A (V·s)" and axis.labelStyle["color"] == math_colour("M1", True)


def test_show_saved_capture_evaluates_math_once(qtbot, monkeypatch):
    from metrideck.desk import plot
    from metrideck.records import math_channels

    v = WaveformView()
    qtbot.addWidget(v)
    v.set_math([_math("mul")])
    calls = 0
    real = math_channels.evaluate

    def counted(*a, **k):
        nonlocal calls
        calls += 1
        return real(*a, **k)

    monkeypatch.setattr(plot.mc, "evaluate", counted)
    cap = _vi_capture()
    v.set_capture_info("saved", cap, None)
    v.show_capture(cap)
    assert calls == 1


def test_non_editable_view_hides_math_separator(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_math_editable(False)
    v.show_capture(_vi_capture())
    assert v._math_sep.isHidden()


def test_zooming_into_a_deep_record_draws_its_samples_again(qtbot):
    """Two 10 ns glitches 190 ns apart in 1 M samples: zoomed in on the second, the samples of the visible
    range are drawn, not the (min, max) pairs of the whole record. Zoomed out the pairs come back."""
    n, srate = 1_000_000, 1e9
    volts = np.zeros(n)
    second = n // 2 + 200
    volts[second - 200:second - 190] = 3.3
    volts[second:second + 10] = 3.3
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(800, 400)
    v.show_capture(Capture({1: Trace(1, volts, srate, 1.0, 0.0)}, True))
    whole = len(v.curves[1].getOriginalDataset()[0])
    t = (second - n // 2) / srate
    v.zoom_to(t - 20e-9, t + 30e-9)

    x, y = v.curves[1].getOriginalDataset()
    seen = (x >= t - 20e-9) & (x <= t + 30e-9)
    i = np.round(x[seen] * srate).astype(int) + n // 2
    assert seen.sum() >= 50 and np.array_equal(y[seen], volts[i])          # every sample in view, as it is
    assert x[0] == pytest.approx(-(n // 2) / srate, abs=1e-7)              # still the whole record's data
    assert x[-1] == pytest.approx((n // 2 - 1) / srate, abs=1e-7) and np.all(np.diff(x) >= 0)

    v.fit()
    assert len(v.curves[1].getOriginalDataset()[0]) == whole


def test_a_deep_math_result_and_band_are_drawn_again_when_zoomed(qtbot):
    n, srate = 100_000, 1e6
    volts = np.sin(np.arange(n) / 7.0)
    v = WaveformView()
    qtbot.addWidget(v)
    v.resize(800, 400)
    v.show_capture(Capture({1: Trace(1, volts, srate, 1.0, 0.0),
                            2: Trace(2, volts, srate, 1.0, 0.0, envelope=(volts - 1, volts + 1))}, True))
    v.set_math([_math("add", 1, 1)])
    v.zoom_to(0.0, 100e-6)

    def in_view(x):
        return np.count_nonzero((x >= 0.0) & (x <= 100e-6))

    assert in_view(v._math_curves["M1"].getOriginalDataset()[0]) >= 100
    assert in_view(v.bands[2].getData()[0]) >= 200                        # both edges of the band


def test_footer_of_a_min_max_record_takes_peak_to_peak_from_the_pairs(qtbot):
    n = 300
    lo, hi = np.full(n, -5.0), np.full(n, 5.0)
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({1: Trace(1, (lo + hi) / 2, 1e3, 2.0, 0.0, envelope=(lo, hi))}, True))
    text = v._stats_label.text()
    assert "10.0 Vpp" in text and "rms" not in text


def test_fit_fills_the_plot_with_a_small_signal(qtbot):
    volts = 100e-6 * np.sin(np.linspace(0, 20, 1000))                      # 200 µA peak to peak
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(Capture({1: Trace(1, volts, 1e3, 1.0, 0.0, unit="A")}, True))
    v.fit()
    lo, hi = v.plot.getPlotItem().vb.viewRange()[1]
    assert np.ptp(volts) / (hi - lo) > 0.8
    v.show_capture(Capture({1: Trace(1, np.full(1000, 2.0), 1e3, 1.0, 0.0)}, True))
    lo, hi = v.plot.getPlotItem().vb.viewRange()[1]
    assert (lo, hi) == pytest.approx((1.999, 2.001))                       # a flat one keeps a fixed margin
