"""Capture listing runs off the GUI thread, shared and coalesced by the three tabs (Qt offscreen)."""
import json
import os
import threading
import time
from dataclasses import replace
from datetime import datetime

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QTimer  # noqa: E402

from freescope.desk.config import DeskConfig  # noqa: E402
from freescope.desk.library import Library, capture_digest  # noqa: E402
from freescope.desk.listing import _group_notes  # noqa: E402
from freescope.desk.window import MainWindow  # noqa: E402
from freescope.waveform import Capture  # noqa: E402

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


GROUP = {"id": "0f2c1a5b7d3e4f60a1b2c3d4e5f60718", "started": "2026-11-18T09:30:00",
         "instruments": ["hantek"]}


def _other_capture(day: int) -> Capture:
    """The same waveform as make_capture, taken on another day: a different capture."""
    return Capture(make_capture().traces, True, datetime(2026, 11, day, 8, 0, 0))


def test_inferred_group_is_not_persisted(tmp_path):
    lib = Library(tmp_path)
    old = lib.save_capture(make_capture(), name="x", settings={}, group=GROUP)
    lib.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:20", captured={"hantek": old.npz.name},
                                  skipped={}))
    name = old.npz.name
    old.npz.unlink()                                          # the capture is deleted; its manifest stays
    old.sidecar.unlink()
    _other_capture(19).save(lib.dir / name)                   # a different standalone file, same name, copied in
    listed = lib.list_captures()
    _group_notes(lib, listed)                                 # what the Library listing does
    (copy,) = listed
    assert copy.group is None                                 # Report's whole-group selection skips it
    renamed = lib.rename(copy, "renamed")
    assert renamed.group is None
    assert "group" not in json.loads(renamed.sidecar.read_text(encoding="utf-8"))


def _digest_manifest(lib: Library, npz) -> None:
    lib.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:20", skipped={},
                                  captured={"hantek": "x.npz"},
                                  captured_sha={"hantek": capture_digest(npz)}))


def test_new_manifest_matches_by_capture_identity_not_by_name(tmp_path):
    lib = Library(tmp_path / "lib")
    (tmp_path / "away").mkdir()
    mine = tmp_path / "away" / "original.npz"
    make_capture().save(mine)
    _digest_manifest(lib, mine)
    _other_capture(19).save(lib.dir / "x.npz")                # same name, another capture: no match
    make_capture().save(lib.dir / "z.npz")                    # another name, the same capture: a match
    by_name = {r.npz.name: r for r in lib.list_captures()}
    _group_notes(lib, list(by_name.values()))
    assert by_name["x.npz"].hint_group is None
    assert by_name["z.npz"].hint_group is not None and by_name["z.npz"].hint_group["id"] == GROUP["id"]
    assert by_name["z.npz"].group is None


def test_same_timestamp_different_capture_gets_no_hint(tmp_path):
    lib = Library(tmp_path / "lib")
    (tmp_path / "away").mkdir()
    mine = tmp_path / "away" / "original.npz"
    original = make_capture()
    original.save(mine)
    _digest_manifest(lib, mine)
    traces = {ch: replace(tr, volts=tr.volts + 0.5) for ch, tr in original.traces.items()}
    Capture(traces, True, original.timestamp).save(lib.dir / "y.npz")   # same instant, different samples
    (rec,) = lib.list_captures()
    assert rec.created == original.timestamp
    _group_notes(lib, [rec])
    assert rec.hint_group is None
