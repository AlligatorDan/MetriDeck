"""WaveformView: responsiveness, cursors, zoom (Qt offscreen)."""
import os
import time
from datetime import datetime

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from freescope.desk.plot import WaveformView  # noqa: E402
from freescope.waveform import Capture, Trace  # noqa: E402

from .conftest import make_capture  # noqa: E402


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
    assert "Δt = 500 µs" in v.readout.text()
    assert "ΔV" in v.readout.text()
    v.set_cursors(-0.00025, 0.0)
    assert v.readout.text().startswith("Δt = 250 µs")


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
    from freescope.desk.plot import capture_title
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
    assert "CH1 ΔV" in v.readout.text() and "CH2 ΔV" in v.readout.text()
    v.set_emphasis(2)
    assert v.curves[1].opts["pen"].color().name() != v.colours[1] and v.curves[2].opts["pen"].color().name() == v.colours[2]


def test_scope_divisions_shared_grid_and_fit(qtbot):
    from freescope.desk.plot import DIVS, division_range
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
    from freescope.desk.plot import MAX_PAIRS
    from freescope.waveform import Capture, Trace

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
    from freescope.desk.plot import _time_span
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
    from freescope.desk import colours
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
    from freescope.desk.plot import NO_LIMIT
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
    from freescope.desk.plot import channel_label, short_channel_label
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
    text = v.readout.text()
    assert "A ΔA = -2 A (A 2 A, B 0 A)" in text                     # named A, and amperes, not volts
    assert "ΔV" not in text and " V)" not in text
    v2 = WaveformView()
    qtbot.addWidget(v2)
    v2.show_capture(make_capture())                                 # a scope capture keeps 'CH1 ΔV'
    v2.set_cursors(0.0001, 0.0007)
    assert "CH1 ΔV" in v2.readout.text() and "ΔA" not in v2.readout.text()


def test_hantek_text_unchanged(qtbot, tmp_path):
    """A1: a scope capture's plot titles, per-channel CSV file and report text are exactly what they were
    before the unit work. tests/desk/golden_hantek_task5.txt was generated at 8ac9316 by
    tools/hantek_text_golden.py, so this compares against the old output, not against the new code."""
    openpyxl = pytest.importorskip("openpyxl")
    import re
    import zipfile
    from freescope.desk import report
    from freescope.desk.library import Library
    from freescope.desk.plot import capture_title

    golden = _golden_sections()
    cap = make_capture()
    v = WaveformView()
    qtbot.addWidget(v)
    v.set_info(capture_title("bench", cap), GOLDEN_SETTINGS)
    v.show_capture(cap)
    shown = {"left": v.plot.getAxis("left").labelText, "right": v.plot.getAxis("right").labelText,
             "bottom": v.plot.getAxis("bottom").labelText, "title": v.title(),
             "curves": ", ".join(c.name() for c in v.curves.values()), "readout": v.readout.text()}
    assert shown == dict(line.partition("=")[::2] for line in golden["plot"].splitlines())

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
