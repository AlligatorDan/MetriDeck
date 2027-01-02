"""Analyse tab (Qt offscreen)."""
import os

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from datetime import datetime  # noqa: E402

from metrideck.analysis import Event  # noqa: E402
from metrideck.config import DeskConfig  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.waveform import Capture, Trace  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_window import GREEN, StubWorker  # noqa: E402


class Rig:
    def __init__(self, qtbot, tmp_path):
        self.win = MainWindow(DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps"),
                              StubWorker())
        qtbot.addWidget(self.win)
        self.win.worker.status_changed.emit(GREEN)
        self.tab, self.qtbot = self.win.analyse_tab, qtbot

    def save(self, cap=None, name="cap", settings=None):
        return self.win.library.save_capture(cap or make_capture(), name=name, settings=settings or {})

    def select(self, rec):
        """Refresh the picker and pick `rec`; wait for its load to finish."""
        self.tab.refresh()
        self.win.lister.wait()                  # the listing runs in the background
        for i in range(self.tab.capture_combo.count()):
            d = self.tab.capture_combo.itemData(i)
            if d is not None and d.npz == rec.npz:
                self.tab.capture_combo.setCurrentIndex(i)
                break
        self.idle()

    def idle(self):
        self.qtbot.waitUntil(lambda: self.tab.run_button.isEnabled())

    def run(self):
        with self.qtbot.waitSignal(self.tab.analysed):
            self.tab.run_button.click()


@pytest.fixture
def rig(qtbot, tmp_path):
    return Rig(qtbot, tmp_path)


def test_tab_installed(rig):
    assert rig.win.tabs.tabText(rig.win.tabs.indexOf(rig.tab)) == "Analyse"


def test_run_measurements_fills_table(rig):
    rig.select(rig.save())
    rig.tab.select_tool("measurements")
    rig.run()
    t = rig.tab.table
    rows = {t.item(r, 0).text(): t.item(r, 1).text() for r in range(t.rowCount())}
    assert rows["Frequency"] == "1 kHz" and rows["Duty cycle"] == "50 %"
    assert rig.tab.message_label.isHidden()


def test_event_click_zooms(rig):
    rig.select(rig.save())
    rig.tab.select_tool("events")
    rig.tab.kind_combo.setCurrentText("pulses")
    rig.tab.fields["pulses"]["width_gt"].setText("100u")
    rig.run()
    t = rig.tab.table
    assert [t.horizontalHeaderItem(c).text() for c in range(4)] == ["#", "Time", "Width", "Level"]
    assert t.rowCount() > 0
    ev = rig.tab.last_result.events[1]
    t.cellClicked.emit(1, 0)
    x0, x1 = rig.tab.view.plot.viewRange()[0]
    assert x0 == pytest.approx(ev.time - 2 * ev.width)
    assert x1 == pytest.approx(ev.time + 3 * ev.width)


def test_event_click_min_span_ten_samples(rig):
    rig.select(rig.save())
    rig.tab.view.zoom_to(0, 1)
    rig.tab._zoom_event(Event("pulses", 2000, 0.0, 0.0, 0.0))
    x0, x1 = rig.tab.view.plot.viewRange()[0]
    assert x1 - x0 == pytest.approx(10 / 1e6)


def test_cached_events_return_only_after_the_matching_waveform_loads(rig):
    first = rig.save(name="first")
    second = rig.save(make_capture(freq=2000), name="second")
    rig.select(second)
    tab = rig.tab
    tab.select_tool("events")
    tab.kind_combo.setCurrentIndex(tab.kind_combo.findData("pulses"))
    tab.fields["pulses"]["width_gt"].setText("100u")
    rig.run()
    assert tab.table.rowCount() > 0
    tab._select(first)
    rig.idle()
    tab._select(second)
    assert not tab.view.curves
    assert tab.table.rowCount() == 0
    rig.idle()
    assert tab.view.curves
    assert tab.table.rowCount() > 0


def test_unusable_shows_message_not_empty_table(rig):
    flat = Capture({1: Trace(1, np.zeros(2000), 1e6, 1.0, 0.0)}, True, datetime(2026, 11, 18, 10, 0, 0))
    rig.select(rig.save(flat))
    rig.tab.select_tool("stats")
    rig.tab.stat_kind_combo.setCurrentText("periods")
    rig.run()
    assert not rig.tab.message_label.isHidden()
    assert "no usable signal" in rig.tab.message_label.text()
    assert rig.tab.table.rowCount() == 0
    assert len(rig.win.library.list_captures()[0].analyses) == 0      # an error result is not recorded


def test_bad_parameter_shows_message_and_does_not_run(rig):
    rig.select(rig.save())
    rig.tab.select_tool("events")
    rig.tab.kind_combo.setCurrentText("gaps")
    rig.tab.fields["gaps"]["longer_than"].setText("banana")
    rig.tab.run_button.click()
    assert "banana" in rig.tab.message_label.text() and rig.tab.run_button.isEnabled()
    assert rig.tab.last_result is None and rig.win.library.list_captures()[0].analyses == []


def test_run_appends_sidecar_entry(rig):
    rec = rig.save()
    rig.select(rec)
    rig.tab.select_tool("measurements")
    rig.run()
    stored = rig.win.library.list_captures()[0].analyses
    assert len(stored) == 1 and stored[0]["tool"] == "measurements" and stored[0]["channel"] == 1
    assert stored[0]["summary"]["freq"] == pytest.approx(1000, rel=0.01)


def test_sidecar_write_failure_keeps_result(rig):
    rig.select(rig.save())
    rig.tab.library.add_analysis = lambda rec, e: (_ for _ in ()).throw(OSError("read-only"))
    rig.tab.select_tool("measurements")
    rig.run()
    assert "read-only" in rig.win.statusBar().currentMessage()
    assert rig.tab.table.rowCount() > 0


def test_run_disabled_while_in_flight(rig):
    rig.select(rig.save())
    rig.tab.select_tool("measurements")
    rig.tab.run_button.click()
    assert not rig.tab.run_button.isEnabled()
    rig.idle()


def test_spectrum_shows_aux_plot(rig):
    rig.select(rig.save())
    rig.tab.channel_combo.setCurrentIndex(1)
    rig.tab.select_tool("spectrum")
    rig.run()
    assert not rig.tab.aux_plot.isHidden()
    assert rig.tab.table.rowCount() > 0


def test_new_capture_appears_in_picker(rig, qtbot):
    with qtbot.waitSignal(rig.win.capture_tab.capture_saved):
        rig.win.worker.captured.emit(make_capture(), {}, False)
    combo = rig.tab.capture_combo
    assert combo.itemText(0).startswith("Latest saved capture") and combo.currentIndex() == 0   # at once
    rig.win.lister.wait()
    assert combo.itemText(0).startswith("Latest saved capture")
    assert combo.currentData().npz == rig.win.current_record.npz
    assert combo.count() == 2 and combo.itemData(1).npz == rig.win.current_record.npz


def _pick(rig, rec):
    """A user pick: select the row by index and emit `activated`, as a click does."""
    combo = rig.tab.capture_combo
    i = next(i for i in range(combo.count()) if combo.itemData(i) is not None and combo.itemData(i).npz == rec.npz)
    combo.setCurrentIndex(i)
    combo.activated.emit(i)
    rig.idle()


def test_saved_capture_does_not_steal_a_pick(rig, qtbot):
    picked = rig.save(name="picked")
    rig.tab.refresh()
    rig.win.lister.wait()
    _pick(rig, picked)
    for _ in range(2):
        with qtbot.waitSignal(rig.win.capture_tab.capture_saved):
            rig.win.worker.captured.emit(make_capture(), {}, False)
        rig.win.lister.wait()
        rig.idle()
        assert rig.tab.capture_combo.currentData().npz == picked.npz
        assert rig.tab._pinned


def test_saved_capture_followed_when_on_latest(rig, qtbot):
    for _ in range(2):
        with qtbot.waitSignal(rig.win.capture_tab.capture_saved):
            rig.win.worker.captured.emit(make_capture(), {}, False)
        rig.win.lister.wait()
        rig.idle()
    combo = rig.tab.capture_combo
    assert combo.currentIndex() == 0
    assert combo.currentData().npz == rig.win.current_record.npz


