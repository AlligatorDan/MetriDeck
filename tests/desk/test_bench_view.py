"""The "All instruments" bench view: Capture all, one grouped record per instrument, one group manifest.

The pages are the real ones - `CaptureTab` and `FlukePanel` - driven by stub workers, so the records, the
group each carries at its one and only save, and the manifest the bench writes once every tag is resolved
are exactly what the shipping code produces. One test drives the real workers against the in-process service
of the service tests, where another client really holds the Hantek. Nothing opens a serial port or a service
process, and every wait is on a condition: the slow capture and the slow save are gates, not sleeps."""
from __future__ import annotations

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

from PySide6.QtCore import Qt, QTimer, Slot  # noqa: E402
from PySide6.QtWidgets import QMainWindow, QMessageBox  # noqa: E402

from metrideck.desk import capture_tab as capture_tab_module  # noqa: E402
from metrideck.desk import fluke_panel as fluke_module  # noqa: E402
from metrideck.desk.bench_view import BENCH_WAIT_S  # noqa: E402
from metrideck.desk.capture_tab import CaptureTab  # noqa: E402
from metrideck.config import DeskConfig  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.instruments_page import BENCH, InstrumentsPage  # noqa: E402
from metrideck.records.library import Library, capture_fingerprint  # noqa: E402
from metrideck.desk.meters_page import MetersPage  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402

from service.conftest import OTHER_PID  # noqa: E402
from metrideck.desk.worker import ScopeWorker  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402
from metrideck.instruments.registry import HANTEK, InstrumentConfig, instruments_path  # noqa: E402
from metrideck.service.client import RemoteTransport  # noqa: E402

from service import test_slots  # noqa: E402

from .conftest import make_capture  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_window import StubWorker  # noqa: E402

rig, no_link_pauses = test_slots.rig, test_slots.no_link_pauses
FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")
OTHER = InstrumentConfig("fluke123-2", "fluke123", "COM7")
ME = os.getpid()
HANTEK_AT = datetime(2026, 11, 18, 9, 30, 15)          # what the scope's fake capture says it was taken
METER_AT = datetime(2026, 11, 18, 9, 31, 20)           # and the meter's, a minute later


# ---- the workers the pages talk to -----------------------------------------------------------------

class HantekStub(StubWorker):
    """The scope's worker as the bench sees it: `request_capture` answers at once, not at all, or with a
    failure. Signals are delivered directly, the way a queued one would be on the GUI thread."""

    def __init__(self, answer: str = "now") -> None:
        super().__init__()
        self.answer = answer
        self.depths: list[int] = []
        self.failure: str | None = None
        self.capture_value = replace(make_capture(), timestamp=HANTEK_AT)

    @Slot(object)
    def request_capture(self, points) -> None:
        self.depths.append(int(points))
        if self.answer != "never":
            self._answer()

    def _answer(self) -> None:
        if self.failure is not None:
            self.capture_finished.emit(False, self.failure)
            return
        self.captured.emit(self.capture_value, {":TIMebase:SCALe": "1e-3", ":CHANnel1:SCALe": "0.5"}, False)
        self.capture_finished.emit(True, "")

    def cancel(self) -> None:
        self.calls.append("cancel")
        self.capture_finished.emit(False, "cancelled")


class FlukeStub(StubFlukeWorker):
    """A meter that answers at once, refuses, finds itself held, or stays mid-transfer until `finish`."""

    def __init__(self, instrument_id: str = "fluke123", answer: str = "now") -> None:
        super().__init__(instrument_id)
        self.answer = answer
        self.hold_waits: list[object] = []
        self.skipped: str | None = None             # answered with capture_skipped: the meter was not free
        self.rejected: str | None = None            # answered with capture_failed carrying the tag
        self.open_tags: list[object] = []
        self.capture_value = replace(make_capture(channels=(1, 2)), timestamp=METER_AT)

    @Slot(str, bool, object, object)
    def capture(self, channels: str, minmax: bool, tag: object = None, hold_wait_s: object = None) -> None:
        self.calls.append(f"capture {channels} minmax={minmax} hold={hold_wait_s}")
        self.hold_waits.append(hold_wait_s)
        if self.rejected is not None:
            self.capture_failed.emit(tag, self.rejected)
            return
        if self.skipped is not None:
            self.capture_skipped.emit(tag, self.skipped)
            return
        if self.answer == "never":
            self.open_tags.append(tag)              # a 15 s transfer: the answer comes later
            return
        self.captured.emit(self.capture_value, dict(self.capture_settings), tag)

    def finish(self) -> None:
        """The transfer is over at last: the traces arrive on their own, as any other result would."""
        tag = self.open_tags.pop(0)
        self.captured.emit(self.capture_value, dict(self.capture_settings), tag)


# ---- the bench, its two pages, and everything they said -------------------------------------------

class Desk:
    """`InstrumentsPage` (Waveforms) + `MetersPage` (Meters) with real `CaptureTab` and `FlukePanel`s."""

    def __init__(self, qtbot, page: InstrumentsPage, meters: MetersPage, library: Library, hantek: HantekStub,
                 win: MainWindow | None = None) -> None:
        self.qtbot, self.page, self.meters = qtbot, page, meters
        self.library, self.hantek, self.win = library, hantek, win
        self.tab = page.panels[HANTEK.id]
        self.bench = page.bench_page
        self.dones: list[tuple[str, object, object, object]] = []      # (instrument, tag, record, reason)
        self.messages: list[str] = []
        self.selections: list[str] = []
        self.bench.message.connect(self.messages.append)
        self.bench.selected.connect(self.selections.append)
        self.tab.bench_capture_done.connect(lambda *a: self.dones.append((HANTEK.id, *a)))
        for ident, panel in self.meters.panels.items():
            panel.bench_capture_done.connect(lambda *a, ident=ident: self.dones.append((ident, *a)))

    def panel(self, ident: str = FLUKE.id):
        return self.page.panels[ident] if ident in self.page.panels else self.meters.panels[ident]

    def worker(self, ident: str = FLUKE.id) -> FlukeStub:
        return self.meters.panels[ident].worker

    def dones_for(self, ident: str) -> list[tuple]:
        return [done for done in self.dones if done[0] == ident]

    def group_id(self) -> str | None:
        return None if self.bench.group is None else str(self.bench.group["id"])

    def manifest(self) -> dict | None:
        ident = self.group_id()
        return None if ident is None else self.library.group_manifest(ident)

    def files(self) -> set[str]:
        return {rec.npz.name for rec in self.library.list_captures()}

    def wait_for_manifest(self, timeout: int = 20000) -> dict:
        self.qtbot.waitUntil(lambda: self.manifest() is not None, timeout=timeout)
        return self.manifest()

    def reload(self) -> None:
        """Reload both MetersPage and InstrumentsPage after editing the instrument registry."""
        self.meters.reload()
        self.page.reload()

    def without(self, *idents: str) -> None:
        """Take meters out of the instrument list and reload, the way removing one does."""
        keep = [c for c in (FLUKE, OTHER) if c.id in self.meters.panels and c.id not in idents]
        instruments_path().write_text(json.dumps({"format": 1, "instruments": [
            {"id": c.id, "model": c.model, "port": c.port} for c in keep]}), encoding="utf-8")
        self.reload()

    def close(self) -> None:
        self.page.stop_workers()
        self.meters.stop_workers()
        self.meters.shutdown()
        self.page.shutdown()


