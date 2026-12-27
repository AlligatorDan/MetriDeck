"""InstrumentsPage: the instrument list at the left of the Capture tab, and the page it switches between."""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QPushButton, QWidget  # noqa: E402

from metrideck.desk import colours  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.instruments_page import (ADD_LABEL, BENCH, BENCH_LABEL, WORKER_TRIES,  # noqa: E402
                                             InstrumentsPage)
from metrideck.desk.library import Library  # noqa: E402
from metrideck.desk.meters_page import MetersPage  # noqa: E402
from metrideck.desk.plot import WaveformView  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.instruments.registry import HANTEK, InstrumentConfig  # noqa: E402
from metrideck.desk.instruments_page import LIST_WIDTH  # noqa: E402

from .looks import seen  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402

FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")
OTHER = InstrumentConfig("fluke123-2", "fluke123", "COM7")
ME = os.getpid()


class StubThread:
    """A worker's thread, for a worker whose thread has not stopped yet."""

    def isFinished(self) -> bool:
        return False


class FakeThread(QObject):
    """A worker thread the test can finish by hand: `finished` like QThread's, `isFinished()` after."""

    finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._done = False

    def finish(self) -> None:
        self._done = True
        self.finished.emit()

    def isFinished(self) -> bool:
        return self._done


class StubbornWorker(StubFlukeWorker):
    """Its meter thread will not stop while `stuck`: what a 20 s screen transfer does to a worker."""

    def __init__(self, instrument_id: str = "fluke123") -> None:
        super().__init__(instrument_id)
        self.stuck = True
        self.shutdown_asks = 0

    def shutdown(self, timeout_s: float = 10.0) -> bool:
        self.calls.append("shutdown")
        self.shutdown_asks += 1
        return not self.stuck


class StubCaptureTab(QWidget):
    """What the page needs of the Hantek's page: its plot, its signals and the close calls."""

    capture_saved = Signal(object)
    message = Signal(str)
    controls_changed = Signal()             # the bench lane re-reads this panel's settings on it

    def __init__(self) -> None:
        super().__init__()
        self.view = WaveformView()
        self.calls: list[str] = []

    def capture_in_progress(self) -> bool:
        return False

    def shutdown(self) -> None:
        self.calls.append("shutdown")


class Page:
    """`InstrumentsPage` (Waveforms) + `MetersPage` (Meters), wired together like `MainWindow`."""

    def __init__(self, widget: InstrumentsPage, meters: MetersPage, capture_tab: StubCaptureTab,
                 workers: list[StubFlukeWorker]):
        self.widget, self.meters, self.capture_tab, self.workers = widget, meters, capture_tab, workers

    def panel(self, ident: str):
        return self.widget.panels[ident] if ident in self.widget.panels else self.meters.panels[ident]

    def worker(self, ident: str) -> StubFlukeWorker:
        return next(w for w in self.workers if w.instrument_id == ident)

    def rows(self) -> list[str]:
        return self.widget.instrument_list.labels()

    def ids(self) -> list[str]:
        return self.widget.instrument_list.ids()

    def reload(self) -> None:
        self.meters.reload()
        self.widget.reload()


def _slot(ident: str, port: str, **kw) -> dict:
    public = dict.fromkeys(("id", "model", "port", "state", "error", "identity", "holder", "since",
                            "waiting", "retiring"))
    public.update({"id": ident, "model": "fluke123", "port": port, "state": "closed", "waiting": []})
    public.update(kw)
    return public


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """The instrument list the page reads: the Hantek, then whatever `write` puts in the file."""
    path = tmp_path / "instruments.json"
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(path))

    def write(*configs: InstrumentConfig) -> None:
        path.write_text(json.dumps({"format": 1, "instruments": [
            {"id": c.id, "model": c.model, "port": c.port} for c in configs]}), encoding="utf-8")
    return write