def test_pinned_pick_of_the_current_capture_stays_on_its_library_row(rig, qtbot):
    with qtbot.waitSignal(rig.win.capture_tab.capture_saved):
        rig.win.worker.captured.emit(make_capture(), {}, False)
    rig.win.lister.wait()
    rig.idle()
    cur = rig.win.current_record
    combo = rig.tab.capture_combo
    i = next(i for i in range(1, combo.count()) if combo.itemData(i).npz == cur.npz)   # its Library row
    combo.setCurrentIndex(i)
    combo.activated.emit(i)
    rig.idle()
    rig.tab.refresh()
    rig.win.lister.wait()
    rig.idle()
    assert combo.currentIndex() == i and combo.currentData().npz == cur.npz
    assert rig.tab._pinned


def test_deleted_pick_is_dropped_and_the_next_save_is_followed(rig, qtbot):
    picked = rig.save(name="picked")
    rig.tab.refresh()
    rig.win.lister.wait()
    _pick(rig, picked)
    picked.npz.unlink()
    picked.sidecar.unlink()
    rig.win._on_record_deleted(picked)
    rig.win.lister.wait()
    assert not rig.tab._pinned
    with qtbot.waitSignal(rig.win.capture_tab.capture_saved):
        rig.win.worker.captured.emit(make_capture(), {}, False)
    rig.win.lister.wait()
    rig.idle()
    combo = rig.tab.capture_combo
    assert combo.currentIndex() == 0 and combo.currentData().npz == rig.win.current_record.npz


def test_deleted_opened_capture_leaves_analyse(rig, qtbot):
    """A capture opened from outside the Library gets a pinned 'Opened' row. Once it is in the Library
    listing and is deleted, that row goes too: Analyse does not keep showing a capture that is gone."""
    rig.tab.refresh()
    rig.win.lister.wait()                    # the listing has no such capture yet
    opened = rig.save(name="opened")
    rig.tab.show_record(opened)              # not in that listing: it gets an Opened row
    assert any(rig.tab.capture_combo.itemText(i).startswith("Opened") for i in range(rig.tab.capture_combo.count()))
    rig.idle()                               # its load is done, so the file is no longer held open
    rig.tab.refresh()
    rig.win.lister.wait()                    # it now appears in the Library listing
    assert not any(rig.tab.capture_combo.itemText(i).startswith("Opened")
                   for i in range(rig.tab.capture_combo.count()))
    opened.npz.unlink()
    opened.sidecar.unlink()
    rig.win._on_record_deleted(opened)
    rig.win.lister.wait()
    combo = rig.tab.capture_combo
    assert not any(combo.itemText(i).startswith("Opened") for i in range(combo.count()))
    assert combo.currentData() is None or combo.currentData().npz != opened.npz


def test_library_delete_clears_the_opened_row(rig, qtbot, monkeypatch):
    """The Library's own delete (not a hand-called handler) takes the pinned Opened row out of Analyse."""
    from PySide6.QtWidgets import QMessageBox

    from metrideck.records import library as lib_mod
    rig.tab.refresh()
    rig.win.lister.wait()
    opened = rig.save(name="opened")
    rig.tab.show_record(opened)
    rig.idle()
    rig.win.current_record = rig.win.latest_saved = opened       # the window still points at it
    rig.win.library_tab.refresh()
    rig.win.lister.wait()
    monkeypatch.setattr(lib_mod.trash, "to_recycle_bin",
                        lambda paths: [p.unlink() for p in paths if p.exists()])
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a: QMessageBox.StandardButton.Yes))
    rig.win.library_tab.captures_table.selectRow(0)
    rig.win.library_tab.delete_button.click()
    rig.win.lister.wait()
    assert rig.win.current_record is None and rig.win.latest_saved is None      # only the signal clears these
    combo = rig.tab.capture_combo
    assert not any(combo.itemText(i).startswith("Opened") for i in range(combo.count()))
    assert combo.currentData() is None or combo.currentData().npz != opened.npz


def test_latest_label_names_client_and_time():
    from dataclasses import replace
    from datetime import datetime, timezone
    from pathlib import Path

    from metrideck.desk.analyse_tab import _latest_label
    from metrideck.records.library import CaptureRecord

    rec = CaptureRecord(npz=Path("a.npz"), name="Fluke 123 1", notes="", created=datetime(2026, 12, 6, 9, 5, 7),
                        points=1, channels=[1], settings={}, client="Fluke 123")
    assert _latest_label(rec) == "Latest saved capture – Fluke 123 1 (Fluke 123, 09:05:07)"
    rec.client = ""
    assert _latest_label(rec) == "Latest saved capture – Fluke 123 1 (09:05:07)"
    assert _latest_label(None) == "Latest saved capture"


def test_latest_label_time_for_naive_and_aware_and_legacy_dates():
    import re
    from dataclasses import replace
    from datetime import datetime, timezone
    from pathlib import Path

    from metrideck.desk.analyse_tab import _latest_label
    from metrideck.records.library import CaptureRecord

    base = CaptureRecord(npz=Path("a.npz"), name="n", notes="", created=datetime(2026, 12, 6, 9, 5, 7),
                         points=1, channels=[1], settings={}, client="")
    # a naive legacy time is shown as it was saved
    assert _latest_label(replace(base, created=datetime(2026, 12, 6, 9, 5, 7))).endswith("(09:05:07)")
    # an aware one is shown in local time
    aware = datetime(2026, 12, 6, 9, 5, 7, tzinfo=timezone.utc)
    assert _latest_label(replace(base, created=aware)).endswith(f"({aware.astimezone().strftime('%H:%M:%S')})")
    # dates Windows cannot convert to local time still give a label, without raising
    old = datetime(1900, 1, 1, 8, 30, 15)
    assert _latest_label(replace(base, created=old)).endswith("(08:30:15)")
    old_aware = datetime(1900, 1, 1, 8, 30, 15, tzinfo=timezone.utc)
    assert re.search(r"\(\d\d:\d\d:\d\d\)$", _latest_label(replace(base, created=old_aware)))


def test_broken_capture_listed_disabled(rig):
    rec = rig.save()
    rec.npz.write_bytes(b"junk")
    rec.sidecar.unlink()
    rig.tab.refresh()
    rig.win.lister.wait()
    i = next(i for i in range(rig.tab.capture_combo.count()) if rig.tab.capture_combo.itemData(i))
    assert not rig.tab.capture_combo.model().item(i).isEnabled()
    assert rig.tab.capture_combo.itemData(i, 3)          # ToolTipRole: the error text


def test_current_and_library_runs_both_recorded(rig, qtbot):
    with qtbot.waitSignal(rig.win.capture_tab.capture_saved):
        rig.win.worker.captured.emit(make_capture(), {}, False)
    rig.idle()
    rig.tab.select_tool("measurements")
    rig.run()                                           # on "Latest saved capture"
    rig.tab.capture_combo.setCurrentIndex(1)            # the same npz via the library record
    rig.idle()
    rig.tab.select_tool("stats")                        # another run (the same one would replace the first)
    rig.run()
    assert len(rig.win.library.list_captures()[0].analyses) == 2
    assert len(rig.win.current_record.analyses) == 2


def test_result_after_picker_change_saved_to_origin_not_shown(rig):
    a = rig.save(name="a")
    b = rig.save(make_capture(channels=(1,)), name="b")
    rig.select(a)
    rig.tab.select_tool("measurements")
    rig.tab.run_button.click()
    other = next(i for i in range(rig.tab.capture_combo.count())
                 if rig.tab.capture_combo.itemData(i) and rig.tab.capture_combo.itemData(i).npz != a.npz)
    rig.tab.capture_combo.setCurrentIndex(other)
    rig.idle()
    rig.qtbot.waitUntil(lambda: any(r.analyses for r in rig.win.library.list_captures() if r.npz == a.npz))
    assert rig.tab.table.rowCount() == 0 and rig.tab.last_result is None


def test_zoom_uses_srate_of_analysed_channel(rig):
    cap = make_capture()
    cap.traces[2] = Trace(2, cap.traces[2].volts, 2e6, 1.0, 0.0)
    rig.select(rig.save(cap))
    rig.tab.select_tool("events")
    rig.tab.kind_combo.setCurrentText("pulses")
    rig.tab.fields["pulses"]["width_gt"].setText("100u")
    rig.run()
    rig.tab.channel_combo.setCurrentIndex(1)            # changed after the run: must not matter
    rig.tab._zoom_event(Event("pulses", 0, 0.0, 0.0, 0.0))
    x0, x1 = rig.tab.view.plot.viewRange()[0]
    assert x1 - x0 == pytest.approx(10 / 2e6)