@pytest.fixture
def make_desk(qtbot, tmp_path):
    """`make_desk(FLUKE, OTHER)` or `make_desk(FLUKE, window=True)`; everything is closed afterwards."""
    made: list[Desk] = []

    def make(*meters: InstrumentConfig, hantek: HantekStub | None = None, answer: str = "now",
             window: bool = False) -> Desk:
        instruments_path().write_text(json.dumps({"format": 1, "instruments": [
            {"id": c.id, "model": c.model, "port": c.port} for c in meters]}), encoding="utf-8")
        workers: list[FlukeStub] = []

        def make_worker(ident: str) -> FlukeStub:
            worker = FlukeStub(ident, answer)
            workers.append(worker)
            return worker

        hantek = HantekStub() if hantek is None else hantek
        if window:
            cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps",
                             reports_dir=tmp_path / "reports")
            win = MainWindow(cfg, hantek, make_fluke_worker=make_worker)
            qtbot.addWidget(win)
            page, meters_page, library = win.instruments_page, win.meters_page, win.library
        else:
            library = Library(tmp_path / "library")
            cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=library.dir,
                             reports_dir=tmp_path / "reports")
            tab = CaptureTab(hantek, library, lambda _w: None, lambda _w: None)
            qtbot.addWidget(tab)
            meters_page = MetersPage(library, cfg, make_worker)
            qtbot.addWidget(meters_page)
            page = InstrumentsPage(tab, library, meter_panels=meters_page.panels)
            qtbot.addWidget(page)
            meters_page.capture_saved.connect(lambda _rec: page.refresh_bench())
            meters_page.record_changed.connect(lambda _rec: page.refresh_bench())
            meters_page.settings_changed.connect(page.refresh_bench)
            meters_page.panel_leaving.connect(page.bench_page.instrument_leaving)
            meters_page.panel_closing.connect(page.bench_page.instrument_closing)
            meters_page.instruments_changed.connect(page.sync_bench)
            page.meter_selected.connect(meters_page.select)
            win = None
        desk = Desk(qtbot, page, meters_page, library, hantek, win)
        desk.workers = workers
        made.append(desk)
        return desk

    try:
        yield make
    finally:
        for desk in made:
            if desk.win is None or desk.win.isVisible():
                desk.close()


@pytest.fixture
def desk(qtbot, make_desk) -> Desk:
    return make_desk(FLUKE)


def _slot(ident: str, port: str, **kw) -> dict:
    public = dict.fromkeys(("id", "model", "port", "state", "error", "identity", "holder", "since",
                            "waiting", "retiring"))
    public.update({"id": ident, "model": "fluke123", "port": port, "state": "closed", "waiting": []})
    public.update(kw)
    return public


def _gate_first_save(monkeypatch, library: Library, entered: threading.Event, gate: threading.Event):
    """The first `save_capture` waits for the gate: a record being compressed while the window closes."""
    real = library.save_capture
    names: list[str] = []

    def slow(cap, **kwargs):
        names.append(str(kwargs.get("name")))
        if len(names) == 1:
            entered.set()
            assert gate.wait(20), "the test never opened the gate"
        return real(cap, **kwargs)
    monkeypatch.setattr(library, "save_capture", slow)
    return names


# ---- Capture all: one record per instrument, one group, one manifest --------------------------------

def test_unreadable_fingerprint_is_written_as_null(qtbot, desk, monkeypatch):
    """The fingerprint read fails: the entry is still written, with an explicit null (identity unknown)."""
    from metrideck.desk import bench_view
    monkeypatch.setattr(bench_view, "capture_fingerprint", lambda npz, created: None)
    desk.bench.capture_button.click()
    manifest = desk.wait_for_manifest()
    assert manifest["captured_fp"] == {HANTEK.id: None, FLUKE.id: None}
    assert set(manifest["captured"]) == {HANTEK.id, FLUKE.id}


def test_capture_all_one_record_per_instrument(qtbot, desk):
    desk.bench.capture_button.click()
    manifest = desk.wait_for_manifest()

    records = {rec.name: rec for rec in desk.library.list_captures()}
    assert sorted(records) == ["Capture 1", "Fluke 123 A+B"]           # each panel's own name and settings
    assert len(desk.files()) == 2                                      # one .npz each, no second save
    for rec in records.values():
        assert rec.group is not None and rec.group["id"] == manifest["id"]
        assert rec.group["started"] == manifest["started"]
        assert rec.group["instruments"] == [HANTEK.id, FLUKE.id]
    assert records["Capture 1"].created == HANTEK_AT                   # each keeps its own capture time
    assert records["Fluke 123 A+B"].created == METER_AT
    assert manifest["captured"] == {HANTEK.id: records["Capture 1"].npz.name,
                                    FLUKE.id: records["Fluke 123 A+B"].npz.name}
    assert manifest["captured_fp"] == {HANTEK.id: capture_fingerprint(records["Capture 1"].npz, HANTEK_AT),
                                       FLUKE.id: capture_fingerprint(records["Fluke 123 A+B"].npz, METER_AT)}
    assert manifest["skipped"] == {} and manifest["finished"]
    answered = {ident: [done[2] for done in desk.dones_for(ident)] for ident in (HANTEK.id, FLUKE.id)}
    for ident, records_out in answered.items():
        assert len(records_out) == 1 and records_out[0] is not None   # one answer, and it carried a record
    assert answered[HANTEK.id][0].npz == records["Capture 1"].npz
    assert answered[FLUKE.id][0].npz == records["Fluke 123 A+B"].npz

    # what each panel was asked for is its own capture: the scope's depth, the meter waiting for its lock
    assert desk.hantek.depths == [desk.tab.points()]
    assert desk.worker().hold_waits == [BENCH_WAIT_S]
    assert desk.messages[-1] == "Captured Hantek DSO2D15, Fluke 123"


def test_capture_all_runs_instruments_in_parallel(qtbot, make_desk):
    """Capture all launches every capturable instrument simultaneously in parallel, waits for all of them
    even if they finish out of order, and preserves deterministic bench order in the manifest & summary."""
    hantek = HantekStub(answer="never")
    desk = make_desk(FLUKE, OTHER, hantek=hantek, answer="never")
    for ident in (FLUKE.id, OTHER.id):
        worker = desk.worker(ident)
        worker.capture_value = replace(worker.capture_value, timestamp=datetime(2026, 11, 18, 9, 32))

    desk.bench.capture_button.click()
    # All three instruments are requested simultaneously (in parallel, not one by one)
    qtbot.waitUntil(
        lambda: bool(hantek.depths) and bool(desk.worker(FLUKE.id).open_tags) and bool(desk.worker(OTHER.id).open_tags),
        timeout=5000,
    )
    assert set(desk.bench._outstanding) == {HANTEK.id, FLUKE.id, OTHER.id}

    # Complete out of order (OTHER -> FLUKE -> HANTEK); manifest & summary keep deterministic bench order
    desk.worker(OTHER.id).finish()
    desk.worker(FLUKE.id).finish()
    assert desk.bench.running()
    hantek._answer()
    manifest = desk.wait_for_manifest()
    assert list(manifest["instruments"]) == [HANTEK.id, FLUKE.id, OTHER.id]
    assert set(manifest["captured"]) == {HANTEK.id, FLUKE.id, OTHER.id}
    assert len(desk.files()) == 3
    assert desk.messages[-1] == "Captured Hantek DSO2D15, Fluke 123, Fluke 123"


