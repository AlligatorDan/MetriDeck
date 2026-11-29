"""Desk GUI regression tests for the 2026-11-22 review (H1, H2, M1-M4, M7, L2-L4, L6)."""
from __future__ import annotations

import os
import threading
import zipfile
from datetime import datetime

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

import pyqtgraph as pg  # noqa: E402
from PySide6.QtCore import QMetaObject, Qt  # noqa: E402

from hantek_dso2000.desk import analyses, colours  # noqa: E402
from hantek_dso2000.desk.capture_tab import TriggerModeDialog  # noqa: E402
from hantek_dso2000.desk.config import DeskConfig  # noqa: E402
from hantek_dso2000.desk.library import Library  # noqa: E402
from hantek_dso2000.desk.library_tab import NAME_COL, NOTES_COL, SORT_ROLE  # noqa: E402
from hantek_dso2000.desk.plot import WaveformView  # noqa: E402
from hantek_dso2000.desk.report import export_report  # noqa: E402
from hantek_dso2000.desk.status import StatusView  # noqa: E402
from hantek_dso2000.desk.window import MainWindow  # noqa: E402
from hantek_dso2000.desk.worker import ScopeWorker  # noqa: E402
from hantek_dso2000.fake import FakeTransport  # noqa: E402
from hantek_dso2000.service.server import ScopeService  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_window import GREEN, StubWorker  # noqa: E402


def test_h1_analyse_theme_switch_with_histogram(qtbot, tmp_path):
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker())
    qtbot.addWidget(win)
    win.worker.status_changed.emit(GREEN)
    win.library.save_capture(make_capture(), name="h1", settings={})
    at = win.analyse_tab
    at.refresh()
    win.lister.wait()
    qtbot.waitUntil(lambda: at.run_button.isEnabled())
    at.select_tool("stats")
    at.stat_kind_combo.setCurrentText("histogram")
    with qtbot.waitSignal(at.analysed):
        at.run_button.click()
    bars = [i for i in at.aux_plot.getPlotItem().items if isinstance(i, pg.BarGraphItem)]
    assert bars
    # Must not raise AttributeError: 'BarGraphItem' object has no attribute 'setPen'
    win.set_theme("light")
    assert bars[0].opts["brush"] == at._colours[1]
    win.set_theme("dark")
    assert bars[0].opts["brush"] == at._colours[1]


def test_h2_analyse_results_isolated_across_channels_and_captures(qtbot, tmp_path):
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker())
    qtbot.addWidget(win)
    win.worker.status_changed.emit(GREEN)
    rec1 = win.library.save_capture(make_capture(), name="c1", settings={})
    rec2 = win.library.save_capture(make_capture(), name="c2", settings={})
    at = win.analyse_tab
    at.refresh()
    win.lister.wait()
    idx1 = next(i for i in range(at.capture_combo.count())
                if at.capture_combo.itemData(i) and at.capture_combo.itemData(i).npz == rec1.npz)
    at.capture_combo.setCurrentIndex(idx1)
    qtbot.waitUntil(lambda: at.run_button.isEnabled())

    # Run Measurements on CH1
    at.channel_combo.setCurrentIndex(at.channel_combo.findData(1))
    at.select_tool("measurements")
    with qtbot.waitSignal(at.analysed):
        at.run_button.click()
    assert at.table.rowCount() > 0

    # Switch to CH2, run Spectrum
    at.channel_combo.setCurrentIndex(at.channel_combo.findData(2))
    at.select_tool("spectrum")
    with qtbot.waitSignal(at.analysed):
        at.run_button.click()

    # Switch back to Measurements on CH2 -> must be EMPTY (not CH1's Measurements!)
    at.select_tool("measurements")
    assert at.table.rowCount() == 0 and at.last_result is None

    # Switch back to CH1 -> CH1's Measurements returns
    at.channel_combo.setCurrentIndex(at.channel_combo.findData(1))
    assert at.table.rowCount() > 0 and at.last_result.channel == 1

    # Switch to rec2 -> must be EMPTY
    idx2 = next(i for i in range(at.capture_combo.count())
                if at.capture_combo.itemData(i) and at.capture_combo.itemData(i).npz == rec2.npz)
    at.capture_combo.setCurrentIndex(idx2)
    qtbot.waitUntil(lambda: at.run_button.isEnabled())
    assert at.table.rowCount() == 0 and at.last_result is None