def test_stats_level_and_bins_fields(rig):
    rig.select(rig.save())
    rig.tab.select_tool("stats")
    rig.tab.stat_kind_combo.setCurrentText("histogram")
    assert not rig.tab.bins_edit.isHidden() or rig.tab.stats_form.isRowVisible(rig.tab.bins_edit)
    rig.tab.bins_edit.setText("16")
    rig.run()
    assert rig.tab.last_result.params["bins"] == 16 and rig.tab.last_result.summary["bins"] == 16
    rig.tab.stat_kind_combo.setCurrentText("periods")
    assert not rig.tab.stats_form.isRowVisible(rig.tab.bins_edit)
    rig.tab.level_edit.setText("2.5")
    rig.run()
    assert rig.tab.last_result.params == {"kind": "periods", "level": 2.5}


# ---- final review ----------------------------------------------------------------------

def test_run_finishing_during_close_is_recorded(rig, monkeypatch):
    import time
    from metrideck.records import analyses
    rec = rig.save()
    rig.select(rec)
    real = analyses.run

    def slow(*a, **k):
        time.sleep(0.5)
        return real(*a, **k)
    monkeypatch.setattr(analyses, "run", slow)
    rig.tab.select_tool("measurements")
    rig.win.show()
    rig.win.lister.wait()
    rig.tab.run_button.click()
    rig.win.close()                                     # the run is still going: recorded all the same
    stored = rig.win.library.list_captures()[0].analyses
    assert len(stored) == 1 and stored[0]["tool"] == "measurements"


def test_light_theme_colours_spectrum(rig):
    from metrideck.desk import plot
    rig.select(rig.save())
    rig.win.set_theme("light")
    rig.tab.select_tool("spectrum")
    rig.run()
    curve = rig.tab.aux_plot.listDataItems()[0]
    assert curve.opts["pen"].color().name() == plot.CH_COLOURS_LIGHT[1]
    rig.win.set_theme("dark")
    assert curve.opts["pen"].color().name() == plot.CH_COLOURS[1]


def test_rerun_replaces_and_remove_takes_it_out_of_the_capture(rig):
    rig.select(rig.save())
    rig.tab.select_tool("measurements")
    rig.run()
    rig.run()                                           # the same run again: replaced, not added
    assert rig.tab.stored_list.count() == 1
    assert rig.tab.stored_list.item(0).text() == "Measurements, CH1"
    rig.tab.stored_list.setCurrentRow(0)
    rig.tab.remove_button.click()
    assert rig.tab.stored_list.count() == 0
    assert rig.win.library.list_captures()[0].analyses == []


def test_period_statistics_show_seconds(rig):
    rig.select(rig.save())
    rig.tab.select_tool("stats")
    rig.tab.stat_kind_combo.setCurrentText("periods")
    rig.run()
    t = rig.tab.table
    rows = {t.item(r, 0).text(): t.item(r, 1).text() for r in range(t.rowCount())}
    assert rows["Mean"] == "1 ms" and rows["Frequency"] == "1 kHz"


def test_spectrum_table_and_colour_follow_the_channel(rig):
    rig.select(rig.save())
    rig.tab.channel_combo.setCurrentIndex(rig.tab.channel_combo.findData(2))
    rig.tab.select_tool("spectrum")
    rig.run()
    t = rig.tab.table
    assert t.horizontalHeaderItem(3).text() == "Relative to fundamental"
    names = [t.item(r, 0).text() for r in range(t.rowCount())]
    assert names[0] == "Fundamental" and "THD" in names
    thd = t.item(names.index("THD"), 2).text()
    assert thd.endswith(" %")
    pen = rig.tab.aux_plot.listDataItems()[0].opts["pen"]
    assert pen.color().name() == rig.tab._colours[2]


def test_each_tool_tab_shows_only_its_own_result_and_cursors_snap(rig):
    rig.select(rig.save())
    rig.tab.select_tool("measurements")
    rig.run()
    assert rig.tab.table.rowCount() > 0
    rig.tab.select_tool("spectrum")
    assert rig.tab.table.rowCount() == 0 and rig.tab.aux_plot.isHidden()     # no stale measurements
    rig.tab.select_tool("measurements")
    assert rig.tab.table.item(0, 0).text() == "Frequency"                    # its own result is back
    rig.tab.select_tool("events")
    rig.tab.kind_combo.setCurrentText("pulses")
    rig.tab.fields["pulses"]["width_gt"].setText("100u")
    rig.run()
    ev = rig.tab.last_result.events[0]
    rig.tab.table.cellClicked.emit(0, 0)
    a, b = (c.value() for c in rig.tab.view.cursors)
    assert a == pytest.approx(ev.time) and b == pytest.approx(ev.time + ev.width)
    assert isinstance(rig.tab.results_split, type(rig.tab.plot_split))       # both resizable

# ---- colour ------------------------------------------------------------------------------------

def _icon_px(icon):
    from PySide6.QtCore import QSize
    return icon.pixmap(QSize(10, 10)).toImage().pixelColor(5, 5).name()


def test_channel_picker_and_stored_list_have_swatches(rig):
    from metrideck import colours
    rec = rig.save()
    rec = rig.win.library.add_analysis(rec, {"tool": "measurements", "channel": 2, "params": {}})
    rec = rig.win.library.add_analysis(rec, {"tool": "measurements", "params": {}})     # no channel
    rig.select(rec)
    c = rig.tab.channel_combo
    assert [_icon_px(c.itemIcon(i)) for i in range(c.count())] == ["#f2c744", "#3fc1f5"]
    items = [rig.tab.stored_list.item(i) for i in range(rig.tab.stored_list.count())]
    assert _icon_px(items[0].icon()) == "#3fc1f5" and items[1].icon().isNull()
    assert rig.tab.message_label.styleSheet() == colours.style("red", True)
    rig.tab.apply_theme(False)
    assert [_icon_px(c.itemIcon(i)) for i in range(c.count())] == ["#b8860b", "#0077aa"]
    assert _icon_px(rig.tab.stored_list.item(0).icon()) == "#0077aa"
    assert rig.tab.message_label.styleSheet() == colours.style("red", False)


def test_spectrum_frequency_axis_stays_within_the_spectrum(rig):
    import math
    rig.select(rig.save())
    rig.tab.select_tool("spectrum")
    rig.run()
    sp = rig.tab.last_result.spectrum
    lo, hi = math.log10(sp.freq[1]), math.log10(sp.freq[-1])      # the plot's x is log10(Hz)
    plot = rig.tab.aux_plot
    plot.setXRange(lo - 5, hi + 5, padding=0)                       # zoom far out
    x0, x1 = plot.viewRange()[0]
    assert x0 >= lo - 1e-9 and x1 <= hi + 1e-9
    plot.setXRange(lo, lo + (hi - lo) / 10, padding=0)
    plot.getPlotItem().vb.translateBy(x=-(hi - lo))                 # pan below the lowest bin
    assert plot.viewRange()[0][0] >= lo - 1e-9
    plot.getPlotItem().vb.translateBy(x=10 * (hi - lo))             # and above the highest
    assert plot.viewRange()[0][1] <= hi + 1e-9


def test_histogram_after_spectrum_is_not_held_to_its_limits(rig):
    rig.select(rig.save())
    rig.tab.select_tool("spectrum")
    rig.run()
    rig.tab.select_tool("stats")
    rig.tab.stat_kind_combo.setCurrentText("histogram")
    rig.run()
    limits = rig.tab.aux_plot.getPlotItem().vb.state["limits"]      # volts now, not the spectrum's log10(Hz)
    lo, hi = limits["xLimits"]                                      # None or pyqtgraph's +-1e307: no limit
    assert (lo is None or lo < -1e300) and (hi is None or hi > 1e300) and limits["xRange"][1] is None


def test_readable_kinds_and_thd_help(rig):
    from PySide6.QtWidgets import QLabel
    tab = rig.tab
    assert tab.kind_combo.itemText(tab.kind_combo.findData("period_outliers")) == "period outliers"
    assert tab.stat_kind_combo.itemText(tab.stat_kind_combo.findData("widths")) == "pulse widths"
    tab.kind_combo.setCurrentIndex(tab.kind_combo.findData("period_outliers"))
    assert tab._params("events")["kind"] == "period_outliers"
    assert any("strongest spectral peak" in label.text() for label in tab.tool_tabs.widget(3).findChildren(QLabel))