def test_a_lane_shows_its_instrument_and_its_last_capture(qtbot, desk):
    desk.page.set_status({"instruments": {FLUKE.id: _slot(FLUKE.id, "COM6", state="error",
                                                          error="could not open COM6: no meter")}}, ME)
    assert desk.bench.lanes[HANTEK.id].name.text() == "Hantek DSO2D15"
    assert desk.bench.lanes[FLUKE.id].name.text() == "Fluke 123"
    assert desk.bench.lanes[FLUKE.id].state.color == "red"
    assert "no meter" in desk.bench.lanes[FLUKE.id].status.text()
    assert desk.bench.lanes[FLUKE.id].plot is not desk.bench.lanes[HANTEK.id].plot

    desk.tab.populate({":TIMebase:SCALe": "1e-3", ":CHANnel1:SCALe": "0.5", ":TRIGger:EDGe:LEVel": "0.3"})
    desk.page.refresh_bench()
    hantek_line = desk.bench.lanes[HANTEK.id].settings_label.text()
    assert "s/div 1 ms" in hantek_line and "CH1 V/div 500 mV" in hantek_line    # the panel's own words

    desk.bench.capture_button.click()
    desk.wait_for_manifest()
    for ident in (HANTEK.id, FLUKE.id):
        assert desk.bench.lanes[ident].plot.curves, f"{ident}'s lane shows no capture"


def test_clicking_a_lane_selects_that_instrument(qtbot, desk):
    meter_clicks: list[str] = []
    desk.page.meter_selected.connect(meter_clicks.append)
    desk.bench.lanes[FLUKE.id].name.click()
    assert desk.selections == [FLUKE.id]
    assert meter_clicks == [FLUKE.id]
    assert desk.meters.current() == FLUKE.id


def test_capture_all_waits_for_a_slow_capture(qtbot, make_desk):
    """A meter that takes 15 s after it has the lock: Capture all waits for it, without ever waiting itself."""
    desk = make_desk(FLUKE)
    worker = desk.worker()
    worker.answer = "never"                                   # the transfer, not the wait for the meter
    ticks = _heartbeat()
    started = time.monotonic()
    desk.bench.capture_button.click()
    assert time.monotonic() - started < 3                     # asked and returned: no blocking wait
    qtbot.waitUntil(lambda: desk.worker().hold_waits == [BENCH_WAIT_S], timeout=5000)
    assert desk.meters.capture_in_progress()                  # the window would ask before closing
    qtbot.waitUntil(lambda: ticks.n >= 5, timeout=5000)       # the GUI thread kept working while it ran
    assert desk.manifest() is None                            # nothing written: the group is not over
    assert desk.dones_for(FLUKE.id) == []
    ticks.timer.stop()

    worker.finish()                                           # the transfer is over at last
    manifest = desk.wait_for_manifest()
    assert set(manifest["captured"]) == {HANTEK.id, FLUKE.id}
    assert desk.files() and len(desk.files()) == 2
    assert len(desk.dones_for(FLUKE.id)) == 1


class _Ticks:
    def __init__(self) -> None:
        self.n = 0
        self.timer = QTimer()
        self.timer.setInterval(20)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def _tick(self) -> None:
        self.n += 1


def _heartbeat() -> _Ticks:
    """A GUI-thread timer: it only ticks while the GUI thread is free to run the event loop."""
    return _Ticks()


# ---- a run ends when every instrument has answered, not when the first one did (C1) ------------------

def test_a_run_is_still_running_after_its_first_instrument_captured(qtbot, desk):
    """One capture down is not the run being over: the bench still says it is running, its button stays
    locked across a status tick, a second Capture all cannot start over it, and closing still answers for
    the instrument that is mid-transfer."""
    desk.worker().answer = "never"                       # the meter is transferring for the whole test
    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(desk.dones_for(HANTEK.id)), timeout=10000)   # the scope's record landed

    assert desk.bench.running(), "the run counted itself over after one instrument"
    desk.bench.set_status({"instruments": {}}, ME)       # a status tick repaints every lane
    assert desk.bench.running(), "a status tick ended the run"
    assert not desk.bench.capture_button.isEnabled(), "Capture all could be clicked again mid-run"
    assert not desk.bench.note.text(), "it announced a run that is still going"
    desk.bench.capture()                                 # and it must not start a second one
    assert desk.hantek.depths == [desk.tab.points()], "the scope was asked twice: the run restarted"

    desk.close()                                         # closing answers for the meter, and writes the note
    manifest = desk.wait_for_manifest()
    assert set(manifest["captured"]) == {HANTEK.id}
    assert manifest["skipped"] == {FLUKE.id: "cancelled"}
    assert len(desk.dones_for(HANTEK.id)) == 1 and len(desk.dones_for(FLUKE.id)) == 1
    _note_matches_the_library(desk, manifest)


def test_a_failed_refresh_is_not_the_meter_s_answer_to_the_bench(qtbot, desk):
    """`failed` is not the answer to a Capture all request: the worker answers that with `capture_failed`.
    A refresh that went wrong on the way must not skip the meter and then save its capture ungrouped."""
    worker = desk.worker()
    worker.answer = "never"                              # the meter is mid-transfer when the refresh fails
    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(worker.hold_waits), timeout=10000)
    worker.failed.emit("lost connection to the scope service")    # something else the meter was doing

    assert desk.bench.running(), "a bare failure ended the run"
    assert desk.dones_for(FLUKE.id) == [], "a bare failure answered the meter's request"

    worker.finish()                                      # the capture lands after all
    manifest = desk.wait_for_manifest()
    assert manifest["captured"].get(FLUKE.id), f"the meter was skipped: {manifest['skipped']}"
    _note_matches_the_library(desk, manifest)


# ---- a capture already on its way when the bench stops owing it (C3) --------------------------------

def _note_matches_the_library(desk, manifest) -> None:
    """A run's note and the Library say the same thing: the grouped records the Library holds are exactly
    the ones the note names as captured - never a record for a run that listed that instrument as skipped."""
    grouped = {rec.npz.name for rec in desk.library.list_captures()
               if rec.group is not None and str(rec.group.get("id")) == str(manifest["id"])}
    assert grouped == set(manifest["captured"].values()), (
        f"the note captured {manifest['captured']} and skipped {manifest['skipped']}, "
        f"while the Library holds {sorted(grouped)}")


def _queued_capture(worker, panel) -> None:
    """The meter's traces come back as a queued result, the way they do from its own thread: they are on
    their way already, and it is the flush of a close (or of a removal) that delivers them to the panel."""
    worker.captured.disconnect()
    worker.captured.connect(panel._on_captured, Qt.QueuedConnection)


def _watch_base_close(monkeypatch):
    """A predicate that is true once the window's base `closeEvent` has run: it really finished closing,
    rather than only hiding itself to wait for a save or a meter thread."""
    base = QMainWindow.closeEvent
    done: list[bool] = []

    def close(self, event) -> None:
        done.append(True)
        base(self, event)
    monkeypatch.setattr(QMainWindow, "closeEvent", close)
    return lambda: bool(done)


def test_a_capture_on_its_way_at_close_is_counted_once(qtbot, monkeypatch, make_desk):
    """The meter's traces had already been sent when the window closed. The run's note and the Library must
    agree about it: the record is in both of them, and the instrument is not listed as skipped."""
    desk = make_desk(FLUKE, window=True)
    panel, worker = desk.panel(), desk.worker()
    worker.answer = "never"
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    closed = _watch_base_close(monkeypatch)
    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(desk.dones_for(HANTEK.id)), timeout=10000)   # the scope's record landed

    _queued_capture(worker, panel)
    worker.finish()                                      # posted, not delivered: the close starts now
    desk.win.close()
    manifest = desk.wait_for_manifest()
    qtbot.waitUntil(closed, timeout=10000)               # the hidden window really finished closing

    assert manifest["captured"].get(FLUKE.id), f"its capture was skipped: {manifest['skipped']}"
    assert len(desk.dones_for(FLUKE.id)) == 1
    _note_matches_the_library(desk, manifest)


