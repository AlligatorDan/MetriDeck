"""MetriDeck main window (Qt offscreen, stub worker: no real service)."""
import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Qt, Signal, Slot  # noqa: E402
from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit, QPushButton  # noqa: E402

from metrideck.config import DeskConfig  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.instruments_page import BENCH, WORKER_TRIES  # noqa: E402
from metrideck.desk.status import StatusView  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.desk.worker import ScopeWorker  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig, instruments_path  # noqa: E402
from metrideck.service.theme import apply_dark  # noqa: E402

from service import test_slots  # noqa: E402
from .conftest import make_capture  # noqa: E402
from .test_fluke_panel import StubFlukeWorker, until  # noqa: E402

rig, no_link_pauses = test_slots.rig, test_slots.no_link_pauses
FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")


class StubWorker(QObject):
    status_changed = Signal(object)
    service_status = Signal(object)
    settings_read = Signal(dict)
    progress = Signal(int, int)
    captured = Signal(object, dict, bool)
    failed = Signal(str)
    settings_failed = Signal(str)
    release_asked = Signal(bool)
    busy = Signal(bool)
    released = Signal()
    capture_finished = Signal(bool, str)
    live_state = Signal(bool, str)

    def __init__(self):
        super().__init__()
        self.me_pid = os.getpid()
        self.calls = []

    @Slot()
    def read_settings(self): self.calls.append("read_settings")

    @Slot(dict)
    def apply_settings(self, d): self.calls.append("apply_settings")

    @Slot(int)
    def capture(self, n): self.calls.append("capture")

    @Slot(object)
    def request_capture(self, n): self.calls.append("capture")

    @Slot(bool)
    def set_live(self, on): self.calls.append("set_live")

    @Slot()
    def ask_release(self): self.calls.append("ask_release")

    @Slot()
    def override(self): self.calls.append("override")

    def cancel(self): self.calls.append("cancel")
    def start(self): return self
    def shutdown(self): self.calls.append("shutdown")


class StubOpenLcrWorker(QObject):
    """Threadless stub matching OpenLcrWorker's signals/slots so window tests never spawn a real service."""

    reading_ready = Signal(object)
    config_ready = Signal(object)
    identity_ready = Signal(object)
    sweep_point = Signal(object, int, int)
    sweep_finished = Signal(object)
    batch_row = Signal(object, int)
    batch_finished = Signal(object, int)
    screen_ready = Signal(bytes)
    busy = Signal(bool, str)
    failed = Signal(str)
    message = Signal(str)

    def __init__(self, config: InstrumentConfig) -> None:
        super().__init__()
        self.config = config
        self.instrument_id = config.id
        self.calls: list[str] = []

    def read_once(self) -> None: self.calls.append("read_once")
    def read_config(self) -> None: self.calls.append("read_config")
    def apply_setting(self, kind: str, value: object) -> None: self.calls.append(f"apply_setting {kind}={value}")
    def auto_all(self) -> None: self.calls.append("auto_all")
    def start_sweep(self, params: dict) -> None: self.calls.append("start_sweep")
    def record_batch_manual(self, params: dict) -> None: self.calls.append("record_batch_manual")
    def reset_batch(self) -> None: self.calls.append("reset_batch")
    def start_auto_batch(self, params: dict) -> None: self.calls.append("start_auto_batch")
    def stop_auto_batch(self) -> None: self.calls.append("stop_auto_batch")
    def capture_screen(self) -> None: self.calls.append("capture_screen")
    def poll_readings(self, interval_s: float = 0.5) -> None: self.calls.append(f"poll_readings {interval_s}")
    def stop_polling(self) -> None: self.calls.append("stop_polling")
    def ask_release(self) -> None: self.calls.append("ask_release")
    def override(self) -> None: self.calls.append("override")
    def shutdown(self, timeout_s: float = 2.0) -> bool:
        self.calls.append("shutdown")
        return True


GREEN = StatusView("green", "Free", None, True, None, None)
HOLDER = {"name": "pytest", "pid": 4242, "kind": "client"}
AMBER = StatusView("amber", "In use by pytest (PID 4242)", HOLDER, False, "waiting for pytest",
                   "pytest (PID 4242)")
RED_SVC = StatusView("red", "Scope service not running", None, False, "scope service not running", None)
RED_USB = StatusView("red", "Scope not connected", None, False, "scope not connected", None)


@pytest.fixture
def made(qtbot, tmp_path):
    cfg = DeskConfig(path=tmp_path / "cfg.json")
    w = StubWorker()
    win = MainWindow(cfg, w, make_fluke_worker=StubFlukeWorker, make_openlcr_worker=StubOpenLcrWorker)
    qtbot.addWidget(win)
    yield win, w, cfg
    apply_dark(QApplication.instance())


def test_open_keeps_the_opened_record_selected_while_saves_come_in(made, qtbot):
    """A record opened from the Library stays selected when captures are saved; the first row keeps meaning
    the latest saved capture, and follows each save."""
    win, w, _cfg = made
    picked = win.library.save_capture(make_capture(), name="picked", settings={})
    opened = win.library.save_capture(make_capture(), name="opened", settings={})
    win.analyse_tab.refresh()
    win.lister.wait()
    combo = win.analyse_tab.capture_combo
    i = next(i for i in range(combo.count()) if combo.itemData(i) is not None and combo.itemData(i).npz == picked.npz)
    combo.setCurrentIndex(i)
    combo.activated.emit(i)
    win._on_open_external(opened)
    win.lister.wait()
    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    assert combo.currentIndex() > 0 and combo.currentData().npz == opened.npz
    assert combo.itemText(0) == "Latest saved capture"        # nothing saved yet: row 0 is not the opened one
    for _ in range(2):
        with qtbot.waitSignal(win.capture_tab.capture_saved):
            w.captured.emit(make_capture(), {}, False)
        win.lister.wait()
        qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    assert combo.currentIndex() > 0 and combo.currentData().npz == opened.npz
    assert combo.itemData(0).npz == win.latest_saved.npz
    assert win.latest_saved.name in combo.itemText(0)