def test_selection_clears_events_during_run(rig):
    rig.select(rig.save())
    rig.tab.select_tool("events")
    rig.tab.fields["pulses"]["width_gt"].setText("100u")
    rig.run()
    assert rig.tab._events
    task = type("Pending", (), {"kind": "run"})()
    rig.tab._tasks.add(task)
    try:
        rig.tab.channel_combo.setCurrentIndex(1)
        assert not rig.tab._events and rig.tab.table.rowCount() == 0
    finally:
        rig.tab._tasks.remove(task)


# ---- units, A/B labels and envelopes ---------------------------------------------------------------

METER_SETTINGS = {"Instrument": "Fluke 123", "Channel 1 label": "A", "Channel 2 label": "B"}


def _bench_capture():
    """The bench: input A in volts, input B in amperes (vdiv 0 and a sample resolution, as a Fluke trace)."""
    cap = make_capture()
    for ch in (1, 2):
        unit = "V" if ch == 1 else "A"
        cap.traces[ch] = Trace(ch, cap.traces[ch].volts, 1e6, 0.0, 0.0, sample_resolution=0.001, unit=unit)
    return cap


def _envelope_capture():
    n = 2000
    lo, hi = np.full(n, -1.0), np.full(n, 1.0)
    return Capture({1: Trace(1, (lo + hi) / 2, 1e6, 0.0, 0.0, sample_resolution=0.001, unit="A",
                             envelope=(lo, hi))}, True, datetime(2026, 11, 18, 10, 0, 0))


def test_analyse_mixed_units(rig):
    """A in volts, B in amperes: the picker, the fields and the results follow the channel's own unit."""
    rec = rig.save(_bench_capture(), name="bench", settings=METER_SETTINGS)
    rig.select(rec)
    tab, combo = rig.tab, rig.tab.channel_combo
    assert [combo.itemText(i) for i in range(combo.count())] == ["A", "B"]
    assert tab.view.plot.getAxis("left").labelText.startswith("A (V)")
    assert tab.view.plot.getAxis("right").labelText.startswith("B (A)")

    tab.select_tool("events")
    tab.kind_combo.setCurrentIndex(tab.kind_combo.findData("outside"))
    assert tab.fields["outside"]["lo"].placeholderText().startswith("V")
    assert "V" not in tab.field_caps[("outside", "lo")].text()        # today's label for a volts channel
    combo.setCurrentIndex(combo.findData(2))
    assert tab.fields["outside"]["lo"].placeholderText().startswith("A")
    assert tab.field_caps[("outside", "lo")].text() == "Below (A) *"
    tab.fields["outside"]["lo"].setText("0.2")
    tab.fields["outside"]["hi"].setText("900m")
    p = tab._params("events")
    assert p["kind"] == "outside" and p["lo"] == pytest.approx(0.2) and p["hi"] == pytest.approx(0.9)

    tab.select_tool("measurements")
    rig.run()
    rows = {tab.table.item(r, 0).text(): tab.table.item(r, 1).text() for r in range(tab.table.rowCount())}
    assert rows["Peak-to-peak"] == "2 A" and rows["Maximum"] == "1 A"
    combo.setCurrentIndex(combo.findData(1))                          # back to the volts input
    rig.run()
    rows = {tab.table.item(r, 0).text(): tab.table.item(r, 1).text() for r in range(tab.table.rowCount())}
    assert rows["Peak-to-peak"] == "5 V" and rows["Maximum"] == "5 V"

    tab.select_tool("stats")
    tab.stat_kind_combo.setCurrentText("histogram")
    combo.setCurrentIndex(combo.findData(2))
    rig.run()
    assert tab.aux_plot.getAxis("bottom").labelText == "Amps (A)"
    combo.setCurrentIndex(combo.findData(1))
    rig.run()
    assert tab.aux_plot.getAxis("bottom").labelText == "Voltage (V)"   # A1: the scope keeps today's axis


def test_analyse_disables_dbv_for_amp_trace(rig):
    from metrideck.desk.analyse_tab import TAB_TOOLS
    rec = rig.save(_bench_capture(), name="bench", settings=METER_SETTINGS)
    rig.select(rec)
    bar = rig.tab.tool_tabs.tabBar()
    spectrum = TAB_TOOLS.index("spectrum")
    assert bar.isTabEnabled(spectrum) and bar.tabToolTip(spectrum) == ""
    rig.tab.channel_combo.setCurrentIndex(rig.tab.channel_combo.findData(2))          # B: amperes
    assert not bar.isTabEnabled(spectrum)
    assert "volt" in bar.tabToolTip(spectrum).lower() and "A" in bar.tabToolTip(spectrum)
    rig.tab.select_tool("spectrum")                        # a keyboard/programmatic switch is refused too
    rig.tab.run_button.click()
    assert not rig.tab.message_label.isHidden()
    assert "volt" in rig.tab.message_label.text().lower()
    assert rig.tab.last_result is None
    rig.tab.channel_combo.setCurrentIndex(rig.tab.channel_combo.findData(1))
    assert bar.isTabEnabled(spectrum)


def test_analyse_notes_envelope_midpoint(rig):
    rec = rig.save(_envelope_capture(), name="env", settings=METER_SETTINGS)
    rig.select(rec)
    assert not rig.tab.envelope_note.isHidden()
    assert "computed on the envelope midpoint" in rig.tab.envelope_note.text()
    plain = rig.save(make_capture(), name="plain")
    rig.select(plain)
    assert rig.tab.envelope_note.isHidden()


def test_analyse_level_parsed_in_trace_unit(rig):
    rec = rig.save(_bench_capture(), name="bench", settings=METER_SETTINGS)
    rig.select(rec)
    tab = rig.tab
    tab.channel_combo.setCurrentIndex(tab.channel_combo.findData(2))          # B: amperes
    tab.select_tool("stats")
    tab.stat_kind_combo.setCurrentText("periods")
    tab.level_edit.setText("2 A")
    assert tab._params("stats") == {"kind": "periods", "level": pytest.approx(2.0)}
    tab.level_edit.setText("500m")
    assert tab._params("stats")["level"] == pytest.approx(0.5)
    tab.level_edit.setText("2 V")                       # volts on an amperes channel: refused
    with pytest.raises(ValueError):
        tab._params("stats")
    tab.run_button.click()
    assert "2V" in tab.message_label.text() and tab.last_result is None
    tab.channel_combo.setCurrentIndex(tab.channel_combo.findData(1))          # A: volts again
    tab.level_edit.setText("2 V")
    assert tab._params("stats") == {"kind": "periods", "level": pytest.approx(2.0)}


def test_analyse_saved_fluke_record_uses_scope_view_scale(rig):
    t = np.arange(500) / 1e6
    cap = Capture({
        1: Trace(1, 0.2 + 0.1 * np.sin(2 * np.pi * 1e3 * t), 1e6, 0.0, -0.3,
                 sample_resolution=1e-3, unit="V"),
    }, True)
    settings = {**METER_SETTINGS, ":CHANnel1:SCALe": "0.5", ":CHANnel1:COUPling": "DC"}
    rec = rig.save(cap, name="Fluke 123 A", settings=settings)
    rig.select(rec)
    lo, hi = rig.tab.view.plot.getPlotItem().vb.viewRange()[1]
    assert -2.2 <= lo <= -1.95 and 1.95 <= hi <= 2.2
    assert rig.tab.view.plot.getAxis("left").labelText.startswith("A (V)")