def test_a_capture_on_its_way_when_a_panel_goes_is_counted_once(qtbot, make_desk):
    """The same, one instrument removed mid-flight instead of the whole window: what its panel had already
    been sent is still its answer, so the note names its record instead of skipping it."""
    desk = make_desk(FLUKE)
    panel, worker = desk.panel(), desk.worker()
    worker.answer = "never"
    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(desk.dones_for(HANTEK.id)), timeout=10000)

    _queued_capture(worker, panel)
    worker.finish()                                      # posted, not delivered: the removal starts now
    desk.without(FLUKE.id)
    manifest = desk.wait_for_manifest()

    assert manifest["captured"].get(FLUKE.id), f"its capture was skipped: {manifest['skipped']}"
    assert len(desk.dones_for(FLUKE.id)) == 1
    _note_matches_the_library(desk, manifest)


def test_a_late_capture_is_not_saved_into_a_run_that_already_skipped_it(qtbot, desk):
    """Where a capture cannot be waited for, the run answers for that instrument and a capture that turns up
    afterwards is an ordinary one: the Library never holds a grouped record for a run that listed that
    instrument as skipped."""
    worker = desk.worker()
    worker.answer = "never"
    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(worker.hold_waits), timeout=10000)
    desk.page.stop_workers()                             # closing: nothing more is asked or started
    desk.meters.stop_workers()
    panel = desk.meters.panels[FLUKE.id]
    panel.shutdown()                                     # the panel answers first, as the page's own close does
    desk.page.bench_page.shutdown()                      # and the run answers for the meter mid-transfer
    manifest = desk.wait_for_manifest()
    assert manifest["skipped"] == {FLUKE.id: "cancelled"}
    assert not panel.capture_in_progress()               # it owes the run nothing, and keeps no group for it

    worker.finish()                                      # the traces turn up, after the note was written
    qtbot.waitUntil(lambda: len(desk.library.list_captures()) == 2, timeout=10000)
    _note_matches_the_library(desk, manifest)
    assert desk.manifest() == manifest                   # the note of a finished run is not rewritten


# ---- a meter whose link is gone still answers (C2) ---------------------------------------------------

def test_a_meter_whose_link_is_gone_is_skipped_not_left_owing(qtbot, tmp_path):
    """A real `FlukeWorker` whose service link is gone, twice over: the second outage is not said again, but
    the Capture all request is still answered - or the run waits forever for an answer that will never come."""
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": FLUKE.id, "model": FLUKE.model, "port": FLUKE.port}]}), encoding="utf-8")
    library = Library(tmp_path / "caps")

    def gone(*_args, **_kwargs):
        raise DsoError("lost connection to the scope service")

    meter = FlukeWorker(FLUKE.id, connect=gone).start()
    tab = CaptureTab(HantekStub(), library, lambda _w: None, lambda _w: None)
    qtbot.addWidget(tab)
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=library.dir, reports_dir=tmp_path / "reports")
    meters_page = MetersPage(library, cfg, lambda _ident: meter)
    qtbot.addWidget(meters_page)
    page = InstrumentsPage(tab, library, meter_panels=meters_page.panels)
    qtbot.addWidget(page)
    try:
        panel = meters_page.panels[FLUKE.id]
        panel.refresh()                                  # its link is gone: the panel says so, once
        qtbot.waitUntil(lambda: panel.last_failure, timeout=10000)
        started = time.monotonic()
        page.bench_page.capture_button.click()
        meters_page.panels[FLUKE.id].refresh()           # a second outage: reported once, not twice
        qtbot.waitUntil(lambda: page.bench_page.manifest is not None, timeout=20000)
        taken = time.monotonic() - started
    finally:
        meter.shutdown()
        assert meter.qthread is None or meter.qthread.wait(5000)
        meters_page.shutdown()
        page.shutdown()

    manifest = page.bench_page.manifest
    assert taken < BENCH_WAIT_S, f"the run waited {taken:.1f} s on a meter that had already failed"
    assert set(manifest["captured"]) == {HANTEK.id}
    assert "scope service" in manifest["skipped"][FLUKE.id]
    records = library.list_captures()
    assert len(records) == 1 and records[0].name == "Capture 1"    # only the scope's record landed


# ---- the lanes keep up with their own panels (I2) ---------------------------------------------------

def test_the_bench_does_not_keep_a_removed_panel_alive(qtbot, desk):
    """The bench listens for its panels' one answer, but it must not be what keeps a page that left the bench
    alive: once its instrument is gone the bench has forgotten the panel - and a late answer of that panel's
    still counts, because the connection belongs to the panel, not to the bench's list."""
    panel = desk.panel()
    assert any(watched is panel for watched in desk.bench._watched)
    desk.without(FLUKE.id)
    assert not any(watched is panel for watched in desk.bench._watched), "the bench holds its removed panel"


def test_a_meter_panel_keeps_its_own_lane_up_to_date(qtbot, desk):

    """A lane shows what its panel shows, without the bench being asked: the meter reads its settings and
    saves a capture, and its lane follows both - and switching to the bench re-reads them anyway."""
    panel, worker = desk.panel(), desk.worker()
    lane = desk.bench.lanes[FLUKE.id]
    assert lane.settings_label.text() == "settings not read"

    worker.refresh()                                     # the panel reads the meter: its settings land
    assert "Timebase 1 ms/div" in lane.settings_label.text(), "the lane never heard about its panel's read"

    panel.capture_ab_button.click()                      # a normal capture, through the panel's own button
    qtbot.waitUntil(lambda: bool(lane.plot.curves), timeout=10000)
    assert len(desk.files()) == 1                        # and it is the panel's own save

    lane.set_settings("")                                # forget it: only a fresh read can put it back
    desk.page.select(BENCH)
    assert "Timebase 1 ms/div" in lane.settings_label.text(), "showing the bench did not re-read the lanes"


# ---- an instrument another program is holding (review focus 3) ---------------------------------------

def test_capture_all_skips_held_instrument(qtbot, tmp_path, rig, no_link_pauses):
    """pytest really holds the Hantek through the service: the meter is captured, the Hantek is skipped
    after about `BENCH_WAIT_S` of waiting for the lock, the manifest says who holds it, and the holder
    letting go later starts no capture of its own. The workers and the service are the real ones here - the
    service tests' bench, whose Hantek and meters are fakes, so nothing near USB or a real meter is opened."""
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")
    library = Library(tmp_path / "caps")
    scope = ScopeWorker().start()
    meters: list[FlukeWorker] = []

    def make_worker(ident: str) -> FlukeWorker:
        worker = FlukeWorker(ident).start()
        meters.append(worker)
        return worker

    tab = CaptureTab(scope, library, lambda _w: None, lambda _w: None)
    qtbot.addWidget(tab)
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=library.dir, reports_dir=tmp_path / "reports")
    meters_page = MetersPage(library, cfg, make_worker)
    qtbot.addWidget(meters_page)
    page = InstrumentsPage(tab, library, meter_panels=meters_page.panels)
    qtbot.addWidget(page)
    holder = RemoteTransport.connect(rig.ep, name="pytest", pid=OTHER_PID)     # a lifetime client: it holds it
    try:
        started = time.monotonic()
        page.bench_page.capture_button.click()
        qtbot.waitUntil(lambda: page.bench_page.manifest is not None, timeout=30000)
        taken = time.monotonic() - started
    finally:
        holder.close()
        for worker in [scope, *meters]:
            worker.shutdown()
            assert worker.qthread is None or worker.qthread.wait(5000)
        meters_page.shutdown()
        page.shutdown()

    assert BENCH_WAIT_S - 1 < taken < 15, f"the Hantek was given up after {taken:.1f} s"
    manifest = page.bench_page.manifest
    assert manifest["captured"].get(FLUKE.id), manifest          # the meter was captured after all
    assert "pytest" in manifest["skipped"][HANTEK.id]            # and the reason names who holds it
    records = library.list_captures()
    assert len(records) == 1 and records[0].client == "Fluke 123"
    assert records[0].group["id"] == manifest["id"]
    assert records[0].npz.name == manifest["captured"][FLUKE.id]
    assert rig.port.log, "the meter was never asked for anything"

    qtbot.wait(1500)                                             # longer than the wait it gave up after
    assert library.list_captures() == records                    # no capture arrives after the skip
    assert library.group_manifest(manifest["id"]) == manifest     # and the manifest was not rewritten


