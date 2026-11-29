"""Capture listing runs off the GUI thread, shared and coalesced by the three tabs (Qt offscreen)."""
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QTimer  # noqa: E402

from hantek_dso2000.desk.config import DeskConfig  # noqa: E402
from hantek_dso2000.desk.library import Library  # noqa: E402
from hantek_dso2000.desk.window import MainWindow  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_window import GREEN, StubWorker  # noqa: E402


@pytest.fixture
def slow_win(qtbot, tmp_path, monkeypatch):
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps", reports_dir=tmp_path / "reps")
    Library(cfg.captures_dir).save_capture(make_capture(), name="first", settings={})
    calls = []
    real = Library.list_captures

    def slow(self):
        calls.append(threading.current_thread() is threading.main_thread())
        time.sleep(0.3)
        return real(self)
    monkeypatch.setattr(Library, "list_captures", slow)
    win = MainWindow(cfg, StubWorker())
    qtbot.addWidget(win)
    win.worker.status_changed.emit(GREEN)
    return win, calls


def test_listing_never_blocks_the_gui_thread(slow_win, qtbot):
    win, calls = slow_win
    ticks = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start(20)
    t0 = time.monotonic()
    win.library_tab.refresh()
    win.analyse_tab.refresh()
    win.report_tab.refresh()
    assert time.monotonic() - t0 < 0.1
    qtbot.waitUntil(lambda: win.library_tab.captures_table.rowCount() == 1, timeout=5000)
    qtbot.waitUntil(lambda: win.report_tab.capture_list.count() == 1, timeout=5000)
    qtbot.waitUntil(lambda: win.analyse_tab.capture_combo.count() == 2, timeout=5000)
    timer.stop()
    assert len(ticks) >= 5
    assert calls and not any(calls)                    # never on the GUI thread


def test_refreshes_are_coalesced(slow_win, qtbot):
    win, calls = slow_win
    win.lister.wait()
    calls.clear()
    rec = win.library.save_capture(make_capture(), name="second", settings={})
    win.capture_tab.capture_saved.emit(rec)            # all three tabs ask for a listing
    win.tabs.setCurrentWidget(win.report_tab)
    win.tabs.setCurrentWidget(win.library_tab)
    win.lister.wait()
    assert len(calls) <= 2
    assert win.library_tab.captures_table.rowCount() == 2
    assert win.report_tab.capture_list.count() == 2
    assert win.analyse_tab.capture_combo.count() == 3