@pytest.fixture
def make_page(qtbot, registry, tmp_path):
    """`make_page()` (the Hantek only) or `make_page(FLUKE, OTHER)`; everything is closed afterwards."""
    pages: list[Page] = []

    def make(*configs: InstrumentConfig, capture_tab: StubCaptureTab | None = None) -> Page:
        registry(*configs)
        capture_tab = StubCaptureTab() if capture_tab is None else capture_tab
        workers: list[StubFlukeWorker] = []

        def make_worker(instrument_id: str) -> StubFlukeWorker:
            worker = StubFlukeWorker(instrument_id)
            workers.append(worker)
            return worker

        lib = Library(tmp_path / "library")
        cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
        meters = MetersPage(lib, cfg, make_worker)
        qtbot.addWidget(meters)
        widget = InstrumentsPage(capture_tab, lib, meter_panels=meters.panels)
        qtbot.addWidget(widget)
        meters.instruments_changed.connect(widget.sync_bench)
        page = Page(widget, meters, capture_tab, workers)
        pages.append(page)
        return page

    try:
        yield make
    finally:
        for page in pages:
            page.widget.stop_workers()
            page.meters.stop_workers()
            page.meters.shutdown()
            page.widget.shutdown()


def test_it_starts_on_the_hantek_page_with_its_plot(make_page):
    page = make_page()
    assert page.widget.current() == "hantek"
    assert page.widget.panels["hantek"] is page.capture_tab
    assert page.widget.visible_plot() is page.capture_tab.view


def test_the_rows_are_the_bench_the_instruments_and_add(make_page):
    """Waveforms sidebar lists All instruments, every configured instrument (with meter rows acting as
    navigation links into MetersPage), and Add — while keeping zero meter panels in InstrumentsPage."""
    page = make_page(FLUKE, OTHER)
    assert page.rows() == [BENCH_LABEL, "Hantek DSO2D15", "Fluke 123 · COM6", "Fluke 123 · COM7", ADD_LABEL]
    assert page.ids() == [BENCH, HANTEK.id, FLUKE.id, OTHER.id, None]
    assert set(page.widget.panels) == {HANTEK.id}
    assert page.meters.ordered_ids() == [FLUKE.id, OTHER.id]
    jumped: list[str] = []
    page.widget.meter_selected.connect(jumped.append)
    page.widget.instrument_list.setCurrentRow(page.ids().index(FLUKE.id))
    assert jumped == [FLUKE.id]
    assert page.widget.current() == HANTEK.id


def test_selecting_a_row_switches_the_page(make_page):
    page = make_page(FLUKE, OTHER)
    seen: list[str] = []
    page.meters.selected.connect(seen.append)
    page.meters.select(OTHER.id)
    assert page.meters.current() == OTHER.id and seen == [OTHER.id]
    assert page.meters.visible_plot() is page.panel(OTHER.id).view
    wave_seen: list[str] = []
    page.widget.selected.connect(wave_seen.append)
    page.widget.select(BENCH)
    assert page.widget.current() == BENCH and wave_seen[-1] == BENCH
    assert page.widget.instrument_list.current_id() == BENCH


def test_the_add_row_asks_and_leaves_the_page_where_it_was(make_page):
    page = make_page(FLUKE)
    asked: list[bool] = []
    page.widget.add_requested.connect(lambda: asked.append(True))
    page.widget.select(BENCH)
    page.widget.instrument_list.setCurrentRow(page.ids().index(None))
    assert asked == [True] and page.widget.current() == BENCH


def test_a_capture_saved_by_either_page_reaches_the_window(make_page):
    page = make_page(FLUKE)
    saved: list[object] = []
    told: list[str] = []
    page.widget.capture_saved.connect(saved.append)
    page.meters.capture_saved.connect(saved.append)
    page.widget.message.connect(told.append)
    page.meters.message.connect(told.append)
    page.capture_tab.capture_saved.emit("hantek record")
    page.capture_tab.message.emit("the scope is busy")
    page.panel(FLUKE.id).capture_saved.emit("fluke record")
    page.panel(FLUKE.id).message.emit("the meter refused")
    assert saved == ["hantek record", "fluke record"]
    assert told == ["the scope is busy", "the meter refused"]