# ---- exactly one bench_capture_done per request, on every path ---------------------------------------

CASES = ["saved", "not granted", "meter refusal", "save failure", "cancelled",
         "panel removed mid-capture", "window closed while a save runs",
         "window closed after the first instrument has captured",
         "panel removed while its save is queued", "save slower than the close drain"]

EXPECTS = {
    "saved": ({HANTEK.id, FLUKE.id}, set()),
    "not granted": (set(), {HANTEK.id, FLUKE.id}),
    "meter refusal": ({HANTEK.id}, {FLUKE.id}),
    "save failure": (set(), {HANTEK.id, FLUKE.id}),
    "cancelled": ({FLUKE.id}, {HANTEK.id}),
    "panel removed mid-capture": ({HANTEK.id}, {FLUKE.id}),
    "window closed while a save runs": ({HANTEK.id, FLUKE.id}, set()),
    "window closed after the first instrument has captured": ({HANTEK.id}, {FLUKE.id}),
    "panel removed while its save is queued": ({HANTEK.id, FLUKE.id}, set()),
    "save slower than the close drain": ({HANTEK.id, FLUKE.id}, set()),
}


@pytest.mark.parametrize("case", CASES)
def test_bench_done_exactly_once_on_every_path(qtbot, monkeypatch, make_desk, case):
    desk = make_desk(FLUKE, window=case.startswith("window") or case.startswith("save slower"))
    panel, worker = desk.panel(), desk.worker()
    closed = None                           # set by the cases that close the window: did it really close?

    if case == "not granted":
        desk.hantek.failure = "scope busy: held by pytest (PID 4120)"
        worker.skipped = "meter busy: held by pytest (PID 4120)"
        desk.bench.capture_button.click()
    elif case == "meter refusal":
        worker.rejected = "QW 11 not valid in the meter's present state"
        desk.bench.capture_button.click()
    elif case == "save failure":
        def boom(_cap, **_kwargs):
            raise OSError("disk full")
        monkeypatch.setattr(desk.library, "save_capture", boom)
        desk.bench.capture_button.click()
    elif case == "cancelled":
        desk.hantek.answer = "never"
        desk.bench.capture_button.click()
        qtbot.waitUntil(lambda: bool(desk.hantek.depths), timeout=5000)
        desk.tab.cancel_button.click()                         # the panel's own Cancel, as any capture's
    elif case == "panel removed mid-capture":
        worker.answer = "never"
        desk.bench.capture_button.click()
        qtbot.waitUntil(lambda: bool(worker.open_tags), timeout=5000)
        desk.without(FLUKE.id)                                 # the instrument goes away mid-transfer
    elif case == "window closed while a save runs":
        entered, gate = threading.Event(), threading.Event()
        _gate_first_save(monkeypatch, desk.library, entered, gate)
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
        closed = _watch_base_close(monkeypatch)
        desk.bench.capture_button.click()
        qtbot.waitUntil(
            lambda: entered.is_set() and (bool(desk.dones_for(FLUKE.id)) or panel.saves_pending()),
            timeout=10000,
        )
        timer = threading.Timer(0.4, gate.set)     # the drain waits its full save timeout: the gate opens
        timer.start()                              # part way through it, and the close lands on the record
        desk.win.close()
        timer.join(10)
        assert closed(), "it closed before the capture it was waiting for had landed"
    elif case == "window closed after the first instrument has captured":
        worker.answer = "never"                    # the meter is mid-transfer when the window closes
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
        closed = _watch_base_close(monkeypatch)
        desk.bench.capture_button.click()
        qtbot.waitUntil(lambda: bool(desk.dones_for(HANTEK.id)), timeout=10000)
        assert desk.bench.running(), "the run called itself over after one instrument"
        desk.win.close()
    elif case == "panel removed while its save is queued":
        monkeypatch.setattr(fluke_module, "SAVE_WAIT_MS", 50)  # its own drain gives up: the save stays queued
        entered, gate = threading.Event(), threading.Event()
        _gate_first_save(monkeypatch, desk.library, entered, gate)
        panel.capture_ab_button.click()                        # a normal capture holds the panel's save thread
        qtbot.waitUntil(entered.is_set, timeout=10000)
        desk.bench.capture_button.click()
        qtbot.waitUntil(lambda: panel._bench_saving is not None, timeout=10000)   # the bench's save is queued
        desk.without(FLUKE.id)                                 # removed with a save still in its queue
        gate.set()
    else:                                                      # "saved", and the slow-save case
        if case == "save slower than the close drain":
            monkeypatch.setattr(capture_tab_module, "SAVE_WAIT_MS", 50)
            monkeypatch.setattr(fluke_module, "SAVE_WAIT_MS", 50)
            entered, gate = threading.Event(), threading.Event()
            _gate_first_save(monkeypatch, desk.library, entered, gate)
            monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
            closed = _watch_base_close(monkeypatch)
            desk.bench.capture_button.click()
            qtbot.waitUntil(
                lambda: entered.is_set() and (bool(desk.dones_for(FLUKE.id)) or panel.saves_pending()),
                timeout=10000,
            )
            desk.win.close()                                   # it gives up on the save and hides, waiting
            assert not closed(), "it closed while a capture was still being written"
            gate.set()                                         # and that save lands while it waits
        else:
            desk.bench.capture_button.click()

    captured, skipped = EXPECTS[case]
    manifest = desk.wait_for_manifest()
    if closed is not None:
        qtbot.waitUntil(closed, timeout=10000)     # the hidden window has finished closing, not just waited
    assert set(manifest["captured"]) == captured and set(manifest["skipped"]) == skipped
    # every instrument the run actually asked answered exactly once; one it never reached is answered for,
    # once, by the bench itself - and either way the run's note counts it exactly once
    asked = {HANTEK.id: bool(desk.hantek.depths), FLUKE.id: bool(worker.hold_waits)}
    for ident in (HANTEK.id, FLUKE.id):
        assert len(desk.dones_for(ident)) == (1 if asked[ident] else 0), \
            f"{case}: {ident} asked={asked[ident]} answered {desk.dones_for(ident)}"
        assert (ident in manifest["captured"]) + (ident in manifest["skipped"]) == 1
    assert {done[3] for done in desk.dones if done[2] is None} or captured   # every refusal says why
    grouped = {rec.npz.name for rec in desk.library.list_captures() if rec.group is not None}
    assert set(manifest["captured"].values()) == grouped   # the manifest matches the Library exactly
    assert set(manifest["captured"]) | set(manifest["skipped"]) == set(manifest["instruments"])
    assert not desk.bench.running()

    if case == "not granted":
        assert "held by pytest" in manifest["skipped"][HANTEK.id]
        assert "held by pytest" in manifest["skipped"][FLUKE.id]
    if case == "meter refusal":
        assert "not valid in the meter's present state" in manifest["skipped"][FLUKE.id]
    if case == "save failure":
        assert all("disk full" in reason for reason in manifest["skipped"].values())
    if case == "cancelled":
        assert manifest["skipped"][HANTEK.id] == "cancelled"
        assert "cancel" in desk.hantek.calls                   # the scope's transfer was given up as well
    if case == "panel removed mid-capture":
        assert manifest["skipped"][FLUKE.id] == "cancelled"
    if case in ("window closed while a save runs", "save slower than the close drain"):
        assert set(manifest["captured"]) == {HANTEK.id, FLUKE.id}  # both started in parallel and drained cleanly
        assert manifest["skipped"] == {}
        assert manifest["captured"][HANTEK.id] in desk.files()  # the save that was running is in the Library


