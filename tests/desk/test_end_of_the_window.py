"""The end of the main window while a thread of it is still at work: neither the program nor the tests may hang. Qt waits
for the threads of a pool when it deletes the pool; if it did so with Python's lock held, they could never finish."""
from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

pytest.importorskip("PySide6")

from metrideck.desk.library import Library  # noqa: E402
from metrideck.desk.listing import CaptureLister  # noqa: E402

DELETED_WHILE_LISTING = """
import faulthandler, sys, time
faulthandler.dump_traceback_later(40, exit=True)            # (it needs no lock, unlike any other limit)
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication
from desk.test_window import StubWorker
from metrideck.desk.config import DeskConfig
from metrideck.desk.window import MainWindow

app = QApplication([])
win = MainWindow(DeskConfig(path=Path(sys.argv[1]) / "cfg.json"), StubWorker())
assert win.lister.wait()
started = []

def slow():
    started.append(1)
    for _ in range(50):
        time.sleep(0.01)                                    # each one needs Python's lock again
    return []
win.library.list_captures = win.lister.library.list_captures = slow
win.lister.refresh()
while not started:
    time.sleep(0.01)
win.deleteLater()
QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
print("deleted", flush=True)
import os
os._exit(0)
"""


def test_it_is_deleted_while_the_captures_are_listed(tmp_path):
    p = subprocess.run([sys.executable, "-c", DELETED_WHILE_LISTING, str(tmp_path)], capture_output=True, text=True, timeout=90,
                       env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))})
    assert "deleted" in p.stdout, p.stderr[-3000:]


def test_nothing_is_listed_after_the_end(qtbot, tmp_path):
    """Also not the listing that was asked for while the last one ran."""
    library, calls, go = Library(tmp_path), [], threading.Event()

    def listing():
        calls.append(1)
        go.wait(10)
        return []
    library.list_captures = listing
    lister = CaptureLister(library)
    lister.refresh()
    qtbot.waitUntil(lambda: calls == [1])
    lister.refresh()                                        # after the one that runs
    go.set()
    lister.shutdown()
    qtbot.wait(100)                                         # its result arrives now
    lister.refresh()
    qtbot.wait(100)
    assert calls == [1] and not lister.busy()