def test_latest_saved_is_reread_when_a_pending_save_reports_a_rewritten_record(made):
    """math F1: a panel reports a save with the record as it read it. A page edit that rewrote the
    sidecar while the save was pending must not be cached away: `latest_saved` is what the library
    holds now, so Analyse never prefers a cached record older than the sidecar on disk."""
    from dataclasses import replace

    win, _w, _cfg = made
    math = [{"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}]
    rec = win.library.save_capture(make_capture(), name="pending", settings={})
    reported = replace(rec, math=list(rec.math))     # the record the save carries, as it read it
    win.library.set_math(rec, math)                  # a page edit rewrites the sidecar while it is pending
    win.capture_tab.capture_saved.emit(reported)
    assert win.latest_saved is not None and win.latest_saved.math == math


def test_latest_saved_is_reread_when_a_page_rewrite_reports_a_stale_record(made):
    """I1 (review fix 1): the page-rewrite notification goes through the Library re-read too: a
    notification object older than the sidecar must not replace the cache."""
    from dataclasses import replace

    win, _w, _cfg = made
    math = [{"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}]
    rec = win.library.save_capture(make_capture(), name="cap", settings={})
    win.capture_tab.capture_saved.emit(rec)               # the save's report: the cache is the sidecar's content
    win.library.set_math(rec, math)                       # a page edit rewrites the sidecar
    stale = replace(rec, math=[])                         # a notification object older than its own write
    win.instruments_page.record_changed.emit(stale)       # the page-rewrite path
    assert win.latest_saved is not None and win.latest_saved.math == math


def test_a_failed_reread_on_a_new_save_is_retried_on_the_next_listing(made, qtbot, monkeypatch):
    """Review fix 2 (Important) + New-B: a one-shot read failure on a new save's report must not
    leave the previous capture in the first row once the new sidecar is readable again, and the
    recovery must move an unpinned selection to the new capture just as a normal save's report does."""
    from pathlib import Path

    win, _w, _cfg = made
    first = win.library.save_capture(make_capture(), name="first", settings={})
    win.capture_tab.capture_saved.emit(first)
    assert win.latest_saved is not None and win.latest_saved.npz == first.npz
    win.lister.wait()                                # no listing may race the one-shot
    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())

    second = win.library.save_capture(make_capture(), name="second", settings={})
    real, failed = Path.read_bytes, []

    def flaky(self):
        if self == second.sidecar and not failed:    # one shot: the new save's re-read fails once
            failed.append(1)
            raise PermissionError("locked")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    win.capture_tab.capture_saved.emit(second)       # the report; its verified re-read hits the failure
    assert failed == [1]
    assert win.latest_saved is not None and win.latest_saved.npz == first.npz   # until recovery
    win.lister.refresh()                             # the next listing retries the pending re-read
    win.lister.wait()
    assert win.latest_saved is not None and win.latest_saved.npz == second.npz  # the new capture takes the row
    combo = win.analyse_tab.capture_combo
    assert combo.itemData(0) is not None and combo.itemData(0).npz == second.npz
    # New-B: the unpinned selection follows the recovered capture, not the old one's Library row
    assert combo.currentIndex() == 0
    assert combo.currentData() is not None and combo.currentData().npz == second.npz
    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())


def test_an_outside_npz_gets_an_opened_row_under_the_latest(made, qtbot, tmp_path):
    from metrideck.records.library import Library

    win, w, _cfg = made
    outside = Library(tmp_path / "elsewhere").save_capture(make_capture(), name="outside", settings={})
    win._on_open_external(outside)
    win.lister.wait()
    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    combo = win.analyse_tab.capture_combo
    assert combo.itemText(0) == "Latest saved capture"
    assert combo.itemText(1) == "Opened – outside"
    assert combo.currentIndex() == 1 and combo.currentData().npz == outside.npz
    with qtbot.waitSignal(win.capture_tab.capture_saved):
        w.captured.emit(make_capture(), {}, False)
    win.lister.wait()
    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    assert combo.currentIndex() == 1 and combo.currentData().npz == outside.npz
    assert combo.itemText(1) == "Opened – outside"


def test_an_outside_npz_without_a_sidecar_opens_and_stays_selected(made, qtbot, tmp_path):
    """Final review I1: an external .npz with no sidecar (Open of a bare capture) is usable in
    Analyse: its Opened row is enabled and stays selected, not disabled and not displaced."""
    from metrideck.records.library import Library

    win, w, _cfg = made
    outside = Library(tmp_path / "elsewhere").save_capture(make_capture(), name="outside", settings={})
    outside.sidecar.unlink()                          # the valid .npz with no sidecar
    win._on_open_external(outside)
    win.lister.wait()
    combo = win.analyse_tab.capture_combo
    rows = [i for i in range(combo.count()) if combo.itemData(i) is not None and combo.itemData(i).npz == outside.npz]
    assert rows, "the opened capture is not in the picker"
    i = rows[0]
    assert combo.model().item(i).isEnabled()          # RED: disabled as "couldn't read - retrying"
    assert combo.itemData(i).error is None
    assert combo.currentIndex() == i and combo.currentData().npz == outside.npz
    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    assert win.analyse_tab.view._math_editable


def test_the_page_and_analyse_do_not_share_a_warning_save_record(made, qtbot, monkeypatch):
    """Re-review Critical (C1 not addressed): a Capture-all save whose metadata write warned leaves
    a bare .npz the page's MathKeeper holds. With the listing held back, Analyse's first row must
    not be that same object: Analyse adding M2 and storing an analysis on it must not advance the
    keeper's baseline in place, so the page's next edit is refused by the compare-and-swap and the
    sidecar keeps M2 and its analysis."""
    from metrideck.records import library as library_mod
    from metrideck.records.library import reload

    win, w, cfg = made
    win.worker.status_changed.emit(GREEN)
    win.lister.wait()                                         # the listing that started at construction lands
    monkeypatch.setattr(win.lister, "refresh", lambda: None)  # no listing from here on: held back

    real_write = library_mod._write_sidecar

    def warn_on_group(rec):
        if rec.group is not None:
            raise OSError("metadata write failed")
        return real_write(rec)

    monkeypatch.setattr(library_mod, "_write_sidecar", warn_on_group)
    warned = win.library.save_capture(make_capture(), name="warned", settings={}, math=[],
                                      group={"id": "0123456789abcdef", "started": "2026-12-11T09:30:00"})
    monkeypatch.setattr(library_mod, "_write_sidecar", real_write)
    assert warned.warning is not None and not warned.sidecar.exists()

    cap = warned.load_capture()
    task = object()
    win.capture_tab.math_keeper.begin(task, cap)              # the page's save holds the record...
    win.capture_tab.math_keeper.saved(task, warned, cap, True)
    win.capture_tab.capture_saved.emit(warned)                # ...and reports it, as capture_tab does

    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    combo = win.analyse_tab.capture_combo
    row = combo.itemData(0)
    assert row is not None and row.npz == warned.npz
    assert combo.model().item(0).isEnabled()

    m2 = {"id": "M2", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    win.library.set_math(row, [m2], expected_math=[])         # Analyse adds M2 (the disk held no math)...
    win.library.add_analysis(row, {"tool": "stats", "channel": "M2", "params": {}, "result": {}})
    assert warned.math == []                                  # ...and stores an analysis on it: the
    assert warned.analyses == []                              # keeper's record never advances (shared: RED)

    m1 = {"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    win.capture_tab.view.set_math([m1])                       # the page adds M1...
    win.capture_tab.view.math_changed.emit([m1])
    said = json.loads(warned.sidecar.read_text(encoding="utf-8"))
    assert said["math"] == [m2]                               # RED: the page replaced Analyse's math
    assert [e["channel"] for e in reload(warned).analyses] == ["M2"]
    assert "Math not saved" in win.capture_tab.error_label.text()
    assert win.capture_tab.math_keeper._conflicted is warned


def test_the_warned_save_is_not_shared_when_the_window_read_of_it_fails(made, qtbot, monkeypatch):
    """Re-review round 3 (C1, the variant): the window's read of a warned save fails transiently.
    The first row must still not be the save's record object - the page's MathKeeper holds it -
    whatever the read did: Analyse adding M2 and storing an analysis on it must not advance the
    keeper in place, so the page's next edit is refused and the sidecar keeps M2 and its analysis,
    the same result as when the read succeeds."""
    from datetime import datetime

    from metrideck.records import library as library_mod
    from metrideck.records.library import reload

    win, w, cfg = made
    win.worker.status_changed.emit(GREEN)
    win.lister.wait()                                         # the listing that started at construction lands
    monkeypatch.setattr(win.lister, "refresh", lambda: None)  # no listing from here on: held back

    real_write = library_mod._write_sidecar

    def warn_on_group(rec):
        if rec.group is not None:
            raise OSError("metadata write failed")
        return real_write(rec)

    monkeypatch.setattr(library_mod, "_write_sidecar", warn_on_group)
    warned = win.library.save_capture(make_capture(), name="warned", settings={}, math=[],
                                      group={"id": "0123456789abcdef", "started": "2026-12-11T09:30:00"})
    monkeypatch.setattr(library_mod, "_write_sidecar", real_write)
    assert warned.warning is not None and not warned.sidecar.exists()

    cap = warned.load_capture()
    task = object()
    win.capture_tab.math_keeper.begin(task, cap)              # the page's save holds the record...
    win.capture_tab.math_keeper.saved(task, warned, cap, True)

    # the save's read fails transiently: the record read comes back unreadable, as a OneDrive lock
    # or a busy disk would; once the report lands, reads recover.
    real_record_for = library_mod.capture_record
    during_report = {"on": False}

    def flaky_record_for(npz, bare_cache=None):
        if during_report["on"]:
            return library_mod.CaptureRecord(npz, npz.stem, "", datetime(2026, 1, 1), 0, [], {}, "", [],
                                             error="OSError: the capture could not be read")
        return real_record_for(npz, bare_cache)

    monkeypatch.setattr(library_mod, "capture_record", flaky_record_for)
    during_report["on"] = True
    win.capture_tab.capture_saved.emit(warned)                # ...and reports it, as capture_tab does: its read fails
    during_report["on"] = False

    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    combo = win.analyse_tab.capture_combo
    row = combo.itemData(0)
    assert row is not None and row.npz == warned.npz
    assert combo.model().item(0).isEnabled()

    m2 = {"id": "M2", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    win.library.set_math(row, [m2], expected_math=[])         # Analyse adds M2 (the disk held no math)...
    win.library.add_analysis(row, {"tool": "stats", "channel": "M2", "params": {}, "result": {}})
    assert warned.math == []                                  # ...and stores an analysis on it: the
    assert warned.analyses == []                              # keeper's record never advances (shared: RED)

    m1 = {"id": "M1", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    win.capture_tab.view.set_math([m1])                       # the page adds M1...
    win.capture_tab.view.math_changed.emit([m1])
    said = json.loads(warned.sidecar.read_text(encoding="utf-8"))
    assert said["math"] == [m2]                               # RED: the page replaced Analyse's math
    assert [e["channel"] for e in reload(warned).analyses] == ["M2"]
    assert "Math not saved" in win.capture_tab.error_label.text()
    assert win.capture_tab.math_keeper._conflicted is warned


def test_the_warned_save_first_analyse_row_keeps_the_save_name(made, qtbot, monkeypatch):
    """Re-review round 3 (Minor + R-A11): the warned save's first Analyse row shows the save-time
    name and client, not the timestamped file stem: Analyse's row is an independent copy of the
    save's record - the same description, no math, no analyses - with no disk read to fail."""
    from metrideck.records import library as library_mod

    win, w, cfg = made
    win.worker.status_changed.emit(GREEN)
    win.lister.wait()                                         # the listing that started at construction lands
    monkeypatch.setattr(win.lister, "refresh", lambda: None)  # no listing from here on: held back

    real_write = library_mod._write_sidecar

    def warn_on_group(rec):
        if rec.group is not None:
            raise OSError("metadata write failed")
        return real_write(rec)

    monkeypatch.setattr(library_mod, "_write_sidecar", warn_on_group)
    warned = win.library.save_capture(make_capture(), name="bench run", settings={}, math=[],
                                      group={"id": "0123456789abcdef", "started": "2026-12-11T09:30:00"})
    monkeypatch.setattr(library_mod, "_write_sidecar", real_write)
    assert warned.warning is not None and not warned.sidecar.exists()

    cap = warned.load_capture()
    task = object()
    win.capture_tab.math_keeper.begin(task, cap)
    win.capture_tab.math_keeper.saved(task, warned, cap, True)
    win.capture_tab.capture_saved.emit(warned)
    qtbot.waitUntil(lambda: win.analyse_tab.run_button.isEnabled())
    combo = win.analyse_tab.capture_combo
    assert combo.itemText(0).startswith("Latest saved capture – bench run (MetriDeck, ")
    assert combo.itemData(0).name == "bench run"              # RED: the timestamped file stem
    assert combo.model().item(0).isEnabled()


def test_dark_by_default(made):
    win, w, cfg = made
    assert QApplication.instance().palette().color(QPalette.Window).lightness() < 80
    assert win.windowTitle().startswith("MetriDeck")


def test_theme_switch_saved(made):
    win, w, cfg = made
    win.set_theme("light")
    assert cfg.theme == "light"
    assert QApplication.instance().palette().color(QPalette.Window).lightness() > 150
    assert DeskConfig.load(cfg.path).theme == "light"
    win.set_theme("dark")
    assert QApplication.instance().palette().color(QPalette.Window).lightness() < 80


def test_tab_order_with_log(made):
    win, *_ = made
    names = [win.tabs.tabText(i) for i in range(win.tabs.count())]
    assert names == ["Waveforms", "Meters", "Supplies && Loads", "I/O", "Log", "Analyse", "Report", "Library"]
    assert win.meters_page is win.tabs.widget(1)
    assert win.supplies_page is win.tabs.widget(2)
    assert win.io_page is win.tabs.widget(3)
    assert win.log_tab is win.tabs.widget(4)


def test_adr_001_zero_duplication_between_waveforms_and_meters(made):
    """ADR-001 Invariant #2: Waveforms owns oscilloscopes only; Meters owns Fluke/OpenLCR only — zero duplication."""
    win, *_ = made
    lcr = InstrumentConfig("openlcr", "openlcr", "COM7")
    add_meters(win, FLUKE, lcr)
    assert set(win.instruments_page.panels) == {"hantek"}
    assert FLUKE.id not in win.instruments_page.panels and lcr.id not in win.instruments_page.panels
    assert set(win.meters_page.panels) == {FLUKE.id, lcr.id}
    assert "hantek" not in win.meters_page.panels
    # A ScopeMeter's lane in Waveforms -> All instruments opens it in Waveforms: the Meters tab's own panel, lent
    panel = win.meters_page.panels[FLUKE.id]
    win.instruments_page.bench_page.selected.emit(FLUKE.id)
    assert win.tabs.currentWidget() is win.instruments_page
    assert win.instruments_page.stack.currentWidget() is panel
    assert set(win.instruments_page.panels) == {"hantek"}
    # an OpenLCR's lane jumps to it in the Meters tab, which has its ScopeMeter panel back
    win.instruments_page.bench_page.selected.emit(lcr.id)
    assert win.tabs.currentWidget() is win.meters_page
    assert win.meters_page.current() == lcr.id
    assert win.meters_page.stack.indexOf(panel) >= 0


def test_it_starts_on_the_hantek_page(made):
    win, *_ = made
    assert win.tabs.currentIndex() == 0
    assert win.instruments_page.current() == "hantek"
    assert win._hantek_visible()


def test_the_hantek_page_is_todays_capture_tab(made):
    win, *_ = made
    assert win.instruments_page.panels["hantek"] is win.capture_tab
    assert win.capture_tab.view is win.instruments_page.visible_plot()


def add_meters(win: MainWindow, *configs: InstrumentConfig) -> None:
    """The owner adds meters to the instrument list, and the window rereads it."""
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": c.id, "model": c.model, "port": c.port} for c in configs]}), encoding="utf-8")
    win.meters_page.reload()
    win.instruments_page.reload()


def test_the_list_shows_what_the_instrument_list_holds(made):
    win, *_ = made
    assert win.instruments_page.instrument_list.ids() == [BENCH, "hantek", None]
    add_meters(win, FLUKE)
    # Waveforms sidebar reflects all configured instruments under All instruments, while meters remain
    # exclusively owned by MetersPage (a ScopeMeter row shows the Meters page's own panel, lent).
    assert win.instruments_page.instrument_list.labels() == [
        "All instruments", "Hantek DSO2D15", "Fluke 123 · COM6", "+ Add instrument…"]
    assert FLUKE.id not in win.instruments_page.panels
    assert win.meters_page.ordered_ids() == [FLUKE.id]
    assert isinstance(win.meters_page.panels[FLUKE.id].worker, StubFlukeWorker)
    win.instruments_page.instrument_list.setCurrentRow(2)
    assert win.tabs.currentWidget() is win.instruments_page
    assert win.instruments_page.current() == FLUKE.id
    assert win.instruments_page.visible_plot() is win.meters_page.panels[FLUKE.id].view


def test_fluke_capture_enters_the_library(made, qtbot):
    """The meter's capture is saved once, by its own panel, and the other tabs hear about it."""
    win, *_ = made
    add_meters(win, FLUKE)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    panel = win.meters_page.panels[FLUKE.id]
    assert panel.view is win.meters_page.visible_plot()
    with qtbot.waitSignal(panel.capture_saved, timeout=10000):
        panel.capture_ab_button.click()
    records = win.library.list_captures()
    assert len(records) == 1
    assert records[0].client == "Fluke 123" and records[0].channels == [1, 2]
    assert records[0].settings["Channel 1 label"] == "A"
    assert win.current_record.npz == records[0].npz

    def in_analyse() -> bool:
        combo = win.analyse_tab.capture_combo
        return any(combo.itemData(i) is not None and combo.itemData(i).npz == records[0].npz
                   for i in range(combo.count()))

    qtbot.waitUntil(in_analyse, timeout=10000)             # Analyse hears about it through the shared listing


def test_fluke_panel_trend_download_lists_log(qtbot, tmp_path):
    """A TrendPlot recording downloaded from a meter is a log like any other: it is written into the desk's
    log folder and the Library lists it as soon as the meter's worker says it landed."""
    from .test_library_tab import write_log

    class DownloadingFluke(StubFlukeWorker):
        """The meter's worker answers a download the way `FlukeWorker` does: a log in the folder it was
        given, then `trend_log_saved` with its CSV."""

        @Slot(str, str)
        def save_trend_log(self, channels: str, folder: str) -> None:
            self.calls.append("save_trend_log")
            self.trend_requests.append((channels, folder))
            csv = write_log(folder, "TrendPlot", 3, kind="trendplot")
            self.trend_log_notice.emit("the meter clock is off by 3 minutes; times are the meter's")
            self.trend_log_saved.emit(str(csv))
            self.trend_log_ended.emit()

    cfg = DeskConfig(path=tmp_path / "cfg.json")
    win = MainWindow(cfg, StubWorker(), make_fluke_worker=DownloadingFluke)
    qtbot.addWidget(win)
    try:
        add_meters(win, FLUKE)
        win.tabs.setCurrentWidget(win.meters_page)
        win.meters_page.select(FLUKE.id)
        panel = win.meters_page.panels[FLUKE.id]
        assert panel.logs_dir == cfg.logs_dir                 # the panel was given the desk's log folder
        panel.worker.settings.emit({"TrendPlot": "on", "A": "on", "B": "off"})
        panel.trend_log_button.click()
        table = win.library_tab.logs_table
        qtbot.waitUntil(lambda: [table.item(r, 1).text() for r in range(table.rowCount())] == ["TrendPlot"],
                        timeout=5000)
        assert table.item(0, 2).text() == "3"                 # the rows the download wrote
        assert table.item(0, 0).data(Qt.UserRole) == str(cfg.logs_dir / "2026-11-18_093015_TrendPlot.csv")
        assert any("meter clock is off" in line for line in panel.messages)
    finally:
        win.close()
        apply_dark(QApplication.instance())


def test_the_status_bar_shows_the_instrument_being_shown(made, qtbot):
    win, worker, _ = made
    win.show()
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    assert win.desk_status.text() == "Free" and win.desk_status.color() == "green"
    free = {"id": FLUKE.id, "model": FLUKE.model, "port": "COM6", "state": "closed", "error": None,
            "identity": None, "holder": None, "since": None, "waiting": [], "retiring": False}
    held = dict(free, state="open", holder={"name": "notebook", "pid": 99, "kind": "client"})
    def status(inst: dict) -> dict:
        return {"instruments": {FLUKE.id: inst}, "usb": "ok", "holder": None, "clients": []}
    worker.service_status.emit(status(free))
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    assert win.desk_status.text() == "Free" and win.desk_status.color() == "green"
    worker.service_status.emit(status(held))
    assert win.desk_status.text() == "In use by notebook (PID 99)" and win.desk_status.color() == "amber"
    win.meters_page.panels[FLUKE.id].worker.failed.emit("the meter refused that")
    worker.service_status.emit(status(free))              # the slot looks fine again; the panel's words win
    assert win.desk_status.text() == "the meter refused that"
    assert win.desk_status.color() == "red"               # the panel shows it in red, so the bar does too
    win.tabs.setCurrentWidget(win.instruments_page)
    win.instruments_page.select(BENCH)
    assert "Hantek DSO2D15" in win.desk_status.text() and "Fluke 123" in win.desk_status.text()
    assert not win.desk_status.ask_button.isVisible() and not win.desk_status.override_button.isVisible()


def test_registry_change_from_elsewhere_rebuilds_the_open_panel(made, qtbot):
    """N2: another MetriDeck (or the CLI) re-points an instrument's id to a new port while its panel is
    open. The service's next status says COM8; the COM6 panel must be rebuilt without a manual reload."""
    win, worker, _ = made
    add_meters(win, FLUKE)
    old_panel = win.meters_page.panels[FLUKE.id]
    old_worker = old_panel.worker

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8"}]}), encoding="utf-8")
    moved = {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8", "state": "closed", "error": None,
             "identity": None, "holder": None, "since": None, "waiting": [], "retiring": False}
    worker.service_status.emit({"instruments": {FLUKE.id: moved},
                                "usb": "ok", "holder": None, "clients": []})   # the window's event path

    until(qtbot, lambda: win.meters_page.panels[FLUKE.id] is not old_panel, timeout=5000)
    new_panel = win.meters_page.panels[FLUKE.id]
    assert new_panel is not old_panel, "the panel stayed stale after the service reported COM8"
    assert new_panel.config.port == "COM8"
    assert "shutdown" in old_worker.calls                    # the stale panel's worker was stopped


def test_queued_retiring_and_replacement_statuses_keep_selected_panel(made, qtbot, monkeypatch):
    """P2: two back-to-back queued statuses (retiring COM6, then COM8) arrive from a non-GUI thread
    through the real window signal path while the meter is selected. They must coalesce into a single
    registry refresh without re-entering teardown or losing the COM8 panel or its selection."""
    import sys
    import threading
    from PySide6.QtCore import QCoreApplication, QtMsgType, qInstallMessageHandler
    from metrideck.desk import meters_page as page_module

    win, worker, _ = made
    add_meters(win, FLUKE)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    old_panel = win.meters_page.panels[FLUKE.id]

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8"}]}), encoding="utf-8")

    load_calls = 0
    real_load = page_module.load_instruments

    def counting_load():
        nonlocal load_calls
        load_calls += 1
        return real_load()

    monkeypatch.setattr(page_module, "load_instruments", counting_load)

    slot_errors: list[tuple] = []
    qt_errors: list[tuple] = []
    prev_excepthook = sys.excepthook

    def record_exc(exc_type, exc, tb):
        slot_errors.append((exc_type, exc))

    def record_qt(msg_type, context, message):
        if msg_type in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg) or (
            msg_type == QtMsgType.QtWarningMsg and "QFontDatabase" not in message
        ):
            qt_errors.append((msg_type, message))

    sys.excepthook = record_exc
    prev_handler = qInstallMessageHandler(record_qt)
    try:
        retiring = {"id": FLUKE.id, "model": FLUKE.model, "port": "COM6", "state": "open", "error": None,
                    "identity": None, "holder": None, "since": None, "waiting": [], "retiring": True}
        moved = {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8", "state": "closed", "error": None,
                 "identity": None, "holder": None, "since": None, "waiting": [], "retiring": False}

        def send_burst() -> None:
            worker.service_status.emit({"instruments": {FLUKE.id: retiring},
                                        "usb": "ok", "holder": None, "clients": []})
            worker.service_status.emit({"instruments": {FLUKE.id: moved},
                                        "usb": "ok", "holder": None, "clients": []})

        t = threading.Thread(target=send_burst)
        t.start()
        t.join(timeout=5)
        assert not t.is_alive()

        until(qtbot, lambda: FLUKE.id in win.meters_page.panels
              and win.meters_page.panels[FLUKE.id] is not old_panel, timeout=5000)
        qtbot.wait(50)
        QCoreApplication.processEvents()

        assert slot_errors == []
        assert qt_errors == []
        assert FLUKE.id in win.meters_page.panels
        new_panel = win.meters_page.panels[FLUKE.id]
        assert new_panel.config.port == "COM8"
        assert win.meters_page.current() == FLUKE.id
        assert win.meters_page.stack.currentWidget() is new_panel
        assert load_calls == 1
    finally:
        sys.excepthook = prev_excepthook
        qInstallMessageHandler(prev_handler)


def test_activity_and_holder_statuses_cause_no_registry_rereads(made, qtbot, monkeypatch):
    """P2: ten statuses that differ only in activity or holder after the COM8 panel is in place (including
    while the old slot reports retiring) must cause zero further registry reads."""
    from PySide6.QtCore import QCoreApplication
    from metrideck.desk import meters_page as page_module

    win, worker, _ = made
    add_meters(win, FLUKE)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    old_panel = win.meters_page.panels[FLUKE.id]

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8"}]}), encoding="utf-8")

    load_calls = 0
    real_load = page_module.load_instruments

    def counting_load():
        nonlocal load_calls
        load_calls += 1
        return real_load()

    monkeypatch.setattr(page_module, "load_instruments", counting_load)

    # First status reports the retiring COM6 slot; GUI reloads once and puts COM8 in place.
    retiring_base = {"id": FLUKE.id, "model": FLUKE.model, "port": "COM6", "state": "open", "error": None,
                     "identity": None, "holder": None, "since": None, "waiting": [], "retiring": True}
    worker.service_status.emit({"instruments": {FLUKE.id: retiring_base},
                                "usb": "ok", "holder": None, "clients": []})
    until(qtbot, lambda: win.meters_page.panels[FLUKE.id] is not old_panel, timeout=5000)
    assert win.meters_page.panels[FLUKE.id].config.port == "COM8"
    assert load_calls == 1

    # Ten statuses while retiring that vary only in activity/holder cause zero further registry reads.
    for i in range(10):
        slot = dict(retiring_base,
                    state="open" if i % 2 else "closed",
                    holder={"name": f"client-{i}", "pid": 100 + i, "kind": "client"} if i % 2 else None)
        worker.service_status.emit({"instruments": {FLUKE.id: slot},
                                    "usb": "ok", "holder": None, "clients": []})
    QCoreApplication.processEvents()
    qtbot.wait(30)
    assert load_calls == 1

    # Ten statuses once COM8 is reported, varying only in activity/holder, also cause zero reads.
    com8_base = {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8", "state": "closed", "error": None,
                 "identity": None, "holder": None, "since": None, "waiting": [], "retiring": False}
    for i in range(10):
        slot = dict(com8_base,
                    state="open" if i % 2 else "closed",
                    holder={"name": f"other-{i}", "pid": 200 + i, "kind": "client"} if i % 2 else None)
        worker.service_status.emit({"instruments": {FLUKE.id: slot},
                                    "usb": "ok", "holder": None, "clients": []})
    QCoreApplication.processEvents()
    qtbot.wait(30)
    assert load_calls == 1


def test_override_targets_the_selected_instrument(made, monkeypatch):
    """The meter is held elsewhere while the scope is free: Override takes the meter, never the scope."""
    win, worker, _ = made
    win.show()
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    held = {"id": FLUKE.id, "model": FLUKE.model, "port": "COM6", "state": "open", "error": None,
            "identity": None, "holder": {"name": "notebook", "pid": 99, "kind": "client"},
            "since": None, "waiting": [], "retiring": False}
    worker.service_status.emit({"instruments": {FLUKE.id: held}, "usb": "ok", "holder": None, "clients": []})
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    assert win.desk_status.override_button.isVisible() and win.desk_status.ask_button.isVisible()
    # the panel's own refusal (the meter is held elsewhere) shows red, and Ask/Override stay on offer
    win.meters_page.panels[FLUKE.id]._failure = "the meter is in use by notebook"
    win._paint_status_bar()
    assert win.desk_status._colour == "red"
    assert win.desk_status.override_button.isVisible() and win.desk_status.ask_button.isVisible()
    win.meters_page.panels[FLUKE.id]._failure = None
    win._paint_status_bar()
    asked: list[str] = []
    Btn = QMessageBox.StandardButton
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or Btn.Yes)
    win.desk_status.override_button.click()
    win.desk_status.ask_button.click()
    meter_worker = win.meters_page.panels[FLUKE.id].worker
    assert meter_worker.calls == ["override", "ask_release"]
    assert "override" not in worker.calls and "ask_release" not in worker.calls
    assert "notebook" in asked[0] and "meter" in asked[0]
    win._on_release_asked(True)
    assert "notebook" in win.statusBar().currentMessage()

    win.tabs.setCurrentWidget(win.instruments_page)
    win.instruments_page.select("hantek")               # the scope again: the scope's worker is asked
    worker.status_changed.emit(AMBER)
    win.desk_status.override_button.click()
    assert "override" in worker.calls


def test_fit_and_scope_view_act_on_the_visible_plot(made, monkeypatch):
    win, worker, _ = made
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    entry = next(a for a in win.menuBar().actions() if a.text() == "&View")
    fit = next(a for a in entry.menu().actions() if "Fit" in a.text())
    scope = next(a for a in entry.menu().actions() if "Scope view" in a.text())
    cases = (
        ("hantek", lambda: (win.tabs.setCurrentWidget(win.instruments_page), win.instruments_page.select("hantek")),
         win.capture_tab.view),
        (FLUKE.id, lambda: (win.tabs.setCurrentWidget(win.meters_page), win.meters_page.select(FLUKE.id)),
         win.meters_page.panels[FLUKE.id].view),
    )
    for select, show_fn, plot in cases:
        show_fn()
        seen: list[str] = []
        monkeypatch.setattr(plot, "fit", lambda s=select: seen.append(f"fit {s}"))
        monkeypatch.setattr(plot, "reset_view", lambda s=select: seen.append(f"scope {s}"))
        fit.trigger()
        scope.trigger()
        assert seen == [f"fit {select}", f"scope {select}"]
    win.tabs.setCurrentWidget(win.analyse_tab)
    seen = []
    monkeypatch.setattr(win.analyse_tab.view, "fit", lambda: seen.append("analyse"))
    fit.trigger()
    assert seen == ["analyse"]


def test_instrument_actions_follow_the_page_shown(made):
    """Capture, Live, and Read settings act on the Hantek's page or a meter's page; nothing
    starts from the bench view or from another outer tab."""
    win, worker, _ = made
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    actions = (win.capture_action, win.read_action, win.live_action)
    assert any("Read settings" in a.text() for a in actions)
    assert all(a.isEnabled() for a in actions)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    assert win.capture_action.isEnabled() and win.read_action.isEnabled()
    assert win.live_action.isEnabled()
    win.tabs.setCurrentWidget(win.instruments_page)
    win.instruments_page.select(BENCH)                  # the bench view: no instrument keys at all
    assert not any(a.isEnabled() for a in actions)
    win.instruments_page.select("hantek")
    assert all(a.isEnabled() for a in actions)
    for tab in (win.analyse_tab, win.report_tab, win.library_tab):      # or on another outer tab
        win.tabs.setCurrentWidget(tab)
        assert not any(a.isEnabled() for a in actions), tab
    win.tabs.setCurrentWidget(win.instruments_page)
    assert all(a.isEnabled() for a in actions)


def test_space_captures_on_the_meter_page(made, qtbot):
    """Space on a meter's page asks that meter's own panel for its capture; the scope's worker hears nothing."""
    win, worker, _ = made
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    panel = win.meters_page.panels[FLUKE.id]
    asked = []
    panel._ask_capture.connect(lambda *args: asked.append(args))
    scope_before = worker.calls.count("capture")
    win.capture_action.trigger()
    assert len(asked) == 1, "the panel did not ask its worker for a capture"
    assert worker.calls.count("capture") == scope_before, "the Hantek worker received a capture"
    # the panel's capture and save finish on their own threads: teardown must not close the window mid-capture
    qtbot.waitUntil(lambda: not panel.capture_in_progress(), timeout=10000)


def test_space_captures_the_one_input_that_is_on(made, qtbot):
    """A 123 with input A off: A+B is off, so Space takes B through the panel's own B button, and nothing else."""
    win, worker, _ = made
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    panel = win.meters_page.panels[FLUKE.id]
    asked = []
    panel._ask_capture.connect(lambda *args: asked.append(args))
    panel.worker.settings.emit({"A": "off", "B": "on"})
    win.capture_action.trigger()
    assert [args[0] for args in asked] == ["B"]
    panel.worker.settings.emit({"A": "off", "B": "off"})
    win.capture_action.trigger()
    assert len(asked) == 1                              # both inputs off: nothing is asked
    qtbot.waitUntil(lambda: not panel.capture_in_progress(), timeout=10000)


def test_space_does_nothing_on_the_bench(made):
    win, worker, _ = made
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    win.instruments_page.select(BENCH)
    assert not win.capture_action.isEnabled()
    before = worker.calls.count("capture")
    win.capture_action.trigger()
    assert worker.calls.count("capture") == before


def test_ctrl_shift_r_refreshes_the_meter_shown(made):
    win, worker, _ = made
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    panel = win.meters_page.panels[FLUKE.id]
    refreshes = []
    panel.refresh_button.clicked.connect(lambda: refreshes.append(1))
    scope_before = worker.calls.count("read_settings")
    win.read_action.trigger()
    assert refreshes == [1]
    assert worker.calls.count("read_settings") == scope_before


def test_l_toggles_live_on_the_meter_page(made):
    win, worker, _ = made
    add_meters(win, FLUKE)
    worker.status_changed.emit(GREEN)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE.id)
    panel = win.meters_page.panels[FLUKE.id]
    assert win.live_action.isEnabled()
    win.live_action.trigger()
    assert panel.live_button.isChecked()
    assert not win.capture_tab.live_button.isChecked()
    win.live_action.trigger()
    assert not panel.live_button.isChecked()


def test_shortcut_dialog_says_which_page_the_keys_act_on(made, qtbot):
    win, *_ = made
    dlg = win.show_shortcuts()
    qtbot.addWidget(dlg)
    text = dlg.findChild(QPlainTextEdit).toPlainText()
    assert ("Space, L (Live), and Ctrl+Shift+R act on the instrument page that is showing. "
            "Nothing starts from the All instruments page.") in text


def test_a_meter_panel_reloads_when_its_entry_changes(made):
    """The owner edits the port of a meter: its worker is stopped and the panel is built again."""
    win, *_ = made
    add_meters(win, FLUKE)
    panel, worker = win.meters_page.panels[FLUKE.id], win.meters_page.panels[FLUKE.id].worker
    add_meters(win, InstrumentConfig(FLUKE.id, FLUKE.model, "COM9"))
    assert win.meters_page.panels[FLUKE.id] is not panel
    assert "shutdown" in worker.calls
    assert win.meters_page.panels[FLUKE.id].worker.calls == []


def test_close_shuts_every_meter_down_and_drains_its_saves(made, monkeypatch):
    win, w, cfg = made
    order = []
    w.shutdown = lambda: order.append("worker")
    add_meters(win, FLUKE)
    meter_worker = win.meters_page.panels[FLUKE.id].worker
    meter_worker.shutdown = lambda timeout_s=10.0: order.append("fluke worker") or True
    for name in ("analyse_tab", "report_tab", "library_tab"):
        monkeypatch.setattr(getattr(win, name), "shutdown", lambda n=name: order.append(n))
    # the Hantek's page is one of the instrument page's panels: that page drains it, the window does not
    page_shutdown = win.instruments_page.shutdown
    monkeypatch.setattr(win.instruments_page, "shutdown",
                        lambda: order.append("instruments_page") or page_shutdown())
    win.meters_page.panels[FLUKE.id].shutdown = lambda: order.append("fluke panel")
    win.capture_tab.shutdown = lambda: order.append("capture_tab")
    win.show()
    win.close()
    assert order[0] == "worker"
    assert "fluke worker" in order and order.index("fluke worker") < order.index("fluke panel")
    assert ({"capture_tab", "instruments_page", "analyse_tab", "report_tab", "library_tab",
             "fluke panel"} <= set(order[1:]))
    assert order.index("capture_tab") > order.index("instruments_page")


def test_close_waits_once_for_the_hantek_page_s_saves(made, monkeypatch):
    """The Hantek's page is one of the instrument page's panels, so that page drains its saves. The window
    must not wait for them again itself: a slow save would block a close attempt for two full drains."""
    win, w, cfg = made
    drained: list[str] = []
    monkeypatch.setattr(win.capture_tab, "shutdown", lambda: drained.append("capture_tab") or True)
    win.show()
    win.close()
    assert drained == ["capture_tab"], f"the Hantek page was drained {len(drained)} times"


def test_close_waits_for_a_meter_thread_that_will_not_stop(made, monkeypatch, qtbot):
    """A meter thread that has not stopped: the window hides itself instead of closing, retries every
    second, and only then drains the saves - so no capture can arrive after the draining started."""
    win, *_ = made
    add_meters(win, FLUKE)
    meter_worker = win.meters_page.panels[FLUKE.id].worker
    asks: list[float] = []

    def shutdown(timeout_s: float = 10.0) -> bool:
        asks.append(timeout_s)
        return len(asks) > WORKER_TRIES            # its thread lets go only after the first pass

    meter_worker.shutdown = shutdown
    drained: list[str] = []
    monkeypatch.setattr(win.instruments_page, "shutdown", lambda: drained.append("instruments_page"))
    quits: list[bool] = []
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: quits.append(True))
    win.show()
    win.close()
    assert len(asks) == WORKER_TRIES
    assert not win.isVisible()                     # hidden, and still open: it waits for its meter
    assert drained == [], "it drained the saves while a meter thread was still working"
    # the retry interval is a second, but when it fires depends on the loaded machine: wait for the
    # drain and the hand-ended program, bounded at ten seconds, instead of assuming 1.5 s is enough
    until(qtbot, lambda: drained == ["instruments_page"] and quits == [True])
    assert drained == ["instruments_page"], "it never finished closing"   # that page drains the Hantek's too
    assert not win._close_timer.isActive()
    assert len(asks) > WORKER_TRIES                # and it asked its meter again in the meantime
    # it closed while hidden, so Qt never saw a visible last window close: the program is ended by hand
    assert quits == [True], "the hidden window closed but the program would keep running"


def test_close_during_a_fluke_transfer_finishes_promptly(qtbot, tmp_path, monkeypatch, rig):
    """A real FlukeWorker mid-transfer while the window closes: the window is gone within seconds, the
    capture that was already saved stays saved once, and no thread outlives the window."""
    import time

    cfg = DeskConfig(path=tmp_path / "cfg.json")
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")
    win = MainWindow(cfg, ScopeWorker().start(), make_fluke_worker=lambda ident: FlukeWorker(ident).start())
    qtbot.addWidget(win)
    win.show()
    panel = win.meters_page.panels["fluke123"]
    until(qtbot, lambda: win.desk_status.color() == "green", timeout=10000)
    panel.capture_ab_button.click()                      # a first capture, which the meter answers
    until(qtbot, lambda: win.library.list_captures(), timeout=20000)
    assert len(win.library.list_captures()) == 1
    until(qtbot, lambda: panel.capture_ab_button.isEnabled(), timeout=5000)   # the save landed and freed it

    rig.port.arm("QW 11")                                # the next transfer stops in front of the meter
    panel.capture_ab_button.click()
    assert rig.port.entered.wait(10), "the meter was never reached"
    Btn = QMessageBox.StandardButton
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: Btn.Yes)   # closing anyway: the transfer is given up
    started = time.monotonic()
    win.close()
    took = time.monotonic() - started
    rig.port.gate.set()                                   # let the fake meter finish whatever it was asked
    assert took < 10, f"closing waited {took:.1f} s for the meter"
    qtbot.waitUntil(lambda: panel.worker.qthread.isFinished(), timeout=10000)
    qtbot.wait(1000)                                      # a late capture would be saved by now
    assert len(win.library.list_captures()) == 1


def test_status_bar_states(made):
    win, w, cfg = made
    win.show()
    scope_btn, set_btn = QPushButton("cap"), QPushButton("set")
    win.register_scope_control(scope_btn)
    win.register_settings_control(set_btn)
    sb = win.desk_status
    w.status_changed.emit(GREEN)
    assert sb.text() == "Free" and sb.color() == "green"
    assert scope_btn.isEnabled() and set_btn.isEnabled()
    assert not sb.ask_button.isVisible() and not sb.override_button.isVisible()
    w.status_changed.emit(AMBER)
    assert sb.ask_button.isVisible() and sb.override_button.isVisible()
    assert not scope_btn.isEnabled() and scope_btn.toolTip() == "waiting for pytest"
    assert not set_btn.isEnabled()
    w.status_changed.emit(RED_SVC)                 # recoverable: controls stay enabled
    assert sb.color() == "red" and scope_btn.isEnabled() and set_btn.isEnabled()
    assert not sb.ask_button.isVisible()
    w.status_changed.emit(RED_USB)                 # recoverable too: the next capture reconnects
    assert sb.color() == "red" and scope_btn.isEnabled()
    w.status_changed.emit(StatusView("green", "Free", None, True, None, "x (PID 5)"))
    assert scope_btn.isEnabled() and scope_btn.toolTip() == ""
    assert not set_btn.isEnabled() and set_btn.toolTip() == "settings locked by x (PID 5)"


def test_own_hold_hides_buttons(made):
    win, w, cfg = made
    win.show()
    me = {"name": "MetriDeck", "pid": w.me_pid, "kind": "gui"}
    w.status_changed.emit(StatusView("amber", "In use by MetriDeck", me, True, None, None))
    assert not win.desk_status.ask_button.isVisible()


def test_override_asks_first(made, monkeypatch):
    win, w, cfg = made
    win.show()
    w.status_changed.emit(AMBER)
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a) or QMessageBox.StandardButton.No)
    win.desk_status.override_button.click()
    assert w.calls == [] and "Stop pytest (PID 4242) and take the scope?" in asked[0][2]
    Btn = QMessageBox.StandardButton
    assert asked[0][3] == Btn.Yes | Btn.No and asked[0][4] == Btn.No
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    win.desk_status.override_button.click()
    assert w.calls == ["override"]
    win.desk_status.ask_button.click()
    assert w.calls == ["override", "ask_release"]