def test_analyse_saved_fluke_record_uses_scope_view_position(rig):
    t = np.arange(500) / 1e6
    cap = Capture({
        1: Trace(1, 0.2 + 0.1 * np.sin(2 * np.pi * 1e3 * t), 1e6, 0.0, 0.0,
                 sample_resolution=1e-3, unit="V"),
        2: Trace(2, 0.5 + 0.2 * np.cos(2 * np.pi * 1e3 * t), 1e6, 0.0, 0.0,
                 sample_resolution=1e-3, unit="V"),
    }, True)
    settings = {
        **METER_SETTINGS,
        ":CHANnel1:SCALe": "0.2", ":CHANnel1:POSition": "-3", ":CHANnel1:COUPling": "DC",
        ":CHANnel2:SCALe": "2", ":CHANnel2:POSition": "1", ":CHANnel2:COUPling": "DC",
    }
    rec = rig.save(cap, name="Fluke 123 A+B pos", settings=settings)
    rig.select(rec)
    left_lo, left_hi = rig.tab.view.plot.getPlotItem().vb.viewRange()[1]
    right_lo, right_hi = rig.tab.view.vb2.viewRange()[1]
    assert -0.25 <= left_lo <= -0.19 and 1.39 <= left_hi <= 1.45
    assert -10.4 <= right_lo <= -9.9 and 5.9 <= right_hi <= 6.4


def test_stored_analysis_with_non_numeric_channel_does_not_crash(rig):
    import json

    rec = rig.save()
    rec = rig.win.library.add_analysis(rec, {"tool": "measurements", "channel": 1, "params": {}})
    raw = json.loads(rec.sidecar.read_text("utf-8"))
    raw["analyses"] = [
        {"tool": "measurements", "channel": "x", "params": {}},
        {"tool": "events", "channel": [], "params": {"kind": "pulses", "width_gt": 1e-4}},
        {"tool": "measurements", "channel": True, "params": {}},
    ] + raw["analyses"]
    rec.sidecar.write_text(json.dumps(raw), "utf-8")

    rig.select(rig.win.library.list_captures()[0])
    assert rig.tab.stored_list.count() == 4
    items = [rig.tab.stored_list.item(i).text() for i in range(rig.tab.stored_list.count())]
    assert any("CH1" in text for text in items)


def test_stored_analysis_with_a_numeric_string_channel_gets_the_channel_label(rig):
    """N9: a saved `"channel": "1"` (a form the old analysis runner accepted with `int()`) must normalize
    to 1, so it gets the capture's channel label and the channel's units exactly like the int form.
    Booleans, lists and non-numeric strings stay unlabelled fallbacks."""
    import json

    cap = make_capture()
    cap.traces[1] = Trace(1, cap.traces[1].volts, 1e6, 1.0, 0.0, unit="A")
    rec = rig.save(cap=cap, name="labelled", settings={"Channel 1 label": "Loop"})
    rec = rig.win.library.add_analysis(rec, {"tool": "stats", "channel": 1, "params": {"kind": "periods", "level": 0.5}})
    raw = json.loads(rec.sidecar.read_text("utf-8"))
    raw["analyses"] = [
        {"tool": "stats", "channel": "1", "params": {"kind": "periods", "level": 0.5}},
        {"tool": "measurements", "channel": "x", "params": {}},
        {"tool": "measurements", "channel": True, "params": {}},
        {"tool": "measurements", "channel": [], "params": {}},
    ] + raw["analyses"]
    rec.sidecar.write_text(json.dumps(raw), encoding="utf-8")

    rig.select(rig.win.library.list_captures()[0])
    items = [rig.tab.stored_list.item(i).text() for i in range(rig.tab.stored_list.count())]
    # the int and the numeric string both carry the capture's label and the ampere unit
    assert sum(1 for text in items if text == "Statistics – periods, Loop (level 500 mA)") == 2, items
    assert any("CHx" in text for text in items)
    assert any("CHTrue" in text for text in items)
    assert any("CH[]" in text for text in items)


# ---- math channels ---------------------------------------------------------------------------------
M1_MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
M1_SUB = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}
M1_ADD = {"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}


def _save_math(rig, math, name="mathcap"):
    return rig.win.library.save_capture(make_capture(), name=name, settings={}, math=math)


def _picker(rig):
    return [rig.tab.channel_combo.itemData(i) for i in range(rig.tab.channel_combo.count())]


def _pick_channel(rig, ch):
    rig.tab.channel_combo.setCurrentIndex(_picker(rig).index(ch))


def test_analyse_shows_record_math(rig):
    rig.select(_save_math(rig, [M1_MUL]))
    assert _picker(rig) == [1, 2, "M1"]
    assert "M1" in rig.tab.channel_combo.itemText(2)
    assert "M1" in rig.tab.view.math_traces()
    assert [d["id"] for d in rig.tab.view.math()] == ["M1"]


def test_record_without_math(rig):
    rig.select(rig.save())
    assert _picker(rig) == [1, 2]
    assert rig.tab.view.math() == [] and rig.tab.view.math_traces() == {}


def test_math_does_not_leak_to_the_next_capture(rig):
    with_math = _save_math(rig, [M1_MUL])
    plain = rig.save(name="plain")
    rig.select(with_math)
    rig.select(plain)
    assert _picker(rig) == [1, 2] and rig.tab.view.math() == []


def test_spectrum_on_math_channel(rig):
    rec = _save_math(rig, [M1_SUB])
    rig.select(rec)
    rig.tab.select_tool("spectrum")
    assert rig.tab.tool_tabs.tabBar().isTabEnabled(3)
    _pick_channel(rig, "M1")
    assert rig.tab.tool_tabs.tabBar().isTabEnabled(3)
    rig.run()
    assert rig.tab.last_result.spectrum is not None and rig.tab.last_result.channel == "M1"
    from metrideck.records.library import reload
    entries = reload(rec).analyses
    assert [(e["tool"], e["channel"]) for e in entries] == [("spectrum", "M1")]
    assert entries[0]["math"] == M1_SUB and entries[0]["math_inputs"] == []
    assert "M1" in rig.tab.stored_list.item(0).text()


def test_edit_math_in_analyse_writes_sidecar_only(rig):
    from metrideck.records.library import reload
    rec = _save_math(rig, [M1_MUL])
    rig.select(rec)
    rig.tab.select_tool("measurements")
    _pick_channel(rig, "M1")
    rig.run()
    before = reload(rec).analyses[0]["summary"]
    device_math = rig.win.device_math
    cfg_before = (dict(device_math._config.math), device_math._config.path.exists())
    rig.tab.view.edit_math([M1_ADD])
    fresh = reload(rec)
    assert fresh.math == [M1_ADD]
    assert len(fresh.analyses) == 1 and fresh.analyses[0]["math"] == M1_ADD
    assert fresh.analyses[0]["summary"] != before
    assert (dict(device_math._config.math), device_math._config.path.exists()) == cfg_before
    assert rig.tab.stored_list.count() == 1
    assert _picker(rig) == [1, 2, "M1"]


def test_removing_math_asks_and_no_restores(rig):
    from metrideck.records.library import reload
    rec = _save_math(rig, [M1_MUL])
    rig.select(rec)
    _pick_channel(rig, "M1")
    rig.run()
    asked = []
    rig.tab.confirm = lambda text: asked.append(text) or False
    rig.tab.view.edit_math([])
    assert len(asked) == 1 and "M1" in asked[0] and "1 stored" in asked[0]
    assert reload(rec).math == [M1_MUL] and len(reload(rec).analyses) == 1
    assert rig.tab.view.math() == [M1_MUL]
    rig.tab.confirm = lambda text: True
    rig.tab.view.edit_math([])
    fresh = reload(rec)
    assert fresh.math == [] and fresh.analyses == []
    assert _picker(rig) == [1, 2] and rig.tab.stored_list.count() == 0


class _Hold:
    """Occupies the tab's one worker thread, so a run clicked now waits until `release()`."""

    def __init__(self, tab):
        import threading
        from PySide6.QtCore import QRunnable
        self.go = threading.Event()
        go = self.go

        class _Block(QRunnable):
            def run(self):
                go.wait(10)
        self._block = _Block()
        tab._pool.start(self._block)

    def release(self):
        self.go.set()


@pytest.mark.parametrize("new", [[M1_ADD], []], ids=["edit", "removal"])
def test_late_run_does_not_undo_a_math_edit(rig, new):
    from metrideck.records.library import reload
    rec = _save_math(rig, [M1_MUL])
    rig.select(rec)
    rig.tab.select_tool("measurements")
    _pick_channel(rig, "M1")
    rig.run()                                        # an analysis on M1 is already stored
    rig.tab.select_tool("stats")
    hold = _Hold(rig.tab)
    rig.tab.run_button.click()                       # queued behind the hold, with the old definition
    rig.tab.confirm = lambda text: True
    rig.tab.view.edit_math(new)
    after_edit = (rec.sidecar.read_bytes(), rec.sidecar.stat().st_mtime_ns)
    hold.release()
    rig.qtbot.waitUntil(lambda: not rig.tab._tasks)
    assert (rec.sidecar.read_bytes(), rec.sidecar.stat().st_mtime_ns) == after_edit   # nothing rewritten
    fresh = reload(rec)
    assert fresh.math == new
    assert [e["tool"] for e in fresh.analyses] == (["measurements"] if new else [])
    if new:
        assert fresh.analyses[0]["math"] == M1_ADD
    assert rig.tab.stored_list.count() == len(fresh.analyses)
    assert rig.tab.last_result is None or rig.tab.last_result.tool != "stats"


def test_late_input_analysis_does_not_reject_an_open_math_edit(rig, monkeypatch):
    from metrideck.records.library import reload

    rec = _save_math(rig, [M1_MUL])
    rig.select(rec)
    rig.tab.select_tool("measurements")
    _pick_channel(rig, 1)
    bar = rig.tab.view.math_bar
    opened = []
    real_make = bar.make_editor

    def make_editor(*args, **kwargs):
        editor = real_make(*args, **kwargs)
        opened.append(editor)
        return editor

    monkeypatch.setattr(bar, "make_editor", make_editor)
    hold = _Hold(rig.tab)
    try:
        rig.tab.run_button.click()
        rig.tab.view.edit_math([M1_ADD])
        assert rig.win.lister.wait()
        bar.chips["M1"].menu_button.click()
        editor = opened[0]
        editor.function_combo.setCurrentIndex(editor.function_combo.findData("sub"))
    finally:
        hold.release()
    rig.qtbot.waitUntil(lambda: not rig.tab._tasks)
    before = reload(rec)
    assert before.math == [M1_ADD]
    assert [(e["tool"], e["channel"]) for e in before.analyses] == [("measurements", 1)]

    editor.accept()
    after = reload(rec)
    assert after.math == [M1_SUB], rig.tab.message_label.text()
    assert after.analyses == before.analyses


def test_stale_worker_failure_shows_no_error(rig, monkeypatch):
    rec = _save_math(rig, [M1_MUL])
    rig.select(rec)
    rig.tab.select_tool("measurements")
    _pick_channel(rig, "M1")
    monkeypatch.setattr("metrideck.desk.analyse_tab.analyses.run",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("worker blew up")))
    hold = _Hold(rig.tab)
    rig.tab.run_button.click()
    rig.tab.view.edit_math([M1_ADD])
    hold.release()
    rig.qtbot.waitUntil(lambda: not rig.tab._tasks)
    assert rig.tab.message_label.isHidden()