def test_reload_adds_a_panel_for_a_meter_that_appeared(make_page, registry):
    page = make_page(FLUKE)
    assert sorted(page.meters.panels) == ["fluke123"]
    assert sorted(page.widget.panels) == ["hantek"]
    registry(FLUKE, OTHER)
    page.reload()
    assert sorted(page.meters.panels) == ["fluke123", "fluke123-2"]
    assert page.worker(OTHER.id) is not None
    assert page.meters.ordered_ids() == [FLUKE.id, OTHER.id]


def test_reload_rebuilds_a_panel_whose_port_changed(make_page, registry):
    page = make_page(FLUKE)
    before, worker = page.panel(FLUKE.id), page.worker(FLUKE.id)
    registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM9"))
    page.reload()
    assert page.panel(FLUKE.id) is not before
    assert page.panel(FLUKE.id).config.port == "COM9"
    assert "shutdown" in worker.calls                     # its worker is stopped and its saves drained
    assert page.meters.current() == FLUKE.id              # selection stays on the rebuilt meter


def test_a_changed_model_replaces_the_panel_it_built(make_page):
    page = make_page(FLUKE)
    before, worker = page.panel(FLUKE.id), page.worker(FLUKE.id)
    page.meters.set_instruments([HANTEK, InstrumentConfig(FLUKE.id, "fluke123", FLUKE.port)])
    assert page.panel(FLUKE.id) is before                 # nothing about it changed
    page.meters.set_instruments([HANTEK, InstrumentConfig(FLUKE.id, "dso2d15", FLUKE.port)])
    assert FLUKE.id not in page.meters.panels             # a meter panel no longer fits this entry
    assert "shutdown" in worker.calls


def test_reload_keeps_the_panel_and_the_worker_of_an_unchanged_meter(make_page):
    page = make_page(FLUKE, OTHER)
    before = page.panel(FLUKE.id)
    page.meters.select(FLUKE.id)
    page.reload()
    assert page.panel(FLUKE.id) is before
    assert page.worker(FLUKE.id).calls == []              # nothing was asked of it, and it was not stopped
    assert page.meters.current() == FLUKE.id              # and the person is still looking at it


def test_a_removed_meter_is_shut_down_and_its_page_goes(make_page, registry):
    page = make_page(FLUKE, OTHER)
    page.meters.select(OTHER.id)
    worker = page.worker(OTHER.id)
    registry(FLUKE)
    page.reload()
    assert OTHER.id not in page.meters.panels
    assert "shutdown" in worker.calls
    assert page.meters.current() == FLUKE.id
    assert page.meters.ordered_ids() == [FLUKE.id]


def test_the_dots_come_from_the_service_status(make_page):
    page = make_page(FLUKE, OTHER)
    listing = page.widget.instrument_list
    status = {"usb": "ok", "holder": None, "clients": [], "instruments": {
        FLUKE.id: _slot(FLUKE.id, "COM6", state="open",
                        holder={"name": "notebook", "pid": 99, "kind": "client"}),
        OTHER.id: _slot(OTHER.id, "COM7", state="error", error="could not open COM7")}}
    page.meters.set_status(status, ME)
    page.widget.set_status(status, ME)
    assert listing.state_of(HANTEK.id) == "green"
    assert page.meters._views[FLUKE.id].color == "amber"
    assert page.meters._views[OTHER.id].color == "red"
    assert "could not open COM7" in page.meters._views[OTHER.id].text
    page.meters.set_status({"usb": "error", "holder": None, "clients": []}, ME)
    page.widget.set_status({"usb": "error", "holder": None, "clients": []}, ME)
    assert listing.state_of(HANTEK.id) == "red" and page.meters._views[FLUKE.id].color == "red"
    page.meters.set_status(None, ME)
    page.widget.set_status(None, ME)
    assert listing.state_of(HANTEK.id) == "red" and page.meters._views[OTHER.id].color == "red"