def test_release_asked_messages(made):
    win, w, cfg = made
    w.status_changed.emit(AMBER)
    w.release_asked.emit(True)
    assert win.statusBar().currentMessage() == "Asked pytest to release the scope"
    w.release_asked.emit(False)
    assert win.statusBar().currentMessage() == (
        "pytest doesn't respond to release requests — use Override to take the scope")


def test_capture_progress_and_failed(made):
    win, w, cfg = made
    w.status_changed.emit(GREEN)
    w.progress.emit(50, 200)
    assert win.desk_status.text() == "Capturing… 25 %"
    w.captured.emit(make_capture(), {}, False)
    w.capture_finished.emit(True, "")
    assert win.desk_status.text() == "Free"
    w.progress.emit(100, 100)
    w.failed.emit("boom")
    assert win.statusBar().currentMessage() == "boom"
    w.capture_finished.emit(False, "boom")
    assert win.desk_status.text() == "Free"


def test_close_saves_geometry_and_shuts_down(made):
    win, w, cfg = made
    win.show()
    win.close()
    assert "geometry" in cfg.window and "shutdown" in w.calls
    assert "geometry" in DeskConfig.load(cfg.path).window


def test_tray_open_desk_enabled(qtbot, fake_service, monkeypatch):
    import subprocess
    import sys
    from metrideck.service.tray import ServiceTray
    service, fake, ep = fake_service
    seen = {}
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(cmd=cmd, kw=kw))
    tray = ServiceTray(service, QApplication.instance())
    try:
        assert tray._desk.isEnabled()
        tray._desk.trigger()
    finally:
        tray.close()
    assert seen["cmd"][1:] == ["-m", "metrideck.desk"]
    assert os.path.basename(seen["cmd"][0]).lower() in ("pythonw.exe", os.path.basename(sys.executable).lower())
    assert seen["kw"]["stdin"] is subprocess.DEVNULL