def test_capture_all_delegates_input_selection_to_worker_regardless_of_cached_settings(qtbot, make_desk):
    """F5: Capture all does not rely on cached panel settings (which may be stale or empty): it always
    asks the worker to read QS inside the bench hold."""
    desk = make_desk(FLUKE)
    worker = desk.worker()
    worker.settings.emit({"A": "off", "B": "off"})
    desk.bench.capture_button.click()
    manifest = desk.wait_for_manifest()
    assert any(call == f"capture  minmax=False hold={BENCH_WAIT_S}" for call in worker.calls)
    assert manifest["captured"][FLUKE.id]

    # Direct request_bench_capture contract: refuses duplicate request while already capturing
    desk2 = make_desk(FLUKE, answer="never")
    panel = desk2.panel()
    answers = []
    panel.bench_capture_done.connect(lambda *a: answers.append(a))
    tag1, tag2 = object(), object()
    panel.request_bench_capture(tag1, None)
    panel.request_bench_capture(tag2, None)
    assert answers == [(tag2, None, "this meter is already capturing")]


# ---- F3: removing a meter mid-parallel capture cancels only that meter ------------------------------

def test_removing_meter_mid_parallel_capture_leaves_other_instruments_running(qtbot, make_desk):
    """F3: Hantek + Fluke A + Fluke B capturing in parallel; removing Fluke B cancels only Fluke B while
    Hantek and Fluke A remain in flight and complete normally."""
    hantek = HantekStub(answer="never")
    desk = make_desk(FLUKE, OTHER, hantek=hantek, answer="never")
    desk.bench.capture_button.click()
    qtbot.waitUntil(
        lambda: bool(hantek.depths) and bool(desk.worker(FLUKE.id).open_tags) and bool(desk.worker(OTHER.id).open_tags),
        timeout=5000,
    )

    desk.without(OTHER.id)                                  # remove meter B mid-flight
    assert set(desk.bench._outstanding) == {HANTEK.id, FLUKE.id}
    assert desk.bench.running()

    hantek._answer()
    desk.worker(FLUKE.id).finish()
    manifest = desk.wait_for_manifest()
    assert set(manifest["captured"]) == {HANTEK.id, FLUKE.id}
    assert manifest["skipped"] == {OTHER.id: "cancelled"}


# ---- F4: Capture all uses one starting folder even if Library folder changes mid-run ----------------

def test_capture_all_keeps_starting_folder_when_library_folder_changes_mid_run(qtbot, make_desk, monkeypatch):
    """F4: Changing folders in the Library mid-run keeps all of the run's files and its manifest in the
    starting folder."""
    from metrideck.desk.library_tab import FoldersDialog

    desk = make_desk(FLUKE, window=True, answer="never")
    folder_a = desk.library.dir
    folder_b = folder_a.parent / "folder_b"
    folder_b.mkdir()

    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(desk.dones_for(HANTEK.id)), timeout=10000)
    assert list(folder_a.glob("*.npz"))

    monkeypatch.setattr(FoldersDialog, "ask", staticmethod(lambda *a: (folder_b, desk.win.config.reports_dir)))
    desk.win.library_tab.folders_button.click()
    desk.win.lister.wait()
    assert desk.library.dir == folder_b

    desk.worker(FLUKE.id).finish()
    qtbot.waitUntil(lambda: desk.bench.manifest is not None, timeout=10000)
    manifest = desk.bench.manifest

    assert list(folder_b.glob("*")) == []
    assert (folder_a / "groups" / f"{manifest['id']}.json").exists()
    assert {p.name for p in folder_a.glob("*.npz")} == set(manifest["captured"].values())


# ---- F5: Capture all reads QS inside the bench hold and captures active inputs ----------------------

def _qs_with_inputs(base: bytes, *, a_on: bool, b_on: bool) -> bytes:
    from metrideck.instruments.fluke.codec import parse_setup

    out = bytearray(b"#0")
    for n in parse_setup(base):
        data = bytearray(n.data)
        if n.id == 10 and data:
            data[0] = (data[0] | 0x80) if a_on else (data[0] & ~0x80)
        elif n.id == 20 and data:
            data[0] = (data[0] | 0x80) if b_on else (data[0] & ~0x80)
        head = bytes([0xA0 if n.last else 0x20, n.id]) + len(data).to_bytes(2, "big")
        out += head + bytes(data) + bytes([sum(data) & 0xFF])
    out += b"\r"
    return bytes(out)


def _install_off_channel_refusal(port) -> None:
    """Real Fluke 123 rejects QW 11 when A is off and QW 21 when B is off."""
    from metrideck.instruments.fluke.setup_map_123 import decode_settings
    from metrideck.instruments.fluke.sim123 import _WRONG_STATE, _Rejected

    real_execute = port._execute

    def checked(name: str, argument: str) -> bytes:
        if name == "QW" and argument in ("10", "11", "20", "21"):
            s = decode_settings(port.setup)
            letter = "A" if argument.startswith("1") else "B"
            if s.get(letter) == "off":
                raise _Rejected(2, _WRONG_STATE)
        return real_execute(name, argument)

    port._execute = checked


def _bench_with_real_workers(qtbot, tmp_path):
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")
    library = Library(tmp_path / "caps")
    scope = ScopeWorker().start()
    meters: list[FlukeWorker] = []

    def make_worker(config) -> FlukeWorker:
        worker = FlukeWorker(config).start()
        meters.append(worker)
        return worker

    tab = CaptureTab(scope, library, lambda _w: None, lambda _w: None)
    qtbot.addWidget(tab)
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=library.dir, reports_dir=tmp_path / "reports")
    meters_page = MetersPage(library, cfg, make_worker)
    qtbot.addWidget(meters_page)
    page = InstrumentsPage(tab, library, meter_panels=meters_page.panels)
    qtbot.addWidget(page)
    return library, scope, meters, page, meters_page


def test_capture_all_cold_panel_with_a_on_b_off_captures_a_only(qtbot, tmp_path, rig, no_link_pauses):
    """F5: A cold panel with A on and B off reads QS inside the hold, captures A only, and keeps A."""
    rig.port.setup = _qs_with_inputs(rig.port.setup, a_on=True, b_on=False)
    _install_off_channel_refusal(rig.port)
    library, scope, meters, page, meters_page = _bench_with_real_workers(qtbot, tmp_path)
    try:
        page.bench_page.capture_button.click()
        qtbot.waitUntil(lambda: page.bench_page.manifest is not None, timeout=30000)
        manifest = page.bench_page.manifest
        assert FLUKE.id in manifest["captured"] and FLUKE.id not in manifest["skipped"]
        meter_rec = next(r for r in library.list_captures() if r.npz.name == manifest["captured"][FLUKE.id])
        assert meter_rec.name == "Fluke 123 A"
        assert meter_rec.channels == [1]
        assert meter_rec.settings.get("Channel 1 label") == "A"
        assert "Channel 2 label" not in meter_rec.settings
        assert "QW 21" not in rig.port.log
    finally:
        for w in [scope, *meters]:
            w.shutdown()
            assert w.qthread is None or w.qthread.wait(5000)
        meters_page.shutdown()
        page.shutdown()