def test_each_panel_shows_the_status_of_its_own_meter(make_page):
    page = make_page(FLUKE, OTHER)
    page.meters.set_status({"instruments": {OTHER.id: _slot(OTHER.id, "COM7", state="error",
                                                            error="the cable is out")}}, ME)
    assert "the cable is out" in page.panel(OTHER.id).status_label.text()
    assert not page.panel(OTHER.id).capture_ab_button.isEnabled()
    assert page.panel(OTHER.id).refresh_button.isEnabled()
    assert page.panel(FLUKE.id).capture_ab_button.isEnabled()   # its slot is simply not there yet
    assert not page.panel(FLUKE.id).status_label.text()


def test_close_stops_every_worker_and_drains_every_page(make_page):
    page = make_page(FLUKE, OTHER)
    workers = list(page.workers)
    page.meters.stop_workers()
    assert [w.calls.count("shutdown") for w in workers] == [1, 1]
    page.meters.stop_workers()                    # a worker is stopped once, not twice
    assert [w.calls.count("shutdown") for w in workers] == [1, 1]
    page.meters.shutdown()
    page.widget.shutdown()                        # then every page's saves, the capture tab's too
    assert page.capture_tab.calls == ["shutdown"]


def test_one_worker_that_will_not_stop_does_not_hide_the_others(make_page):
    """Every meter is asked to stop. One that is mid-transfer must not stop the window asking the rest:
    their threads would outlive it, and their saves would be drained while a capture could still arrive."""
    page = make_page(FLUKE, OTHER)
    stuck = StubbornWorker(FLUKE.id)              # the first panel in the list, so a short cut would hide OTHER
    page.panel(FLUKE.id).worker = stuck
    assert page.meters.stop_workers() is False
    assert stuck.shutdown_asks == WORKER_TRIES
    assert page.worker(OTHER.id).calls.count("shutdown") == 1, "the other meter was never asked to stop"
    assert page.meters.stop_workers() is False
    assert page.worker(OTHER.id).calls.count("shutdown") == 1     # stopped once, not twice


def test_a_panel_parked_by_a_reload_still_has_its_worker_stopped(make_page, registry):
    """A reload keeps a panel whose meter thread has not stopped (`_closing`). That worker is still the
    window's to stop, or its thread and its meter outlive the window."""
    page = make_page(FLUKE, OTHER)
    stuck = StubbornWorker(OTHER.id)
    stuck.qthread = StubThread()                  # its thread is still running when the panel is closed
    page.panel(OTHER.id).worker = stuck
    registry(FLUKE)                               # OTHER is gone: its panel is parked, not thrown away
    page.reload()
    assert len(page.meters._closing) == 1
    assert stuck.shutdown_asks == WORKER_TRIES    # the reload tried, and could not finish
    assert page.meters.stop_workers() is False    # so it is asked again with the others
    assert stuck.shutdown_asks == 2 * WORKER_TRIES


def test_what_is_remembered_is_the_worker_not_its_address(make_page, registry):
    """A stopped worker is remembered as the object it is. `id()` would do too little: a reload frees one
    worker, and the next one can take over its address and be left running."""
    page = make_page(FLUKE)
    first = page.panel(FLUKE.id).worker
    assert page.meters.stop_workers() is True
    assert first in page.meters._stopped          # the worker itself, not `id(worker)`
    registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM9"))    # same id, new port: a new worker
    page.reload()
    second = page.panel(FLUKE.id).worker
    assert second is not first
    assert page.meters.stop_workers() is True
    assert second.calls.count("shutdown") == 1    # the new worker was stopped on its own account