def test_reads_settings_once_on_startup_only(made):
    """A full read takes ~25 s on the real scope: never on every status flip (a share client's every call
    made the scope briefly unusable and so re-read 20 times for 20 calls). The worker re-reads after real
    hand-overs and reconnects by itself."""
    win, w, cfg = made
    w.status_changed.emit(GREEN)
    w.status_changed.emit(AMBER)
    w.status_changed.emit(GREEN)
    w.status_changed.emit(RED_USB)
    w.status_changed.emit(GREEN)
    assert w.calls.count("read_settings") == 1


def test_status_emitted_before_the_window_connected_is_not_lost(qtbot):
    """A real worker's first poll can finish while the window is still being built (found on hardware)."""
    w = StubWorker()
    w.last_view = GREEN
    win = MainWindow(DeskConfig(), w)
    qtbot.addWidget(win)
    assert win.desk_status.color() == "green"


def test_opens_on_the_capture_tab(qtbot):
    win = MainWindow(DeskConfig(), StubWorker())
    qtbot.addWidget(win)
    assert win.tabs.currentIndex() == 0 and win.tabs.tabText(0) == "Waveforms"


# ---- final review ----------------------------------------------------------------------

def test_recoverable_scope_outage_keeps_capture_enabled(made):
    win, w, cfg = made
    scope_btn = QPushButton("cap")
    win.register_scope_control(scope_btn)
    w.status_changed.emit(RED_USB)
    assert win.desk_status.color() == "red" and scope_btn.isEnabled()