def test_capture_all_picks_up_b_turned_on_after_cached_b_off(qtbot, tmp_path, rig, no_link_pauses):
    """F5: Turning B on at the meter after a cached B-off Refresh captures both A and B."""
    rig.port.setup = _qs_with_inputs(rig.port.setup, a_on=True, b_on=False)
    _install_off_channel_refusal(rig.port)
    library, scope, meters, page, meters_page = _bench_with_real_workers(qtbot, tmp_path)
    try:
        panel = meters_page.panels[FLUKE.id]
        panel.refresh()
        # the 123's panel now has a settings form (its table from Task 8), so B is a form control and the
        # read-only table no longer lists it (R7-6): the panel keeps the full decoded mapping in `_settings`
        qtbot.waitUntil(lambda: panel._settings.get("B") == "off", timeout=10000)

        rig.port.setup = _qs_with_inputs(rig.port.setup, a_on=True, b_on=True)
        page.bench_page.capture_button.click()
        qtbot.waitUntil(lambda: page.bench_page.manifest is not None, timeout=30000)
        manifest = page.bench_page.manifest
        assert FLUKE.id in manifest["captured"]
        meter_rec = next(r for r in library.list_captures() if r.npz.name == manifest["captured"][FLUKE.id])
        assert meter_rec.name == "Fluke 123 A+B"
        assert meter_rec.channels == [1, 2]
    finally:
        for w in [scope, *meters]:
            w.shutdown()
            assert w.qthread is None or w.qthread.wait(5000)
        meters_page.shutdown()
        page.shutdown()


def test_capture_all_skips_with_clear_message_when_both_inputs_off_in_qs(qtbot, tmp_path, rig, no_link_pauses):
    """F5: When QS shows both inputs off, Capture all skips the meter with a clear per-lane message."""
    rig.port.setup = _qs_with_inputs(rig.port.setup, a_on=False, b_on=False)
    library, scope, meters, page, meters_page = _bench_with_real_workers(qtbot, tmp_path)
    try:
        page.bench_page.capture_button.click()
        qtbot.waitUntil(lambda: page.bench_page.manifest is not None, timeout=30000)
        manifest = page.bench_page.manifest
        assert FLUKE.id not in manifest["captured"]
        assert manifest["skipped"][FLUKE.id] == "inputs A and B are off on the meter"
        assert "off" in page.bench_page.lanes[FLUKE.id].outcome.text()
        assert not any(cmd.startswith("QW") for cmd in rig.port.log)
    finally:
        for w in [scope, *meters]:
            w.shutdown()
            assert w.qthread is None or w.qthread.wait(5000)
        meters_page.shutdown()
        page.shutdown()


# ---- F7: sidecar write failure after NPZ publication ------------------------------------------------

def test_capture_all_sidecar_failure_records_saved_with_warning_in_manifest(qtbot, make_desk, monkeypatch):
    """F7: When NPZ is published and sidecar write fails during Capture all, the NPZ stays recoverable
    and the manifest records it as captured with a warning."""
    from metrideck.records import library as lib_mod

    desk = make_desk(FLUKE)
    real_write = lib_mod._write_sidecar

    def fail_on_fluke(rec):
        if "Fluke" in rec.name:
            raise OSError("sidecar denied")
        return real_write(rec)

    monkeypatch.setattr(lib_mod, "_write_sidecar", fail_on_fluke)
    desk.bench.capture_button.click()
    manifest = desk.wait_for_manifest()

    assert set(manifest["captured"]) == {HANTEK.id, FLUKE.id}
    assert manifest["skipped"] == {}
    assert FLUKE.id in manifest.get("warnings", {})
    assert "sidecar" in manifest["warnings"][FLUKE.id].lower()
    assert (desk.library.dir / manifest["captured"][FLUKE.id]).exists()
    assert not (desk.library.dir / manifest["captured"][FLUKE.id]).with_suffix(".json").exists()


# ---- F11: Library refreshes on group_finished after manifest write ----------------------------------

def test_library_row_updates_when_meter_times_out_after_hantek_saves(qtbot, make_desk):
    """F11: Open Library while Hantek saved and meter is pending; when meter times out and manifest is
    written, the shared lister refreshes on group_finished and updates the Library row tooltip."""
    from metrideck.desk import library_tab as lt

    desk = make_desk(FLUKE, window=True, answer="never")
    win = desk.win
    win.bench_btn = desk.bench.capture_button
    win.tabs.setCurrentWidget(win.library_tab)
    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(desk.dones_for(HANTEK.id)), timeout=10000)
    win.lister.wait()

    t = win.library_tab.captures_table
    assert t.rowCount() == 1
    assert "its outcome was not written" in t.item(0, lt.GROUP_COL).toolTip()

    worker = desk.worker(FLUKE.id)
    tag = worker.open_tags.pop(0)
    worker.capture_skipped.emit(tag, "A still has the meter")
    qtbot.waitUntil(lambda: desk.bench.manifest is not None, timeout=10000)
    qtbot.waitUntil(lambda: "skipped" in t.item(0, lt.GROUP_COL).toolTip(), timeout=10000)
    assert "still has the meter" in t.item(0, lt.GROUP_COL).toolTip()


# ---- F9: bench lane shows capture metadata and clears when panel assignment changes -----------------