def test_a_meter_that_appears_later_gets_the_theme_and_the_status(make_page, registry):
    """A panel built after the window painted itself starts where the others are: the current theme, and
    what the service already said about its meter."""
    page = make_page()
    page.meters.apply_theme(False)
    page.meters.set_status({"instruments": {FLUKE.id: _slot(FLUKE.id, "COM6", state="error",
                                                            error="could not open COM6: no meter")}}, ME)
    registry(FLUKE)
    page.reload()
    panel = page.panel(FLUKE.id)
    assert "could not open COM6" in panel.status_label.text()
    assert not panel.capture_ab_button.isEnabled() and panel.refresh_button.isEnabled()
    assert panel.status_label.styleSheet() == colours.style("red", False)   # light, like the rest


def test_instrument_list_is_top_strip_giving_stack_full_width(qtbot, make_page):
    """Option B (Scope-First Canvas): the instrument switcher is a compact horizontal strip above the stack,
    giving the active scope canvas the full window width."""
    page = make_page(FLUKE, OTHER)
    w = page.widget
    w.resize(1280, 800)
    w.show()
    qtbot.wait(50)
    assert w.instrument_list.height() <= 48
    assert w.stack.y() >= w.instrument_list.height()
    assert w.stack.width() >= 1260
    assert w.instrument_list.width() >= 1260


# ---- F1 & F6: reassignment port filing and panel/worker disposal -------------------------------------

def test_reassigned_meter_rebuilds_panel_and_files_captures_with_new_port(qtbot, registry, tmp_path):
    """F1: When the registry maps an ID to a new port and reloads, the old worker stops, a new panel+worker
    are built for the new config, and captures are filed with the new port."""
    seen_configs: list[object] = []

    from metrideck.desk.fluke_panel import FlukePanel

    registry(FLUKE)
    workers: list[StubFlukeWorker] = []

    def make_worker(config):
        seen_configs.append(config)
        w = StubFlukeWorker(config)
        workers.append(w)
        return w

    lib = Library(tmp_path / "lib")
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
    page = MetersPage(lib, cfg, make_worker)
    qtbot.addWidget(page)
    try:
        assert seen_configs[-1] == FLUKE
        old_panel = page.panels[FLUKE.id]
        old_worker = workers[-1]
        registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM8"))
        page.reload()
        assert seen_configs[-1] == InstrumentConfig(FLUKE.id, FLUKE.model, "COM8")
        assert page.panels[FLUKE.id] is not old_panel
        assert "shutdown" in old_worker.calls
        new_panel = page.panels[FLUKE.id]
        assert isinstance(new_panel, FlukePanel)
        new_panel.capture_ab_button.click()
        qtbot.waitUntil(lambda: bool(page.library.list_captures()), timeout=5000)
        assert page.library.list_captures()[0].settings["Serial port"] == "COM8"
    finally:
        page.stop_workers()
        page.shutdown()


def test_replaced_meter_panels_and_last_captures_are_destroyed(qtbot, registry, tmp_path):
    """F6: Replacing a meter several times after captures destroys old panels, workers and last captures."""
    import gc
    import weakref
    from PySide6.QtCore import QCoreApplication, QEvent

    registry(FLUKE)
    live_workers: list[StubFlukeWorker] = []

    def make_worker(config):
        w = StubFlukeWorker(config)
        live_workers.append(w)
        return w

    lib = Library(tmp_path / "lib")
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
    page = MetersPage(lib, cfg, make_worker)
    qtbot.addWidget(page)
    panel_refs: list[weakref.ref] = []
    worker_refs: list[weakref.ref] = []
    try:
        for port in ("COM7", "COM8", "COM9"):
            panel = page.panels[FLUKE.id]
            panel.capture_ab_button.click()
            qtbot.waitUntil(lambda p=panel: p.last_capture is not None and not p.capture_in_progress(), timeout=5000)
            panel_refs.append(weakref.ref(panel))
            worker_refs.append(weakref.ref(panel.worker))
            live_workers.clear()
            registry(InstrumentConfig(FLUKE.id, FLUKE.model, port))
            page.reload()

        del panel
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()
        gc.collect()
        assert page._closing == []
        assert all(ref() is None for ref in panel_refs), "retired panel(s) survived replacement"
        assert all(ref() is None for ref in worker_refs), "retired worker(s) survived replacement"
    finally:
        page.stop_workers()
        page.shutdown()