def test_editor_rollover_to_new_capture_drops_edit(rig):
    from metrideck.records.library import reload

    rec_a = _save_math(rig, [M1_MUL], name="A")
    rig.select(rec_a)
    opened = []
    real_make = rig.tab.view.math_bar.make_editor

    def capture_editor(*a, **kw):
        ed = real_make(*a, **kw)
        opened.append(ed)
        return ed

    rig.tab.view.math_bar.make_editor = capture_editor
    rig.tab.view.math_bar.chips["M1"].menu_button.click()
    ed = opened[0]

    # Capture B finishes saving while A's editor is open
    rec_b = _save_math(rig, [], name="B")
    rig.win.latest_saved = rec_b
    rig.tab.on_capture_saved(rec_b)
    rig.qtbot.waitUntil(lambda: rig.tab._cap is not None and rig.tab._rec.npz == rec_b.npz)

    ed.accept()
    assert reload(rec_b).math == []
    assert reload(rec_a).math == [M1_MUL]
    assert "changed while the math editor was open" in rig.tab.message_label.text()


def test_no_during_rollover_keeps_the_new_capture_math(rig):
    """The removal prompt is answered No while capture B rolls over: B's math stays, A's is not restored
    into the view that now shows B."""
    from metrideck.records.library import reload

    rec_a = _save_math(rig, [M1_MUL], name="A")
    rig.select(rec_a)
    rig.tab.select_tool("measurements")
    _pick_channel(rig, "M1")
    rig.run()                                              # an analysis is stored on M1: the removal asks
    rec_b = _save_math(rig, [M1_ADD], name="B")            # a different math than A's
    asked = []

    def rollover(text):
        asked.append(text)
        rig.win.latest_saved = rec_b                       # B is saved while the prompt is open...
        rig.tab.on_capture_saved(rec_b)                    # ...and rolls over the shown capture
        rig.qtbot.waitUntil(lambda: rig.tab._rec is not None and rig.tab._rec.npz == rec_b.npz
                           and rig.tab._cap is not None)   # B's load has finished
        return False

    rig.tab.confirm = rollover
    rig.tab.view.edit_math([])
    assert len(asked) == 1
    assert rig.tab.view.math() == [M1_ADD]                 # B's math stays: A's was not restored into it
    assert reload(rec_a).math == [M1_MUL] and len(reload(rec_a).analyses) == 1
    assert reload(rec_b).math == [M1_ADD]


def test_analyse_edit_survives_a_pending_save(rig, qtbot):
    """math F1: a pending save reports the record as it read it, before a rewrite. An Analyse edit
    that rewrote the sidecar while the save was pending must survive: the report must not make
    Analyse prefer the pre-rewrite record, or the next Analyse edit reverts it."""
    from metrideck.records.library import reload

    M2_ADD = {"id": "M2", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}

    # 1. A capture save is pending: its files are on disk, but its report - `capture_saved` with the
    #    record the save read (no math) - has not run yet.
    rec = _save_math(rig, [], name="pending")
    rig.select(rec)

    # 2. While the save is pending, the user adds a math channel in Analyse: the sidecar is rewritten.
    rig.tab.view.edit_math([M1_ADD])
    assert [d["id"] for d in reload(rec).math] == ["M1"]

    # 3. The save completes and reports the record as it was before the rewrite, through the real signal.
    rig.win.capture_tab.capture_saved.emit(rec)
    rig.win.lister.wait()
    rig.idle()

    # 4. The user makes a second Analyse edit: M2, added to what the view shows.
    rig.tab.view.edit_math(rig.tab.view.math() + [M2_ADD])
    assert [d["id"] for d in reload(rec).math] == ["M1", "M2"]