def test_close_shuts_the_worker_down_before_draining(made, monkeypatch):
    win, w, cfg = made
    order = []
    w.shutdown = lambda: order.append("worker")
    for name in ("capture_tab", "analyse_tab", "report_tab", "library_tab"):
        monkeypatch.setattr(getattr(win, name), "shutdown", lambda n=name: order.append(n))
    win.show()
    win.close()
    assert order[0] == "worker" and set(order[1:]) == {"capture_tab", "analyse_tab", "report_tab", "library_tab"}


def test_close_waits_for_a_scope_thread_that_will_not_stop(made, monkeypatch, qtbot):
    win, w, _cfg = made
    asks: list[bool] = []
    w.shutdown = lambda: asks.append(True) or len(asks) > 1
    drained: list[str] = []
    monkeypatch.setattr(win.instruments_page, "shutdown", lambda: drained.append("instruments_page"))
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: None)
    win.show()
    win.close()
    assert not win.isVisible() and drained == [] and len(asks) == 1
    until(qtbot, lambda: drained == ["instruments_page"])
    assert len(asks) == 2 and not win._close_timer.isActive()


def test_close_saves_a_capture_posted_before_it(made, qtbot):
    """A capture the worker finished just before the close is still queued: processed, then saved."""
    import threading
    win, w, cfg = made
    win.library.dir = cfg.path.parent / "caps"
    win.show()
    t = threading.Thread(target=lambda: w.captured.emit(make_capture(), {}, False))
    t.start()
    t.join()                                             # queued to the GUI thread, not delivered yet
    win.close()
    assert len(list(win.library.dir.glob("*.npz"))) == 1 and list(win.library.dir.glob("*.json"))


