"""Qt objects must only ever be destroyed on the GUI thread.

The desk suite hung (found with cdb on a stuck pytest): closed windows are reference cycles (lambdas that
capture `self`), so only Python's cyclic GC frees them, and the GC runs on whichever thread happens to
allocate. A service, subscription or worker thread then destroyed a QObject while the GUI thread held the
GIL: one waited for Qt's signal-slot mutex, the other for the GIL - forever. Scope Desk (and the tests)
therefore disable automatic GC and collect on the GUI thread only."""
import gc
import os
import threading
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from hantek_dso2000.desk.config import DeskConfig  # noqa: E402
from hantek_dso2000.desk.window import MainWindow, collect_garbage_on_gui_thread  # noqa: E402

from .test_window import StubWorker  # noqa: E402


def _closed_window_garbage(tmp_path):
    """A window closed and deleted the way pytest-qt does it, nobody referring to it any more; returns a weak
    reference to its (Python-owned) worker QObject and the threads that worker gets destroyed on."""
    worker = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "c.json", captures_dir=tmp_path / "caps",
                                reports_dir=tmp_path / "reps"), worker)
    died_on = []
    worker.destroyed.connect(lambda *_: died_on.append(threading.current_thread().name), Qt.DirectConnection)
    win.close()
    win.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    ref = weakref.ref(worker)
    del win, worker
    return ref, died_on


def test_a_closed_window_is_cyclic_garbage(qtbot, tmp_path):
    ref, died_on = _closed_window_garbage(tmp_path)
    assert ref() is not None                 # reference counting alone never frees it
    gc.collect()
    QApplication.processEvents()
    assert ref() is None and died_on == ["MainThread"]


def test_background_threads_never_collect_qt_garbage(qtbot, tmp_path):
    ref, died_on = _closed_window_garbage(tmp_path)

    def allocate():                          # enough container allocations for a full automatic collection
        junk = []
        for i in range(300_000):
            junk.append([i])
            if len(junk) > 1000:
                junk.clear()
    t = threading.Thread(target=allocate, name="background")
    t.start()
    t.join()
    assert died_on == [] and ref() is not None
    gc.collect()                             # what the tests' teardown (and the app's timer) do, on the GUI thread
    QApplication.processEvents()
    assert died_on == ["MainThread"]


def test_app_collects_on_the_gui_thread(qtbot):
    was = gc.isenabled()
    gc.enable()
    try:
        keeper = collect_garbage_on_gui_thread(QApplication.instance(), interval_ms=10)
        assert not gc.isenabled()
        box = []
        box.append(box)                      # cyclic garbage
        ref = weakref.ref(_Probe(box))
        del box
        junk = [[] for _ in range(2000)]       # enough live allocations for the timer to collect
        qtbot.waitUntil(lambda: ref() is None, timeout=2000)
        del junk
        keeper.stop()
    finally:
        (gc.enable if was else gc.disable)()


class _Probe:
    def __init__(self, cycle):
        self.cycle = cycle
        cycle.append(self)