def test_fluke_bench_lane_shows_ab_names_scale_and_zero_position(qtbot, make_desk):
    import numpy as np
    from metrideck.waveform import Capture, Trace

    desk = make_desk(FLUKE)
    worker = desk.worker(FLUKE.id)
    t = np.arange(500) / 1e6
    worker.capture_value = Capture({
        1: Trace(1, 0.2 + 0.1 * np.sin(2 * np.pi * 1e3 * t), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V"),
        2: Trace(2, 0.5 + 0.2 * np.cos(2 * np.pi * 1e3 * t), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V"),
    }, True, METER_AT, fresh=None)
    worker.capture_settings = {
        "Instrument": "Fluke 123",
        "Channel 1 label": "A",
        "Channel 2 label": "B",
        ":CHANnel1:SCALe": "0.5",
        ":CHANnel1:POSition": "-3",
        ":CHANnel1:COUPling": "DC",
        ":CHANnel2:SCALe": "2.0",
        ":CHANnel2:POSition": "1",
        ":CHANnel2:COUPling": "DC",
    }
    desk.bench.capture_button.click()
    desk.wait_for_manifest()

    lane = desk.bench.lanes[FLUKE.id]
    panel = desk.panel(FLUKE.id)
    assert lane.plot.plot.getAxis("left").labelText.startswith("A (V)")
    assert lane.plot.plot.getAxis("right").labelText.startswith("B (V)")
    lane.plot.set_math([{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}])
    assert "M1 A − B (V)" in lane.plot.readout_text()
    assert "A (V)" in lane.plot.readout_text() and "B (V)" in lane.plot.readout_text()
    assert lane.plot.plot.getPlotItem().vb.viewRange()[1] == pytest.approx(
        panel.view.plot.getPlotItem().vb.viewRange()[1]
    )
    assert lane.plot.vb2.viewRange()[1] == pytest.approx(panel.view.vb2.viewRange()[1])

    # Hantek lane keeps CH1 / CH2 and its own division range
    h_lane = desk.bench.lanes[HANTEK.id]
    assert h_lane.plot.plot.getAxis("left").labelText.startswith("CH1 (V)")
    assert h_lane.plot.plot.getAxis("right").labelText.startswith("CH2 (V)")


def test_an_empty_meter_lane_names_its_inputs_not_ch1_and_ch2(qtbot, desk):
    """Before any capture, a meter's lane names its inputs A and B in a math channel's reason, as the meter's
    own panel does; the Hantek's lane keeps CH1 and CH2."""
    lane = desk.bench.lanes[FLUKE.id]
    assert not lane.plot.curves
    lane.plot.set_math([{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}])
    assert lane.plot.math_status()["M1"] == "needs A"
    h_plot = desk.bench.lanes[HANTEK.id].plot
    h_plot.set_math([{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}])
    assert h_plot.math_status()["M1"] == "needs CH1"


def test_bench_lane_clears_waveform_when_reassigned_or_cleared(qtbot, make_desk):
    desk = make_desk(FLUKE)
    desk.bench.capture_button.click()
    desk.wait_for_manifest()

    lane = desk.bench.lanes[FLUKE.id]
    assert lane.plot.curves

    lane.show_capture(None)
    assert lane.shown is None
    assert not lane.plot.curves
    assert not lane.plot.empty_label.isHidden()

    # Re-populate via another capture, then reassign the same ID to a new port
    desk.bench.capture_button.click()
    desk.wait_for_manifest()
    assert lane.plot.curves

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8"}]}), encoding="utf-8")
    desk.reload()

    reassigned_lane = desk.bench.lanes[FLUKE.id]
    assert reassigned_lane.shown is None
    assert not reassigned_lane.plot.curves
    assert not reassigned_lane.plot.empty_label.isHidden()

    # Capture on COM8, then remove and re-add in two steps
    desk.bench.capture_button.click()
    desk.wait_for_manifest()
    assert reassigned_lane.plot.curves
    desk.without(FLUKE.id)
    assert FLUKE.id not in desk.bench.lanes
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": FLUKE.id, "model": FLUKE.model, "port": "COM6"}]}), encoding="utf-8")
    desk.reload()
    assert desk.bench.lanes[FLUKE.id].shown is None
    assert not desk.bench.lanes[FLUKE.id].plot.curves


# ---- N8: a late save from a retired panel is recorded but never paints the new lane ---------------------

def test_late_save_from_a_retired_panel_records_the_manifest_but_leaves_the_new_lane_unpainted(
        qtbot, make_desk, monkeypatch, tmp_path):
    """N8: a same-ID reassignment while a grouped save is in flight. The save lands after the replacement
    panel is live: its answer still belongs in the manifest, but the new lane must not be painted with
    the retired panel's capture timestamp or warning."""
    import threading

    monkeypatch.setattr(fluke_module, "SAVE_WAIT_MS", 50)
    desk = make_desk(FLUKE, answer="never")
    entered, gate = threading.Event(), threading.Event()
    real_save = desk.library.save_capture

    def gated_save(cap, **kwargs):
        if kwargs.get("group") is not None and "Fluke" in str(kwargs.get("name")):
            entered.set()
            assert gate.wait(10), "the save was never released"
        return real_save(cap, **kwargs)
    monkeypatch.setattr(desk.library, "save_capture", gated_save)

    desk.bench.capture_button.click()
    qtbot.waitUntil(lambda: bool(desk.dones_for(HANTEK.id)), timeout=10000)
    desk.worker(FLUKE.id).finish()                      # the meter's transfer lands
    assert entered.wait(10), "the fluke save never started"

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": FLUKE.id, "model": FLUKE.model, "port": "COM8"}]}), encoding="utf-8")
    desk.reload()                                       # same id, new port: the panel retires mid-save
    lane = desk.bench.lanes[FLUKE.id]
    assert lane.shown is None and not lane.plot.curves  # the replacement lane starts blank

    gate.set()                                          # the retired panel's save completes
    manifest = desk.wait_for_manifest()
    fluke_files = {rec.npz.name for rec in desk.library.list_captures()}
    assert manifest["captured"].get(FLUKE.id) in fluke_files, "the late answer was not recorded"

    assert lane.shown is None, "the retired panel's capture painted the new lane"
    assert not lane.plot.curves
    assert lane.outcome.text() == "", f"the new lane was told about the old panel: {lane.outcome.text()!r}"


# ---- F10: two populated bench lanes fit at 1280x800 without scrolling --------------------------------

def test_two_populated_bench_lanes_fit_1280x800_without_scrolling(qtbot, make_desk):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QApplication

    desk = make_desk(FLUKE, window=True)
    win = desk.win
    win.resize(1280, 800)
    win.show()
    desk.page.select(BENCH)
    desk.bench.capture_button.click()
    desk.wait_for_manifest()
    QApplication.processEvents()

    assert (win.width(), win.height()) == (1280, 800)
    viewport = desk.bench._scroll.viewport()
    assert desk.bench._scroll.verticalScrollBar().maximum() == 0

    for ident in (HANTEK.id, FLUKE.id):
        lane = desk.bench.lanes[ident]
        assert len(lane.plot.curves) == 2
        for widget in (
            lane.plot.plot,
            lane.plot.reset_button,
            lane.plot.fit_button,
            lane.plot.channel_buttons[1],
            lane.plot.channel_buttons[2],
        ):
            assert widget.isVisible(), f"{ident}: {widget} is not visible"
            top_left = widget.mapTo(viewport, QPoint(0, 0))
            bottom_right = widget.mapTo(viewport, QPoint(widget.width() - 1, widget.height() - 1))
            assert top_left.y() >= 0 and bottom_right.y() < viewport.height(), (
                f"{ident}: {widget} ({top_left.y()}..{bottom_right.y()}) outside viewport 0..{viewport.height()}"
            )

    # A ScopeMeter's lane opens that meter in Waveforms, in its Waveform view (the Meters tab's own panel,
    # lent); on Meters it is back in the Meter readout it starts in there
    desk.bench.lanes[FLUKE.id].name.click()
    QApplication.processEvents()
    assert desk.win.tabs.currentWidget() is desk.win.instruments_page
    assert desk.page.shown_meter() == FLUKE.id
    assert desk.panel(FLUKE.id).is_waveform_visible()
    assert desk.panel(FLUKE.id).view._readout_scroll.isVisible()
    desk.win.tabs.setCurrentWidget(desk.win.meters_page)
    desk.meters.select(FLUKE.id)
    QApplication.processEvents()
    assert desk.meters.current() == FLUKE.id
    assert not desk.panel(FLUKE.id).is_waveform_visible()


def test_lane_shows_record_math_read_only(qtbot, desk):
    mul = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
    lane = desk.bench.lanes[FLUKE.id]
    assert not lane.plot.math_bar.isVisibleTo(lane.plot) or not lane.plot.math_bar.add_button.isVisibleTo(lane.plot)
    lane.show_capture(make_capture(), name="x", math=[mul])
    assert lane.plot.math() == [mul]
    assert "M1" in lane.plot.math_traces()
    assert not lane.plot.math_bar.add_button.isVisibleTo(lane.plot)
    lane.show_capture(make_capture(), name="x", math=[])        # a record without math shows none
    assert lane.plot.math() == [] and lane.plot.math_traces() == {}
    # a panel with no record yet shows the device's setup; the page's own record's math once it has one
    desk.meters.panels[FLUKE.id].view.set_math([mul])
    assert desk.meters.panels[FLUKE.id].last_capture_math == [mul]


def test_hantek_lane_pairs_the_saved_waveform_with_its_own_math(qtbot, desk):
    tab, mul = desk.tab, {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
    tab.view.set_math([mul])
    tab.view.math_changed.emit([mul])
    desk.bench.capture_button.click()
    desk.wait_for_manifest()
    lane = desk.bench.lanes[HANTEK.id]
    assert lane.plot.math() == [mul] and lane.shown is tab.last_capture
    tab.live_button.click()
    tab._on_live_frame(make_capture(), {}, tab._live_session)    # a live frame is on the page's own plot
    tab.view.set_math([])                                        # the device's setup changes meanwhile
    tab.view.math_changed.emit([])
    desk.page.refresh_bench()
    assert lane.shown is tab.last_capture                        # still the saved waveform ...
    assert lane.plot.math() == [mul]                             # ... drawn with the math saved with it