def test_close_asks_about_the_log_and_the_capture_before_it_stops_anything(made, monkeypatch, qtbot):
    """A log and a capture are both running, and the person agrees to stop the log but will not close over
    the capture: nothing has been stopped and nothing hidden, and the log is still logging. And the retry
    that follows an accepted close asks nothing a second time."""
    from metrideck.desk.window import CLOSE_DURING_CAPTURE, CLOSE_DURING_LOG

    from .test_log_tab import StubLogWorker

    win, w, cfg = made
    stub = StubLogWorker()
    win.log_worker = stub
    win.log_tab.use_worker(stub)
    stub.start_log(None, cfg.path.parent)                # the stub's own "a log is running"
    stub.calls.clear()
    win.show()
    w.status_changed.emit(GREEN)
    win.capture_tab.capture_button.click()               # ... and a capture in progress
    assert win.capture_tab.capture_in_progress()

    answers = iter([QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No])
    asked: list[str] = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a: asked.append(a[2]) or next(answers))
    win.close()

    assert asked == [CLOSE_DURING_LOG, CLOSE_DURING_CAPTURE]
    assert stub.calls == [], "the log was stopped on an answer that ended in closing nothing"
    assert stub.is_logging(), "the log was stopped, or its worker closed, over a declined close"
    assert win.isVisible(), "the window hid itself while the person was still saying no"
    assert not win._close_timer.isActive()
    assert "shutdown" not in w.calls

    # Asked again, and answered yes to both: the log is stopped, and the waiting that follows asks nothing
    # more - the window is hidden, the retry timer tries the close, and no third question appears.
    asked.clear()
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a: asked.append(a[2]) or QMessageBox.StandardButton.Yes)
    win.close()
    assert asked == [CLOSE_DURING_LOG, CLOSE_DURING_CAPTURE]
    assert stub.calls == ["stop_log"]
    assert not win.isVisible() and win._close_timer.isActive()

    stub._logging = False
    stub.finished.emit("stopped")
    qtbot.wait(1_500)                                    # the retry's turn
    assert asked == [CLOSE_DURING_LOG, CLOSE_DURING_CAPTURE], "a retry asked the person again"
    assert "shutdown" in stub.calls and "shutdown" in w.calls