def test_replaced_meter_with_save_in_flight_finishes_save_then_destroys_panel(qtbot, registry, tmp_path, monkeypatch):
    """F6: Replacing a meter while a save is in flight lets the save finish, then destroys the old panel."""
    import gc
    import threading
    import weakref
    from PySide6.QtCore import QCoreApplication, QEvent
    from metrideck.desk import fluke_panel as fluke_module

    monkeypatch.setattr(fluke_module, "SAVE_WAIT_MS", 50)
    registry(FLUKE)
    lib = Library(tmp_path / "lib")
    entered, gate = threading.Event(), threading.Event()
    real_save = lib.save_capture

    def gated_save(cap, **kwargs):
        entered.set()
        assert gate.wait(10)
        return real_save(cap, **kwargs)

    monkeypatch.setattr(lib, "save_capture", gated_save)
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
    page = MetersPage(lib, cfg, StubFlukeWorker)
    qtbot.addWidget(page)
    try:
        panel = page.panels[FLUKE.id]
        panel_ref = weakref.ref(panel)
        panel.capture_ab_button.click()
        qtbot.waitUntil(entered.is_set, timeout=5000)

        registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM9"))
        page.reload()
        assert panel_ref() is not None                    # kept alive until the in-flight save lands
        assert panel in page._closing

        gate.set()
        qtbot.waitUntil(lambda: len(lib.list_captures()) == 1 and not page._closing, timeout=5000)
        del panel
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()
        gc.collect()
        assert panel_ref() is None
    finally:
        gate.set()
        page.stop_workers()
        page.shutdown()


# ---- N3: a retired panel is disposed once both worker threads have finished --------------------------

def test_panel_parked_after_exhausted_shutdown_retries_is_disposed_when_both_threads_finish(
        qtbot, registry, tmp_path):
    """N3: the first shutdown attempt runs out of retries, so the worker is never in `_stopped`. When its
    threads later finish - the control thread last - the parked panel must still be disposed of, on the
    GUI thread, checked with a weakref after deferred deletes."""
    import gc
    import weakref
    from PySide6.QtCore import QCoreApplication, QEvent

    registry(FLUKE)
    lib = Library(tmp_path / "lib")
    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
    page = MetersPage(lib, cfg, StubFlukeWorker)
    qtbot.addWidget(page)
    try:
        panel = page.panels[FLUKE.id]
        panel_ref = weakref.ref(panel)
        stuck = StubbornWorker(FLUKE.id)
        stuck.qthread, stuck._ctrl_thread = FakeThread(), FakeThread()
        panel.worker = stuck

        registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM9"))   # same id, new port: the panel retires
        page.reload()
        assert stuck.shutdown_asks == WORKER_TRIES                  # the tries ran out
        assert panel in page._closing

        stuck.qthread.finish()                                      # the I/O thread ends first...
        qtbot.wait(100)                                             # (the disposal is queued, not direct)
        QCoreApplication.processEvents()
        assert panel in page._closing, "disposed before the control thread finished"

        stuck._ctrl_thread.finish()                                 # ...and the control thread last
        qtbot.waitUntil(lambda: panel not in page._closing, timeout=5000)
        del panel
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()
        gc.collect()
        assert panel_ref() is None, "the retired panel survived its threads finishing"
    finally:
        page.stop_workers()
        page.shutdown()


