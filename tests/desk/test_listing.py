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
from freescope.desk.library import Library, capture_fingerprint  # noqa: E402
from freescope.desk import library as lib_mod  # noqa: E402
from freescope.desk import listing as listing_mod  # noqa: E402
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


def _fp_manifest(lib: Library, npz, name: str = "x.npz", cap: Capture | None = None, **extra) -> None:
    cap = cap or make_capture()
    lib.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:20", skipped={},
                                  captured={"hantek": name},
                                  captured_fp={"hantek": capture_fingerprint(npz, cap.timestamp)}, **extra))


def _away(tmp_path, cap: Capture | None = None):
    """The capture a manifest was written for, kept outside the library (the original was deleted)."""
    (tmp_path / "away").mkdir(exist_ok=True)
    mine = tmp_path / "away" / "original.npz"
    (cap or make_capture()).save(mine)
    return mine


def _replacement(cap: Capture | None = None) -> Capture:
    """The same instant and the same channels as make_capture, different samples: an unrelated capture."""
    original = cap or make_capture()
    traces = {ch: replace(tr, volts=tr.volts + 0.5) for ch, tr in original.traces.items()}
    return Capture(traces, True, original.timestamp)


def _listed(lib: Library) -> dict:
    records = {r.npz.name: r for r in lib.list_captures()}
    _group_notes(lib, list(records.values()))
    return records


def test_new_manifest_matches_by_capture_identity_not_by_name(tmp_path):
    lib = Library(tmp_path / "lib")
    _fp_manifest(lib, _away(tmp_path))
    _other_capture(19).save(lib.dir / "x.npz")                # same name, another capture: no match
    make_capture().save(lib.dir / "z.npz")                    # another name, the same capture: a match
    by_name = _listed(lib)
    assert by_name["x.npz"].hint_group is None
    assert by_name["z.npz"].hint_group is not None and by_name["z.npz"].hint_group["id"] == GROUP["id"]
    assert by_name["z.npz"].group is None


def test_same_name_same_timestamp_replacement_gets_no_hint(tmp_path):
    lib = Library(tmp_path / "lib")
    _fp_manifest(lib, _away(tmp_path))
    _replacement().save(lib.dir / "x.npz")                    # same basename, same instant, other samples
    assert _listed(lib)["x.npz"].hint_group is None


def test_unreadable_capture_matches_nothing(tmp_path, monkeypatch):
    lib = Library(tmp_path / "lib")
    _fp_manifest(lib, _away(tmp_path))
    make_capture().save(lib.dir / "x.npz")                    # it IS the capture ...
    listing_mod._FINGERPRINTS.clear()

    def refuse(npz):
        raise OSError("locked")
    monkeypatch.setattr(lib_mod, "_read_head", refuse)       # ... but it cannot be read
    assert _listed(lib)["x.npz"].hint_group is None           # no basename fallback for a fingerprinted entry


def test_entry_without_fingerprint_is_a_name_hint_only(tmp_path):
    """A fingerprint that could not be computed when the manifest was written leaves a basename entry."""
    lib = Library(tmp_path / "lib")
    lib.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:20", skipped={},
                                  captured={"hantek": "x.npz"}, captured_fp={}))
    make_capture().save(lib.dir / "x.npz")
    (rec,) = _listed(lib).values()
    assert rec.hint_group is not None and rec.group is None
    renamed = lib.rename(rec, "renamed")
    assert "group" not in json.loads(renamed.sidecar.read_text(encoding="utf-8"))


def test_fingerprints_are_read_only_for_candidates_and_once(tmp_path, monkeypatch):
    lib = Library(tmp_path / "lib")
    _fp_manifest(lib, _away(tmp_path))
    make_capture().save(lib.dir / "x.npz")                                      # candidate by name (genuine)
    _replacement().save(lib.dir / "elsewhere.npz")                              # candidate by instant
    for i in range(5):                                                          # standalone, other instants
        _other_capture(10 + i).save(lib.dir / f"solo{i}.npz")
    lib.save_capture(_other_capture(20), name="own", settings={})              # a valid sidecar, no group
    lib.save_capture(make_capture(), name="grouped", settings={}, group=GROUP)  # group from its own sidecar
    listing_mod._FINGERPRINTS.clear()
    reads = []
    real = lib_mod._read_head
    monkeypatch.setattr(lib_mod, "_read_head", lambda npz: reads.append(npz.name) or real(npz))
    _listed(lib)
    assert sorted(reads) == ["elsewhere.npz", "x.npz"]                          # candidates only
    reads.clear()
    _listed(lib)
    assert reads == []                                                          # unchanged files: cached


def test_unknown_save_time_fingerprint_matches_nothing(tmp_path):
    """Capture all could not fingerprint the file: the entry says so with an explicit null, and a replacement
    that was copied in under the same name gets no hint (a null is not a legacy basename entry)."""
    lib = Library(tmp_path / "lib")
    lib.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:20", skipped={},
                                  captured={"hantek": "x.npz"}, captured_fp={"hantek": None}))
    assert lib.group_manifest(GROUP["id"])["captured_fp"] == {"hantek": None}   # null survives the read
    _replacement().save(lib.dir / "x.npz")
    make_capture().save(lib.dir / "y.npz")
    by_name = _listed(lib)
    assert by_name["x.npz"].hint_group is None and by_name["y.npz"].hint_group is None


def test_unrelated_fingerprint_entry_does_not_block_a_legacy_hint(tmp_path):
    """Another manifest's fingerprinted entry shares this file's instant but not its identity; the legacy
    entry that names the file by basename still gives its hint."""
    lib = Library(tmp_path / "lib")
    other = dict(GROUP, id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    lib.write_group_manifest(dict(other, finished="2026-11-18T09:30:20", skipped={},
                                  captured={"hantek": "a.npz"},
                                  captured_fp={"hantek": capture_fingerprint(_away(tmp_path, _replacement()),
                                                                              make_capture().timestamp)}))
    lib.write_group_manifest(dict(GROUP, finished="2026-11-18T09:30:20", skipped={},
                                  captured={"hantek": "x.npz"}))                    # legacy: no captured_fp
    make_capture().save(lib.dir / "x.npz")
    assert _listed(lib)["x.npz"].hint_group["id"] == GROUP["id"]