def test_close_during_a_capture_asks_first(made, monkeypatch):
    win, w, cfg = made
    win.show()
    w.status_changed.emit(GREEN)
    win.capture_tab.capture_button.click()
    asked = []
    Btn = QMessageBox.StandardButton
    monkeypatch.setattr(QMessageBox, "question", lambda *a: asked.append(a) or Btn.No)
    win.close()
    assert win.isVisible() and "shutdown" not in w.calls
    assert asked[0][2] == "A capture or a recording download is in progress — close anyway? It will be discarded."
    assert asked[0][3] == Btn.Yes | Btn.No and asked[0][4] == Btn.No
    monkeypatch.setattr(QMessageBox, "question", lambda *a: Btn.Yes)
    win.close()
    assert not win.isVisible() and "shutdown" in w.calls


def test_no_question_on_close_after_the_capture_finished(made, monkeypatch):
    win, w, cfg = made
    win.show()
    w.status_changed.emit(GREEN)
    win.capture_tab.capture_button.click()
    w.capture_finished.emit(False, "cancelled")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: pytest.fail("asked"))
    win.close()
    assert not win.isVisible()


def test_light_theme_trace_colours(made):
    from metrideck.desk import plot
    win, w, cfg = made
    win.capture_tab.view.show_capture(make_capture())
    dark = {ch: c.opts["pen"].color().name() for ch, c in win.capture_tab.view.curves.items()}
    win.set_theme("light")
    light = {ch: c.opts["pen"].color().name() for ch, c in win.capture_tab.view.curves.items()}
    assert dark == {1: "#f2c744", 2: "#3fc1f5"}
    assert light == {1: plot.CH_COLOURS_LIGHT[1], 2: plot.CH_COLOURS_LIGHT[2]}
    assert all(dark[ch] != light[ch] for ch in dark)
    assert win.analyse_tab.view.colours == plot.CH_COLOURS_LIGHT
    assert win.analyse_tab._colours == plot.CH_COLOURS_LIGHT
    win.set_theme("dark")
    assert win.analyse_tab._colours[1] == "#f2c744"


def test_menus_shortcuts_and_busy_indicator(made):
    win, w, cfg = made
    lines = "\n".join(win.shortcut_lines())
    for key in ("Space", "Ctrl+E", "Ctrl+R", "Ctrl+1", "F1"):
        assert key in lines, key
    tops = [a.text().replace("&", "") for a in win.menuBar().actions()]
    assert tops == ["File", "Capture", "Analyse", "View", "Help"]
    w.busy.emit(True)
    assert not win.busy_bar.isHidden()
    w.busy.emit(False)
    assert win.busy_bar.isHidden()

def test_single_key_shortcuts_leave_lists_and_combos_alone(made):
    """L, F and Space type ahead in a focused table or combo box instead of starting Live / Fit / Capture."""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent

    win, w, cfg = made

    def overridden(widget, key, text, mods=Qt.NoModifier):
        ev = QKeyEvent(QEvent.ShortcutOverride, key, mods, text)
        ev.ignore()                                  # as QShortcutMap sends it
        QApplication.sendEvent(widget, ev)
        return ev.isAccepted()

    assert overridden(win.library_tab.captures_table, Qt.Key_L, "l")
    assert overridden(win.library_tab.captures_table.viewport(), Qt.Key_Space, " ")
    assert not overridden(win.capture_tab.live_button, Qt.Key_L, "l")        # a button: L still means Live
    assert not overridden(win.library_tab.captures_table, Qt.Key_O, "\x0f", Qt.ControlModifier)


def test_no_busy_bar_beside_the_capture_progress(made):
    win, w, cfg = made
    w.progress.emit(1, 10)
    w.busy.emit(True)
    assert win.busy_bar.isHidden()


def test_a_closed_combo_leaves_space_to_capture(made):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    win, w, cfg = made
    ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Space, Qt.NoModifier, " ")
    ev.ignore()
    QApplication.sendEvent(win.capture_tab.points_combo, ev)
    assert not ev.isAccepted()


def test_space_ticks_a_focused_check_box(made):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QKeyEvent
    win, w, cfg = made
    ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Space, Qt.NoModifier, " ")
    ev.ignore()
    QApplication.sendEvent(win.capture_tab.gen_on, ev)
    assert ev.isAccepted()


# ---- review round: the close and the settings file -------------------------------------------

def test_a_theme_that_cannot_be_saved_is_reported(made, monkeypatch):
    win, w, cfg = made

    def boom():
        raise OSError("the settings file is locked")
    monkeypatch.setattr(cfg, "save", boom)
    win.set_theme("light")
    assert cfg.theme == "light"                          # the theme is shown
    assert "locked" in win.statusBar().currentMessage()  # but the user is told it was not saved


def test_close_reports_a_failed_export(made, monkeypatch):
    """The export's result is delivered while the window closes: a failed export is not swallowed."""
    import time
    from PySide6.QtCore import Qt
    from metrideck.desk import report_tab as report_tab_mod

    win, w, cfg = made
    win.library.save_capture(make_capture(), name="x", settings={})
    win.report_tab.refresh()
    win.lister.wait()
    win.report_tab.capture_list.item(0).setCheckState(Qt.Checked)
    assert win.report_tab.export_button.isEnabled()

    def boom(*a, **k):
        time.sleep(0.3)                              # the export is still running when the window closes
        raise OSError("no space left on the disk")
    monkeypatch.setattr(report_tab_mod, "export_report", boom)
    asked = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: asked.append(a))
    win.show()
    win.report_tab.export()
    win.close()
    assert asked and "no space left" in asked[0][2]


# ---- colour ------------------------------------------------------------------------------------

def _tint(state, dark):
    from metrideck import colours as c
    return f"DeskStatusBar {{ background-color: {c.blend(c.trace(state, dark), c.WINDOW[dark], c.APP_TINT)}; }}"


def _ch1_title(win):
    from PySide6.QtWidgets import QGroupBox
    return next(b for b in win.capture_tab.findChildren(QGroupBox) if b.title() == "CH1").styleSheet()