def test_m1_m3_capture_tab_validation_revert_and_units(qtbot, tmp_path):
    worker = StubWorker()
    applied = []
    worker.apply_settings = applied.append
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), worker)
    qtbot.addWidget(win)
    win.show()
    worker.status_changed.emit(GREEN)
    worker.settings_read.emit({":DDS:FREQ": "1000", ":CHANnel1:SCALe": "2.0", ":TRIGger:MODE": "SLOPe"})
    ct = win.capture_tab

    # M3: slope mode opens dialog on slope_time
    assert ct._trigger_mode == "slope"
    assert TriggerModeDialog(current=ct._trigger_mode).mode_name() == "slope_time"

    # M3: send_trigger_mode accepts units and warns on bad values
    ct.send_trigger_mode("pulse", {"width": "400 us", "level": "2.5 V"})
    assert applied[-1] == {"trigger_mode": {"mode": "pulse", "width": pytest.approx(4e-4), "level": pytest.approx(2.5)}}
    ct.send_trigger_mode("pulse", {"width": "nonsense"})
    assert "Not sent" in ct.settings_state.text()

    # M3: _commit accepts lowercase units
    ct.freq_edit.setText("2 khz")
    ct.freq_edit.editingFinished.emit()
    assert applied[-1] == {"gen": {"freq": pytest.approx(2000.0)}}
    ct.vdiv_edits[1].setText("5 v")
    ct.vdiv_edits[1].editingFinished.emit()
    assert applied[-1] == {"ch1": {"scale": pytest.approx(5.0)}}

    # M1: focused edit reverts on settings_read AND warning shows when settings_failed follows
    ct.freq_edit.setFocus()
    qtbot.wait(20)
    ct.freq_edit.setText("50 MHz")
    ct.freq_edit.editingFinished.emit()
    worker.settings_read.emit({":DDS:FREQ": "1000"})
    worker.settings_failed.emit("frequency 50 MHz out of range")
    assert ct.freq_edit.text() == "1 kHz"
    assert "The change was not applied: frequency 50 MHz out of range" in ct.settings_state.text()


def test_m2_cancel_capture_queued_behind_multiple_non_capture_jobs(qtbot, tmp_path, monkeypatch):
    fake = FakeTransport()
    svc = ScopeService(lambda r, ms: fake, endpoint_dir=tmp_path / "svc", idle_s=30)
    svc.start()
    monkeypatch.setenv("DSO_SERVICE_DIR", str(tmp_path / "svc"))
    entered = threading.Event()
    release = threading.Event()
    real_query = fake.query

    def slow_first(cmd, *a, **k):
        if not entered.is_set():
            entered.set()
            release.wait(5)
        return real_query(cmd, *a, **k)

    fake.query = slow_first
    w = ScopeWorker().start()
    finished = []
    captured = []
    w.capture_finished.connect(lambda ok, msg: finished.append((ok, msg)))
    w.captured.connect(lambda c, s, l: captured.append((c, s, l)))
    try:
        QMetaObject.invokeMethod(w, "read_settings", Qt.QueuedConnection)
        assert entered.wait(5)
        QMetaObject.invokeMethod(w, "read_settings", Qt.QueuedConnection)
        w.request_capture(4000)
        w.cancel()                  # must cancel the queued capture behind BOTH reads
        release.set()
        qtbot.waitUntil(lambda: len(finished) == 1, timeout=10000)
        assert finished == [(False, "cancelled")]
        assert captured == []
    finally:
        release.set()
        w.shutdown()
        svc.stop()


def test_m4_status_bar_amber_during_progress_and_cancelling(qtbot, tmp_path):
    w = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), w)
    qtbot.addWidget(win)
    w.status_changed.emit(GREEN)
    assert win.desk_status.color() == "green"
    w.progress.emit(25, 100)
    assert win.desk_status.color() == "amber" and "25 %" in win.desk_status.text()
    win.capture_tab.cancelling.emit()
    assert win.desk_status.color() == "amber" and win.desk_status.text().startswith("Cancelling")
    w.capture_finished.emit(True, "")
    assert win.desk_status.color() == "green"