def test_analyse_add_is_refused_when_the_first_row_is_stale_after_a_failed_reread(rig, qtbot, monkeypatch):
    """C1 (review fix 2/3, re-review reproduction): M1 is present in the fresh Library listing but
    absent from the editable first row - a one-shot failure during the stale first row's re-read.
    The stale cache is never shown or edited from: the listing's verified record takes row 0, and
    the M2 add made from it keeps M1 (review I1: the row must not be the stale cache)."""
    import threading
    from dataclasses import replace
    from pathlib import Path

    from metrideck.records.library import reload

    M2_ADD = {"id": "M2", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    rec = _save_math(rig, [], name="stale")
    rig.select(rec)
    rig.tab.view.edit_math([M1_ADD])                     # M1 on disk; the sidecar advanced behind every cache
    assert [d["id"] for d in reload(rec).math] == ["M1"]
    rig.win.lister.wait()                               # no listing may race the one-shot
    stale = replace(rec, math=[], analyses=list(rec.analyses))   # a cache that predates the rewrite
    rig.win.latest_saved = stale

    real, failed = Path.read_bytes, []

    def flaky(self):
        # one shot, on the GUI thread only: the stale first row's re-read fails while the background
        # listing still reads the fresh sidecar - M1 in the listing, absent from the editable row
        if (self == rec.sidecar and not failed
                and threading.current_thread() is threading.main_thread()):
            failed.append(1)
            raise PermissionError("locked")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    rig.win.lister.refresh()                             # the listing delivers; its rebuild re-reads the row
    rig.win.lister.wait()
    assert failed == [1]
    rig.idle()
    row0 = rig.tab.capture_combo.itemData(0)             # the verified listing record, never the stale cache
    assert row0 is not None and row0.npz == rec.npz
    assert [d["id"] for d in row0.math] == ["M1"]
    assert rig.tab.capture_combo.model().item(0).isEnabled()
    assert [d["id"] for d in rig.tab.view.math()] == ["M1"]
    rig.tab.view.edit_math(rig.tab.view.math() + [M2_ADD])   # the add is made from verified math
    assert [d["id"] for d in reload(rec).math] == ["M1", "M2"]   # M1 was never lost, M2 lands
    assert rig.tab.message_label.isHidden()                  # no refusal happened: nothing to report


def test_analyse_shows_a_disabled_row_when_the_stale_cache_cannot_be_verified(rig, qtbot, monkeypatch):
    """Review I1 (fix round 3): with the listing unable to verify the capture either, the first row
    is shown disabled ("couldn't read - retrying"), never as an editable row of stale content."""
    import threading
    from dataclasses import replace
    from pathlib import Path

    from metrideck.records.library import reload

    rec = _save_math(rig, [], name="unlisted")
    rig.select(rec)
    rig.tab.view.edit_math([M1_ADD])
    assert [d["id"] for d in reload(rec).math] == ["M1"]
    rig.win.lister.wait()
    stale = replace(rec, math=[], analyses=list(rec.analyses))
    rig.win.latest_saved = stale
    monkeypatch.setattr(rig.win.library, "list_captures", lambda: [])   # the listing verifies nothing

    real, failed = Path.read_bytes, []

    def flaky(self):
        if (self == rec.sidecar and not failed
                and threading.current_thread() is threading.main_thread()):
            failed.append(1)
            raise PermissionError("locked")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    rig.win.lister.refresh()
    rig.win.lister.wait()
    assert failed == [1]
    row0 = rig.tab.capture_combo.itemData(0)
    assert row0 is not None and row0.npz == rec.npz
    assert row0.error == "couldn't read - retrying"       # the row says why it is disabled
    assert not rig.tab.capture_combo.model().item(0).isEnabled()      # disabled: not editable
    assert rig.tab.capture_combo.itemData(0, 3) == row0.error         # ToolTipRole: the same text
    assert rig.tab.view.math() == []                      # no stale math shown as if it came from disk


def test_analyse_disables_unverified_library_row_and_recovers(rig, monkeypatch):
    from pathlib import Path

    rec = _save_math(rig, [], name="locked")
    rig.select(rec)
    rig.win.latest_saved = rec
    rig.win.library.set_math(rig.win.library.open_external(rec.npz), [M1_ADD])
    combo = rig.tab.capture_combo
    read_bytes = Path.read_bytes
    failures = iter(("Library listing", "cached latest"))
    failed = []

    def fail_each_read_once(path):
        if path == rec.sidecar and (source := next(failures, None)) is not None:
            failed.append(source)
            raise PermissionError("locked")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", fail_each_read_once)
    monkeypatch.setattr("metrideck.records.library.READ_TRIES", 1)     # the listing cannot read it, however often it tries
    rig.tab._rebuild(rig.win.library.list_captures())
    assert failed == ["Library listing", "cached latest"]
    assert [combo.itemData(i).npz for i in range(combo.count())] == [rec.npz, rec.npz]
    assert not combo.model().item(1).isEnabled()
    assert combo.itemData(1, 3) == "couldn't read - retrying"
    assert combo.currentIndex() == -1
    assert rig.tab._rec is None
    assert not rig.tab.view._math_editable

    rig.tab._rebuild(rig.win.library.list_captures())
    rig.idle()
    assert rig.tab.view.math() == [M1_ADD]
    assert rig.tab.view._math_editable


def test_analyse_disables_latest_when_listing_read_fails_without_stamp_change(rig, monkeypatch):
    from pathlib import Path

    rec = _save_math(rig, [M1_ADD], name="locked")
    rig.win.latest_saved = rec
    rig.select(rec)
    combo = rig.tab.capture_combo
    assert combo.currentIndex() == 0
    assert rig.tab.view._math_editable
    before = rec.sidecar.stat()
    real_read = Path.read_bytes
    failed = []

    def fail_once(path):
        if path == rec.sidecar and not failed:
            failed.append(path)
            raise PermissionError("locked")
        return real_read(path)

    monkeypatch.setattr(Path, "read_bytes", fail_once)
    monkeypatch.setattr("metrideck.records.library.READ_TRIES", 1)     # the listing cannot read it, however often it tries
    rig.win.lister.refresh()
    assert rig.win.lister.wait()
    after = rec.sidecar.stat()
    assert (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)
    assert failed == [rec.sidecar]
    assert not combo.model().item(0).isEnabled()
    assert not combo.model().item(1).isEnabled()
    assert not rig.tab.view._math_editable

    rig.win.lister.refresh()
    assert rig.win.lister.wait()
    rig.idle()
    assert combo.currentIndex() == 0
    assert rig.tab.view._math_editable
    assert rig.tab.view.math() == [M1_ADD]


def test_analyse_save_handler_skips_disabled_latest(rig, monkeypatch):
    from pathlib import Path

    previous = rig.save(name="previous")
    rig.select(previous)
    latest = _save_math(rig, [M1_ADD], name="latest")
    rig.win.latest_saved = latest
    rig.win.library.set_math(rig.win.library.open_external(latest.npz), [])
    read_bytes = Path.read_bytes
    failed = []

    def fail_latest_once(path):
        if path == latest.sidecar and not failed:
            failed.append(path)
            raise PermissionError("locked")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", fail_latest_once)
    rig.tab.on_capture_saved(latest)
    combo = rig.tab.capture_combo
    assert failed == [latest.sidecar]
    assert combo.itemData(0).npz == latest.npz
    assert not combo.model().item(0).isEnabled()
    assert combo.currentData().npz == previous.npz
    assert rig.tab._rec.npz == previous.npz
    assert rig.tab.view.math() == []

    combo.setCurrentIndex(0)  # Qt also allows callers to set a disabled index directly.
    assert combo.currentIndex() == -1
    assert rig.tab._rec is None
    assert not rig.tab.view._math_editable
    rig.win.lister.wait()


@pytest.mark.parametrize("recover", [False, True], ids=["read-only", "same-content-recovery"])
def test_analyse_conflict_reload_failure_keeps_the_view_read_only(rig, monkeypatch, recover):
    """Review New-A: the conflict handler's re-read goes through the verified path. When it fails
    too, nothing is claimed to be the disk's math and no bare record is installed: the view keeps
    its last verified math, stays read-only, and says the capture could not be re-read."""
    from pathlib import Path

    from metrideck.records.library import reload

    rec = _save_math(rig, [M1_ADD], name="conflict")     # M1 on disk from the start
    rig.select(rec)
    assert [d["id"] for d in rig.tab.view.math()] == ["M1"]
    other = [{"id": "M2", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}]
    rig.win.library.set_math(rec, other)                 # the disk advances behind the shown math
    assert [d["id"] for d in reload(rec).math] == ["M2"]

    real, reads = Path.read_bytes, []

    def fail_second(self):
        if self == rec.sidecar:
            reads.append(1)
            if len(reads) == 2:                         # read 1: the CAS check; read 2: the conflict reload
                raise PermissionError("locked")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", fail_second)
    m2 = {"id": "M3", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    rig.tab.view.edit_math(rig.tab.view.math() + [m2])  # edited from [M1]: the disk holds [M2] -> conflict
    assert len(reads) == 2                              # the conflict reload's re-read was the failed one
    assert [d["id"] for d in reload(rec).math] == ["M2"]   # nothing was written over the disk
    assert rig.tab.view._math_editable is False         # read-only: no editing until a re-read succeeds
    assert [d["id"] for d in rig.tab.view.math()] == ["M1"]   # the last verified math, never empty-as-disk
    assert not rig.tab.message_label.isHidden()
    assert "Couldn't re-read" in rig.tab.message_label.text()

    if recover:
        rig.win.library.set_math(rec, [M1_ADD])
        rig.tab._rebuild(rig.win.library.list_captures())
        assert rig.tab.view.math() == [M1_ADD]
        assert rig.tab.view._math_editable
        rig.tab.view.edit_math([M1_ADD, m2])
        assert reload(rec).math == [M1_ADD, m2]


def test_analyse_rereads_the_first_row_when_the_sidecar_is_newer_than_the_cache(rig):
    """I1 (review fix 1): Analyse does not adopt the cached first row without checking it is
    fresh: a sidecar rewritten behind the cache is re-read before the row is shown."""
    from dataclasses import replace

    from metrideck.records.library import reload

    rec = _save_math(rig, [], name="cache")
    cached = replace(rec, math=list(rec.math), analyses=list(rec.analyses))   # the save's own record
    rig.win.latest_saved = cached                          # cached before the sidecar advanced
    rig.win.library.set_math(rec, [M1_ADD])                # the sidecar advances behind the cache
    assert reload(rec).math == [M1_ADD]
    rig.tab.refresh()
    rig.win.lister.wait()
    rig.idle()
    row0 = rig.tab.capture_combo.itemData(0)
    assert row0 is not None and row0.math == [M1_ADD]      # the row was re-read, not the stale cache
    assert [d["id"] for d in rig.tab.view.math()] == ["M1"]


def test_a_bare_capture_in_the_library_is_enabled_in_analyse(rig, qtbot):
    """Final review I1: a valid .npz with no sidecar (a Capture all save whose metadata write
    warned) is usable in Analyse: enabled after a rebuild, and stays selected when picked -
    never "couldn't read - retrying", never displaced by another capture."""
    rec = rig.save(name="bare")
    rec.sidecar.unlink()                              # the valid .npz with no sidecar
    rig.save(name="other")                            # a second capture: the picker must not jump to it
    rig.tab.refresh()
    rig.win.lister.wait()
    combo = rig.tab.capture_combo
    rows = [i for i in range(combo.count()) if combo.itemData(i) is not None and combo.itemData(i).npz == rec.npz]
    assert rows, "the bare capture is not in the picker"
    i = rows[0]
    assert combo.model().item(i).isEnabled()          # RED: disabled as "couldn't read - retrying"
    assert combo.itemData(i).error is None
    combo.setCurrentIndex(i)
    rig.idle()
    assert combo.currentIndex() == i and combo.currentData().npz == rec.npz
    assert rig.tab.view._math_editable
    assert rig.tab._cap is not None                   # the capture is viewable


def test_a_sidecar_appearing_before_the_first_edit_is_respected(rig, qtbot):
    """Final review I1 / R-A4: a bare capture is selectable and editable in Analyse; a sidecar
    with different math that appears before the first math edit is respected - the edit is
    refused with Task 4's "changed on disk" message and the sidecar keeps its math."""
    from metrideck.records.library import reload

    m2 = {"id": "M2", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    rec = rig.save(name="appeared")
    rec.sidecar.unlink()
    rig.tab.refresh()
    rig.win.lister.wait()
    combo = rig.tab.capture_combo
    rows = [i for i in range(combo.count()) if combo.itemData(i) is not None and combo.itemData(i).npz == rec.npz]
    assert rows, "the bare capture is not in the picker"
    i = rows[0]
    assert combo.model().item(i).isEnabled()          # RED: disabled as "couldn't read - retrying"
    combo.setCurrentIndex(i)
    rig.idle()
    assert rig.tab.view._math_editable
    assert rig.tab.view.math() == []                  # the bare capture: no math on disk
    bare = combo.itemData(i)
    rig.win.library.set_math(bare, [M1_ADD])          # a sidecar with different math appears
    assert reload(rec).math == [M1_ADD]
    rig.tab.view.edit_math([M1_ADD, m2])              # the first edit, made from []
    assert "changed on disk" in rig.tab.message_label.text()
    assert reload(rec).math == [M1_ADD]               # the sidecar keeps its math
    assert rig.tab.view.math() == [M1_ADD]            # the disk's math is shown


def test_a_deleted_sidecar_leaves_no_stale_metadata_in_analyse(rig, tmp_path):
    """Re-review Important (R-A5 + R-A8): an Opened capture whose JSON is deleted carries no
    metadata: the row shows the bare .npz (no math), and a physical-channel analysis writes a
    sidecar without the deleted math - the deleted record's math is never recreated."""
    import json

    from metrideck.records.library import Library, reload

    outside = Library(tmp_path / "elsewhere")
    rec = outside.save_capture(make_capture(), name="deleted", settings={}, math=[M1_ADD])
    assert reload(rec).math == [M1_ADD]
    rec.sidecar.unlink()                              # the JSON is deleted
    rig.win._on_open_external(rec)
    rig.win.lister.wait()
    rig.idle()
    combo = rig.tab.capture_combo
    rows = [i for i in range(combo.count()) if combo.itemData(i) is not None and combo.itemData(i).npz == rec.npz]
    assert rows, "the opened capture is not in the picker"
    i = rows[0]
    assert combo.model().item(i).isEnabled()
    assert rig.tab.view.math() == []                  # RED: the deleted M1 is still shown
    rig.tab.select_tool("measurements")
    rig.run()                                        # a physical-channel analysis
    raw = json.loads(rec.sidecar.read_text(encoding="utf-8"))
    assert "math" not in raw                         # RED: the deleted math is recreated
    assert [e["tool"] for e in raw["analyses"]] == ["measurements"]


def test_stale_removal_frees_the_anchor_for_the_next_add(rig):
    """A stale editor removal of an absent id clears the real edit anchor, so the next + Math preset
    add succeeds instead of being rejected as a stale edit."""
    from metrideck.records.library import reload

    rec_a = _save_math(rig, [M1_MUL], name="A")
    rig.select(rec_a)
    opened = []
    real_make = rig.tab.view.math_bar.make_editor

    def capture_editor(*a, **kw):
        ed = real_make(*a, **kw)
        opened.append(ed)
        return ed

    rig.tab.view.math_bar.make_editor = capture_editor
    rig.tab.view.math_bar.chips["M1"].menu_button.click()   # M1's editor opens: the anchor is set
    assert rig.tab._edit_anchor is not None
    rec_b = _save_math(rig, [], name="B")                   # B (no math) is saved while the editor is open
    rig.win.latest_saved = rec_b
    rig.tab.on_capture_saved(rec_b)
    rig.qtbot.waitUntil(lambda: rig.tab._rec is not None and rig.tab._rec.npz == rec_b.npz
                        and rig.tab._cap is not None)       # B's load has finished
    opened[0].remove_button.click()                         # the stale editor removes the absent id
    assert rig.tab._edit_anchor is None                     # the real anchor is freed
    rig.tab.view.math_bar.add_button.click()                # the next + Math: the preset add succeeds
    assert [d["id"] for d in reload(rec_b).math] == ["M1"]
    assert rig.tab.message_label.isHidden()


def test_stored_list_survives_a_huge_digit_channel(rig, int_digit_limit):
    """P6: a stored channel of thousands of digits must not abort filling the list."""
    import json

    rec = rig.save(name="hugech")
    rec = rig.win.library.add_analysis(rec, {"tool": "stats", "channel": 1, "params": {"kind": "periods", "level": 0.5}})
    raw = json.loads(rec.sidecar.read_text("utf-8"))
    raw["analyses"] = [{"tool": "measurements", "channel": "9" * 5000, "params": {}}] + raw["analyses"]
    rec.sidecar.write_text(json.dumps(raw), encoding="utf-8")

    rig.select(rig.win.library.list_captures()[0])
    assert rig.tab.stored_list.count() == 2


def test_a_listing_while_a_run_writes_its_result_does_not_take_the_capture_away(rig, monkeypatch):
    """The run replaces the capture's .json, and a look at it just then fails. The tab took that for a capture that
    cannot be used: the plot went blank, and the result was never shown."""
    import threading
    from metrideck.desk import analyse_tab as at
    from metrideck.records import analyses
    rec = rig.save()
    rig.select(rec)
    writes, go_on, real = threading.Event(), threading.Event(), analyses.run

    def held(*a, **k):
        writes.set()
        assert go_on.wait(10)
        return real(*a, **k)

    monkeypatch.setattr(analyses, "run", held)
    rig.tab.select_tool("measurements")
    with rig.qtbot.waitSignal(rig.tab.analysed):
        rig.tab.run_button.click()
        assert writes.wait(5)
        with monkeypatch.context() as unreadable:
            for name, says in (("sidecar_current", False), ("reload_verified", None)):
                unreadable.setattr(at, name, lambda _rec, says=says: says)
            for absent in (False, True):                # (Windows may even say that the file is not there)
                unreadable.setattr(at, "sidecar_absent", lambda _rec, absent=absent: absent)
                rig.tab._rebuild(rig.win.lister.records)
                assert rig.tab._rec is not None and rig.tab._rec.npz == rec.npz and rig.tab._cap is not None
        go_on.set()
    assert rig.tab.table.rowCount() > 0 and rig.tab.hint_label.isHidden()
    rig.idle()
    rig.win.lister.wait()
    assert len(rig.tab._rec.analyses) == 1 and rig.tab._record_verified
