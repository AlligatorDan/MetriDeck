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

from PySide6.QtCore import QTimer, Slot  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from freescope.desk import capture_tab as capture_tab_module  # noqa: E402
from freescope.desk import fluke_panel as fluke_module  # noqa: E402
from freescope.desk.bench_view import BENCH_WAIT_S  # noqa: E402
from freescope.desk.capture_tab import CaptureTab  # noqa: E402
from freescope.desk.config import DeskConfig  # noqa: E402
from freescope.desk.fluke_worker import FlukeWorker  # noqa: E402
from freescope.desk.instruments_page import InstrumentsPage  # noqa: E402
from freescope.desk.library import Library  # noqa: E402
from freescope.desk.window import MainWindow  # noqa: E402
from freescope.desk.worker import ScopeWorker  # noqa: E402
from freescope.instruments.registry import HANTEK, InstrumentConfig, instruments_path  # noqa: E402
from freescope.service.client import RemoteTransport  # noqa: E402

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
    """`InstrumentsPage` with the real `CaptureTab` and `FlukePanel`s under it, and the bench page itself."""

    def __init__(self, qtbot, page: InstrumentsPage, library: Library, hantek: HantekStub,
                 win: MainWindow | None = None) -> None:
        self.qtbot, self.page = qtbot, page
        self.library, self.hantek, self.win = library, hantek, win
        self.tab = page.panels[HANTEK.id]
        self.bench = page.bench_page
        self.dones: list[tuple[str, object, object, object]] = []      # (instrument, tag, record, reason)
        self.messages: list[str] = []
        self.selections: list[str] = []
        self.bench.message.connect(self.messages.append)
        self.bench.selected.connect(self.selections.append)
        self.tab.bench_capture_done.connect(lambda *a: self.dones.append((HANTEK.id, *a)))
        for ident, panel in self.page.panels.items():
            if ident != HANTEK.id:
                panel.bench_capture_done.connect(lambda *a, ident=ident: self.dones.append((ident, *a)))

    def panel(self, ident: str = FLUKE.id):
        return self.page.panels[ident]

    def worker(self, ident: str = FLUKE.id) -> FlukeStub:
        return self.page.panels[ident].worker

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

    def without(self, *idents: str) -> None:
        """Take meters out of the instrument list and reload, the way removing one does."""
        keep = [c for c in (FLUKE, OTHER) if c.id in self.page.panels and c.id not in idents]
        instruments_path().write_text(json.dumps({"format": 1, "instruments": [
            {"id": c.id, "model": c.model, "port": c.port} for c in keep]}), encoding="utf-8")
        self.page.reload()

    def close(self) -> None:
        self.page.stop_workers()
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
            page, library = win.instruments_page, win.library
        else:
            library = Library(tmp_path / "library")
            tab = CaptureTab(hantek, library, lambda _w: None, lambda _w: None)
            qtbot.addWidget(tab)
            page = InstrumentsPage(tab, library, make_worker)
            qtbot.addWidget(page)
            win = None
        desk = Desk(qtbot, page, library, hantek, win)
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


def test_capture_all_asks_one_instrument_at_a_time(qtbot, make_desk):
    """In list order, and never two at once: a panel is only asked when the last one has answered."""
    desk = make_desk(FLUKE, OTHER)
    order: list[str] = []
    for ident in (FLUKE.id, OTHER.id):
        worker = desk.worker(ident)
        worker.capture_value = replace(worker.capture_value, timestamp=datetime(2026, 11, 18, 9, 32))
        worker.captured.connect(lambda _c, _s, tag, ident=ident: order.append(str(tag[1])))
    desk.bench.capture_button.click()
    manifest = desk.wait_for_manifest()
    assert order == [FLUKE.id, OTHER.id]
    assert list(manifest["instruments"]) == [HANTEK.id, FLUKE.id, OTHER.id]
    assert set(manifest["captured"]) == {HANTEK.id, FLUKE.id, OTHER.id}
    assert len(desk.files()) == 3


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
    desk.bench.lanes[FLUKE.id].name.click()
    assert desk.selections == [FLUKE.id]
    assert desk.page.current() == FLUKE.id                    # the page follows a lane click


def test_capture_all_waits_for_a_slow_capture(qtbot, make_desk):
    """A meter that takes 15 s after it has the lock: Capture all waits for it, without ever waiting itself."""
    desk = make_desk(FLUKE)
    worker = desk.worker()
    worker.answer = "never"                                   # the transfer, not the wait for the meter
    ticks = _heartbeat()
    started = time.monotonic()
    desk.bench.capture_button.click()
    assert time.monotonic() - started < 0.5                   # asked and returned: no blocking wait
    qtbot.waitUntil(lambda: desk.worker().hold_waits == [BENCH_WAIT_S], timeout=5000)
    assert desk.page.capture_in_progress()                    # the window would ask before closing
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
    page = InstrumentsPage(tab, library, make_worker)
    qtbot.addWidget(page)
    holder = RemoteTransport.connect(rig.ep, name="pytest", pid=4120)     # a lifetime client: it holds it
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
         "panel removed while its save is queued", "save slower than the close drain"]

EXPECTS = {
    "saved": ({HANTEK.id, FLUKE.id}, set()),
    "not granted": (set(), {HANTEK.id, FLUKE.id}),
    "meter refusal": ({HANTEK.id}, {FLUKE.id}),
    "save failure": (set(), {HANTEK.id, FLUKE.id}),
    "cancelled": ({FLUKE.id}, {HANTEK.id}),
    "panel removed mid-capture": ({HANTEK.id}, {FLUKE.id}),
    "window closed while a save runs": ({HANTEK.id}, {FLUKE.id}),
    "panel removed while its save is queued": ({HANTEK.id, FLUKE.id}, set()),
    "save slower than the close drain": ({HANTEK.id}, {FLUKE.id}),
}


@pytest.mark.parametrize("case", CASES)
def test_bench_done_exactly_once_on_every_path(qtbot, monkeypatch, make_desk, case):
    desk = make_desk(FLUKE, window=case.startswith("window") or case.startswith("save slower"))
    panel, worker = desk.panel(), desk.worker()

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
        threading.Timer(0.4, gate.set).start()                 # the save finishes while the window drains
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
        desk.bench.capture_button.click()
        qtbot.waitUntil(entered.is_set, timeout=10000)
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
    else:                                                      # "saved", and the two slow-save cases
        if case == "save slower than the close drain":
            monkeypatch.setattr(capture_tab_module, "SAVE_WAIT_MS", 50)
            monkeypatch.setattr(fluke_module, "SAVE_WAIT_MS", 50)
            entered, gate = threading.Event(), threading.Event()
            _gate_first_save(monkeypatch, desk.library, entered, gate)
            threading.Timer(0.5, gate.set).start()
            monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
            desk.bench.capture_button.click()
            qtbot.waitUntil(entered.is_set, timeout=10000)
            desk.win.close()
        else:
            desk.bench.capture_button.click()

    captured, skipped = EXPECTS[case]
    manifest = desk.wait_for_manifest()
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
        assert manifest["skipped"][FLUKE.id] == "cancelled"    # never asked, so never captured
        assert manifest["captured"][HANTEK.id] in desk.files()  # the save that was running is in the Library