def test_status_bar_colours_follow_state(made):
    from PySide6.QtCore import Qt
    from metrideck import colours
    win, w, cfg = made
    sb = win.desk_status
    assert sb.testAttribute(Qt.WA_StyledBackground)
    for view, state in ((GREEN, "green"), (AMBER, "amber"), (RED_SVC, "red")):
        w.status_changed.emit(view)
        assert colours.text(state, True) in sb._text.styleSheet()
        assert sb.styleSheet() == _tint(state, True)
    assert colours.text("red", True) in sb.override_button.styleSheet()


def test_status_after_switch_to_light(made):
    from metrideck import colours
    win, w, cfg = made
    win.set_theme("light")
    w.status_changed.emit(AMBER)
    sb = win.desk_status
    assert "#8a5a00" in sb._text.styleSheet() and sb.styleSheet() == _tint("amber", False)
    assert colours.text("red", False) in sb.override_button.styleSheet()


def test_starts_in_light(qtbot, tmp_path):
    from metrideck.desk import capture_tab as ct
    cfg = DeskConfig(path=tmp_path / "cfg.json", theme="light")
    win = MainWindow(cfg, StubWorker())
    qtbot.addWidget(win)
    try:
        win.worker.status_changed.emit(GREEN)
        assert "#8a6500" in _ch1_title(win)
        assert "#186a3a" in win.desk_status._text.styleSheet()
        assert win.capture_tab.capture_button.styleSheet() == ct.capture_style(False)
        assert win.library_tab._dark is False and win.analyse_tab._dark is False
    finally:
        apply_dark(QApplication.instance())


def test_theme_round_trip(made):
    win, w, cfg = made
    w.status_changed.emit(GREEN)
    assert "#f2c744" in _ch1_title(win) and "#5cd06a" in win.desk_status._text.styleSheet()
    win.set_theme("light")
    assert "#8a6500" in _ch1_title(win) and "#186a3a" in win.desk_status._text.styleSheet()
    assert win.library_tab._dark is False
    win.set_theme("dark")
    assert "#f2c744" in _ch1_title(win) and "#5cd06a" in win.desk_status._text.styleSheet()
    assert win.library_tab._dark is True and win.capture_tab._dark is True


def test_copy_diagnostics_reports_missing_service(made):
    win, worker, _ = made
    worker.status_changed.emit(RED_SVC)
    win.copy_diagnostics()
    assert "Connection: service unavailable" in QApplication.clipboard().text()


@pytest.mark.parametrize("width,height", [(1024, 576), (870, 520)])
def test_primary_controls_visible_on_compact_desktops(qtbot, made, width, height):
    win, _, _ = made
    win.show()
    win.resize(width, height)
    qtbot.waitUntil(lambda: win.width() == width and win.height() == height)
    for tab, controls in (
        (win.instruments_page, (win.capture_tab.capture_button, win.capture_tab.live_button,
                                win.capture_tab.save_frame_button)),
        (win.analyse_tab, (win.analyse_tab.capture_combo, win.analyse_tab.run_button)),
    ):
        win.tabs.setCurrentWidget(tab)
        qtbot.waitUntil(lambda: all(widget.visibleRegion().boundingRect() == widget.rect() for widget in controls))


def test_help_user_guide_uses_packaged_resource(made, monkeypatch):
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QTextBrowser
    from metrideck.desk import window as win_mod

    win, _, _ = made
    help_action = next(a for a in win.menuBar().actions() if a.text().replace("&", "") == "Help")
    labels = [a.text().replace("&", "") for a in help_action.menu().actions()]
    assert "User guide" in labels

    dlg = win.show_help()
    try:
        browser = dlg.findChild(QTextBrowser)
        assert browser is not None
        text = browser.toPlainText()
        assert "metrideck --demo" in text
        assert "WinUSB" in text
        assert "Copy diagnostics" in text
        assert "Rollback WinUSB driver" in text
    finally:
        dlg.close()

    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    win._open_help_in_browser()
    assert len(opened) == 1
    assert opened[0].isLocalFile()
    assert opened[0].toLocalFile().endswith("help.html")
    assert win_mod._help_file_path().is_file()


def test_help_copy_in_the_temp_folder_is_named_for_metrideck(monkeypatch, tmp_path):
    # used when the package has no help.html beside it (a zipped install): the copy is written to the temp folder
    from metrideck.desk import window as win_mod
    from metrideck.records.report import app_version
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(win_mod, "__file__", str(tmp_path / "nowhere" / "window.py"))
    monkeypatch.setattr(win_mod.tempfile, "gettempdir", lambda: str(folder))
    path = win_mod._help_file_path()
    assert path == folder / f"metrideck_help_{app_version()}.html"
    assert "WinUSB" in path.read_text(encoding="utf-8")


def test_desk_status_bar_keeps_height_when_buttons_toggle(made, qtbot):
    win, _, _ = made
    win.setFixedSize(1024, 700)
    win.show()
    QApplication.processEvents()
    central_h = win.centralWidget().height()
    bar_h = win.statusBar().height()
    desk_h = win.desk_status.height()

    win.desk_status.set_state("amber", "In use by notebook (PID 99)", buttons=True)
    QApplication.processEvents()
    assert win.desk_status.ask_button.isVisible() and win.desk_status.override_button.isVisible()
    assert win.centralWidget().height() == central_h
    assert win.statusBar().height() == bar_h
    assert win.desk_status.height() == desk_h

    win.desk_status.set_state("green", "Free", buttons=False)
    QApplication.processEvents()
    assert not win.desk_status.ask_button.isVisible() and not win.desk_status.override_button.isVisible()
    assert win.centralWidget().height() == central_h
    assert win.statusBar().height() == bar_h
    assert win.desk_status.height() == desk_h


def test_bench_status_follows_sidebar_order(made, qtbot):
    win, worker, _ = made
    win.show()
    fluke199c = InstrumentConfig("fluke199c", "fluke199c", "COM8")
    add_meters(win, FLUKE, fluke199c)                        # the list: 123, 199C; a service-only 190 comes after
    slot = {"id": "fluke190", "model": "fluke190", "port": "COM9", "state": "closed", "error": None,
            "identity": None, "holder": None, "since": None, "waiting": [], "retiring": False}
    worker.service_status.emit({"instruments": {"fluke190": slot}, "usb": "ok", "holder": None, "clients": []})
    qtbot.waitUntil(lambda: "fluke190" in win.meters_page.panels, timeout=5000)
    win.instruments_page.select(BENCH)
    text = win._shown_status().text
    assert text.index("Fluke 199C") < text.index("Fluke 190")


# ---- math: one DeviceMath for every page and the Log tab ---------------------------------------------------

def test_one_device_math_is_shared_by_every_page_and_the_log_worker(made):
    win, _w, cfg = made
    mul = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
    sub = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}
    add_meters(win, FLUKE)
    meter = win.meters_page.panels[FLUKE.id]
    shared = win.device_math
    assert win.capture_tab.math_keeper._device_math is shared      # the very same object everywhere
    assert meter.math_keeper._device_math is shared
    assert win.log_worker._math_for.__self__ is shared
    assert win.instruments_page._device_math is shared
    assert win.meters_page._device_math is shared
    for view, device in ((win.capture_tab.view, "hantek"), (meter.view, FLUKE.id)):
        new = [mul]
        view.set_math(new)
        view.math_changed.emit(new)
        assert cfg.math[device] == [mul]                            # kept in the desk config the window owns
        assert DeskConfig.load(cfg.path).math[device] == [mul]      # and saved with it
    assert win.log_worker._math_for("hantek") == [mul] and win.log_worker._math_for(FLUKE.id) == [mul]
    meter.view.set_math([sub])
    meter.view.math_changed.emit([sub])
    assert win.log_worker._math_for(FLUKE.id) == [sub] and win.log_worker._math_for("hantek") == [mul]
    # a panel built later (the list reloaded) starts from the device's setup
    add_meters(win, FLUKE, InstrumentConfig("fluke123b", "fluke123", "COM7"))
    for panel in (*win.instruments_page.panels.values(), *win.meters_page.panels.values()):
        assert panel.math_keeper._device_math is shared         # every page, the new panels too
    assert win.meters_page.panels[FLUKE.id].view.math() == [sub]
    assert win.meters_page.panels["fluke123b"].view.math() == []


def test_page_math_edit_syncs_analyse_report_and_bench_and_survives_analyse_edit(made, qtbot):
    from metrideck.records.library import reload
    win, w, cfg = made
    mul = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
    neg = {"id": "M2", "expr": {"op": "neg", "args": [{"ch": 1}]}}
    cap = make_capture()
    rec = win.library.save_capture(cap, name="cap1", settings={})
    win.capture_tab.view.show_capture(cap)
    win.capture_tab.math_keeper.show(cap, rec)
    win.analyse_tab.show_record(rec)
    qtbot.waitUntil(lambda: win.analyse_tab._cap is not None)

    # Edit on the Hantek page: adds M1
    win.capture_tab.view.edit_math([mul])
    assert reload(rec).math == [mul]
    assert win.analyse_tab.view.math() == [mul]
    assert win.analyse_tab._rec.math == [mul]

    # Subsequent edit in Analyse (adding M2) keeps M1 from the page edit
    win.analyse_tab.view.edit_math([mul, neg])
    assert reload(rec).math == [mul, neg]