def test_status_arriving_mid_teardown_is_deferred_until_reload_finishes(qtbot, make_page, registry):
    """P2: a queued status delivered by `sendPostedEvents()` inside `_close_panel()` must not re-enter
    teardown; it is deferred by the guard until reload finishes and then runs once if still needed."""
    from PySide6.QtCore import QMetaObject, Qt, Slot

    page = make_page(FLUKE)
    page.meters.select(FLUKE.id)
    old_panel = page.panel(FLUKE.id)
    events: list[str] = []

    class MidTeardownEmitter(QObject):
        @Slot()
        def trigger(self) -> None:
            events.append("mid_teardown_status")
            registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM9"))
            page.meters.set_status({"instruments": {FLUKE.id: _slot(FLUKE.id, "COM9")},
                                    "usb": "ok", "holder": None, "clients": []}, ME)
            assert page.meters._refresh_guard > 0

    emitter = MidTeardownEmitter()
    orig_shutdown = old_panel.worker.shutdown

    def shutdown_and_post(*a, **kw):
        events.append("shutdown")
        QMetaObject.invokeMethod(emitter, "trigger", Qt.QueuedConnection)
        return orig_shutdown(*a, **kw)

    old_panel.worker.shutdown = shutdown_and_post
    registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM8"))
    page.reload()

    assert events == ["shutdown", "mid_teardown_status"]
    qtbot.waitUntil(lambda: FLUKE.id in page.meters.panels
                    and page.meters.panels[FLUKE.id].config.port == "COM9", timeout=5000)
    assert page.meters.current() == FLUKE.id
    assert page.meters.stack.currentWidget() is page.panel(FLUKE.id)


FLUKE199C = InstrumentConfig("fluke199c", "fluke199c", "COM8")


def test_ordered_ids_are_the_sidebar_top_to_bottom_hantek_first(make_page):
    page = make_page(FLUKE199C, FLUKE)                       # sorted by id this would be fluke123 first
    assert page.widget.ordered_ids() == [HANTEK.id, FLUKE199C.id, FLUKE.id]


def test_sidebar_is_wide_enough_and_every_row_says_its_full_name(make_page):
    page = make_page(FLUKE199C, FLUKE)
    assert LIST_WIDTH >= 205
    lst = page.widget.instrument_list
    rows = [(row, ident) for row, ident in enumerate(lst.ids()) if ident not in (BENCH, None)]
    assert rows and lst.item(lst.ids().index(None)).toolTip() == "Add an instrument to the list"
    for row, _ident in rows:                                 # before any status has arrived, too
        assert lst.item(row).toolTip().startswith(lst.item(row).text())


def test_a_long_name_is_cut_off_and_its_tooltip_says_all_of_it(make_page, board_files):
    """As on the other tabs: else one board pushes the button at the end of the strip out of sight."""
    name = "The fixture on the left-hand side of the second bench in the calibration room"
    text = (board_files / "bench-fixture.yaml").read_text("utf-8")
    (board_files / "bench-fixture.yaml").write_text(text.replace("Bench fixture (Mega)", name), "utf-8")
    REGISTRY.reload()
    page = make_page(InstrumentConfig("fixture", "bench-fixture", "COM7"))
    chips = page.widget.instrument_list
    row = chips.ids().index("fixture")
    chip = next(b for b in seen(chips, QPushButton) if b.text().startswith("The fixture on the left"))
    assert chip.text().endswith("… · COM7 ↗") and len(chip.text()) < 50
    assert chips.item(row).toolTip().startswith(f"{name} · COM7 (I/O tab)")


def test_an_io_board_is_in_the_list_and_is_no_meter(make_page, board_files):
    board = InstrumentConfig("fixture", "bench-fixture", "COM7")
    page = make_page(FLUKE, board)
    page.reload()
    status = {"usb": "closed", "holder": None, "waiting": [], "clients": [], "instruments": {
        "fixture": _slot("fixture", "COM7", model="bench-fixture", state="open", io={"contact": "open"})}}
    page.widget.set_status(status, ME)
    page.meters.set_status(status, ME)
    assert "fixture" in page.ids()
    assert "fixture" not in page.meters.ordered_ids() and "fixture" not in page.widget.panels
    assert [w.instrument_id for w in page.workers] == [FLUKE.id]        # nobody opens its port as if it were a meter
    assert not page.widget._is_meter("bench-fixture")
    page.widget.select("fixture")
    assert page.widget.stack.currentWidget() is not None