def test_m7_track_holder_does_not_reemit_stale_settings_when_locked(qtbot):
    w = ScopeWorker()
    emitted = []
    w.settings_read.connect(emitted.append)
    w._last_settings = {":TIMebase:SCALe": "5e-4"}
    w._last_read = 100.0
    w._others_since = 200.0
    w._view = StatusView("amber", "In use", {"name": "Scope Desk", "pid": w.me_pid, "kind": "gui"},
                         True, None, "share (PID 99)")
    w._track_holder({"name": "Scope Desk", "pid": w.me_pid, "kind": "gui"})
    assert emitted == []


def test_l2_library_rename_updates_sort_role_and_tooltip(qtbot, tmp_path):
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker())
    qtbot.addWidget(win)
    win.library.save_capture(make_capture(), name="Alpha", settings={})
    lt = win.library_tab
    lt.refresh()
    win.lister.wait()
    name_it = lt.captures_table.item(0, NAME_COL)
    name_it.setText("Zebra")
    assert name_it.data(SORT_ROLE) == "zebra"
    assert name_it.toolTip() == "Zebra"
    notes_it = lt.captures_table.item(0, NOTES_COL)
    notes_it.setText("My Note")
    assert notes_it.data(SORT_ROLE) == "my note"
    assert notes_it.toolTip() == "My Note"


def test_l3_analyse_pulses_either_and_midrun_switch(qtbot, tmp_path, monkeypatch):
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"), StubWorker())
    qtbot.addWidget(win)
    win.worker.status_changed.emit(GREEN)
    win.library.save_capture(make_capture(), name="l3", settings={})
    at = win.analyse_tab
    at.refresh()
    win.lister.wait()
    qtbot.waitUntil(lambda: at.run_button.isEnabled())

    # Polarity options: pulses has either, runts does not
    at.select_tool("events")
    at.kind_combo.setCurrentText("pulses")
    assert [at.polarity_combo.itemText(i) for i in range(at.polarity_combo.count())] == [
        "positive", "negative", "either"]
    at.polarity_combo.setCurrentText("either")
    assert at._params("events")["polarity"] == "either"
    at.kind_combo.setCurrentText("runts")
    assert [at.polarity_combo.itemText(i) for i in range(at.polarity_combo.count())] == ["positive", "negative"]

    # Mid-run channel switch does not overwrite CH2's view with CH1's result
    entered = threading.Event()
    release = threading.Event()
    real_run = analyses.run

    def slow_run(*a, **k):
        entered.set()
        release.wait(5)
        return real_run(*a, **k)

    monkeypatch.setattr(analyses, "run", slow_run)
    at.channel_combo.setCurrentIndex(at.channel_combo.findData(1))
    at.select_tool("measurements")
    at.run_button.click()
    assert entered.wait(5)
    at.channel_combo.setCurrentIndex(at.channel_combo.findData(2))
    with qtbot.waitSignal(at.analysed, timeout=5000):
        release.set()
    assert at.table.rowCount() == 0 and at.last_result is None
    # Switching back to CH1 shows the cached result
    at.channel_combo.setCurrentIndex(at.channel_combo.findData(1))
    assert at.table.rowCount() > 0 and at.last_result.channel == 1


def test_l4_waveform_view_limits_vb2(qtbot):
    v = WaveformView()
    qtbot.addWidget(v)
    v.show_capture(make_capture())
    lim1 = v.plot.getPlotItem().vb.state["limits"]["xLimits"]
    lim2 = v.vb2.state["limits"]["xLimits"]
    assert lim2 == lim1 and lim2[0] is not None and lim2[1] is not None


def test_l6_report_histogram_uses_channel_colour(tmp_path):
    lib = Library(tmp_path / "caps")
    rec = lib.save_capture(make_capture(), name="hist", settings={})
    rec = lib.add_analysis(rec, {"tool": "stats", "channel": 2, "params": {"kind": "histogram", "bins": 16}})
    folder = export_report([rec], name="rep",
                           sections={"analyses": True, "histogram_chart": True, "waveform_chart": False},
                           reports_dir=tmp_path / "reps", now=datetime(2026, 11, 22, 12, 0))
    xlsx = folder / "rep.xlsx"
    with zipfile.ZipFile(xlsx) as zf:
        charts = [zf.read(n).decode("utf-8") for n in zf.namelist() if n.startswith("xl/charts/chart")]
    expected_hex = colours.trace(2, False).lstrip("#").upper()
    assert any(expected_hex in xml for xml in charts)
