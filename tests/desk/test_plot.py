"""WaveformView: responsiveness, cursors, zoom (Qt offscreen)."""
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from hantek_dso2000.desk.plot import WaveformView  # noqa: E402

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
    from hantek_dso2000.desk.plot import capture_title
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
    from hantek_dso2000.desk.plot import DIVS, division_range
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
    from hantek_dso2000.desk.plot import MAX_PAIRS
    from hantek_dso2000.waveform import Capture, Trace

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
    from hantek_dso2000.desk.plot import _time_span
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
    from hantek_dso2000.desk import colours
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
    from hantek_dso2000.desk.plot import NO_LIMIT
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    v.clear()
    limits = v.plot.getPlotItem().vb.state["limits"]
    assert limits["xLimits"] == [-NO_LIMIT, NO_LIMIT]          # None breaks pyqtgraph once an axis is in log mode
    assert limits["xRange"] == [None, None]
