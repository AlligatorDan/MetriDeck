"""InstrumentsPage: the instrument list at the left of the Capture tab, and the page it switches between."""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import Signal  # noqa: E402
from PySide6.QtWidgets import QWidget  # noqa: E402

from freescope.desk.instruments_page import ADD_LABEL, BENCH, BENCH_LABEL, InstrumentsPage  # noqa: E402
from freescope.desk.library import Library  # noqa: E402
from freescope.desk.plot import WaveformView  # noqa: E402
from freescope.instruments.registry import HANTEK, InstrumentConfig  # noqa: E402

from .test_fluke_panel import StubFlukeWorker  # noqa: E402

FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")
OTHER = InstrumentConfig("fluke123-2", "fluke123", "COM7")
ME = os.getpid()


class StubCaptureTab(QWidget):
    """What the page needs of the Hantek's page: its plot, its two signals and the close calls."""

    capture_saved = Signal(object)
    message = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.view = WaveformView()
        self.calls: list[str] = []

    def capture_in_progress(self) -> bool:
        return False

    def shutdown(self) -> None:
        self.calls.append("shutdown")


class Page:
    """An InstrumentsPage and everything it made: its workers and its stub capture tab."""

    def __init__(self, widget: InstrumentsPage, capture_tab: StubCaptureTab, workers: list[StubFlukeWorker]):
        self.widget, self.capture_tab, self.workers = widget, capture_tab, workers

    def panel(self, ident: str):
        return self.widget.panels[ident]

    def worker(self, ident: str) -> StubFlukeWorker:
        return next(w for w in self.workers if w.instrument_id == ident)

    def rows(self) -> list[str]:
        return self.widget.instrument_list.labels()

    def ids(self) -> list[str]:
        return self.widget.instrument_list.ids()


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
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(path))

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

        widget = InstrumentsPage(capture_tab, Library(tmp_path / "library"), make_worker)
        qtbot.addWidget(widget)
        page = Page(widget, capture_tab, workers)
        pages.append(page)
        return page

    try:
        yield make
    finally:
        for page in pages:
            page.widget.stop_workers()
            page.widget.shutdown()


def test_it_starts_on_the_hantek_page_with_its_plot(make_page):
    page = make_page()
    assert page.widget.current() == "hantek"
    assert page.widget.panels["hantek"] is page.capture_tab
    assert page.widget.visible_plot() is page.capture_tab.view


def test_the_rows_are_the_bench_the_instruments_and_add(make_page):
    page = make_page(FLUKE, OTHER)
    assert page.rows() == [BENCH_LABEL, "Hantek DSO2D15", "Fluke 123 · COM6", "Fluke 123 · COM7", ADD_LABEL]
    assert page.ids() == [BENCH, HANTEK.id, FLUKE.id, OTHER.id, None]


def test_selecting_a_row_switches_the_page(make_page):
    page = make_page(FLUKE, OTHER)
    seen: list[str] = []
    page.widget.selected.connect(seen.append)
    page.widget.instrument_list.select(OTHER.id)
    assert page.widget.current() == OTHER.id and seen == [OTHER.id]
    assert page.widget.visible_plot() is page.panel(OTHER.id).view
    page.widget.select(BENCH)
    assert page.widget.current() == BENCH and seen[-1] == BENCH
    assert page.widget.instrument_list.current_id() == BENCH


def test_the_add_row_asks_and_leaves_the_page_where_it_was(make_page):
    page = make_page(FLUKE)
    asked: list[bool] = []
    page.widget.add_requested.connect(lambda: asked.append(True))
    page.widget.select(FLUKE.id)
    page.widget.instrument_list.setCurrentRow(page.ids().index(None))
    assert asked == [True] and page.widget.current() == FLUKE.id


def test_a_capture_saved_by_either_page_reaches_the_window(make_page):
    page = make_page(FLUKE)
    saved: list[object] = []
    told: list[str] = []
    page.widget.capture_saved.connect(saved.append)
    page.widget.message.connect(told.append)
    page.capture_tab.capture_saved.emit("hantek record")
    page.capture_tab.message.emit("the scope is busy")
    page.panel(FLUKE.id).capture_saved.emit("fluke record")
    page.panel(FLUKE.id).message.emit("the meter refused")
    assert saved == ["hantek record", "fluke record"]
    assert told == ["the scope is busy", "the meter refused"]


def test_reload_adds_a_panel_for_a_meter_that_appeared(make_page, registry):
    page = make_page(FLUKE)
    assert sorted(page.widget.panels) == ["fluke123", "hantek"]
    registry(FLUKE, OTHER)
    page.widget.reload()
    assert sorted(page.widget.panels) == ["fluke123", "fluke123-2", "hantek"]
    assert page.worker(OTHER.id) is not None
    assert page.rows()[2:4] == ["Fluke 123 · COM6", "Fluke 123 · COM7"]


def test_reload_rebuilds_a_panel_whose_port_changed(make_page, registry):
    page = make_page(FLUKE)
    before, worker = page.panel(FLUKE.id), page.worker(FLUKE.id)
    registry(InstrumentConfig(FLUKE.id, FLUKE.model, "COM9"))
    page.widget.reload()
    assert page.panel(FLUKE.id) is not before
    assert page.panel(FLUKE.id).config.port == "COM9"
    assert "shutdown" in worker.calls                     # its worker is stopped and its saves drained
    assert page.widget.current() == "hantek"              # its page went away under the selection


def test_a_changed_model_replaces_the_panel_it_built(make_page):
    page = make_page(FLUKE)
    before, worker = page.panel(FLUKE.id), page.worker(FLUKE.id)
    page.widget.set_instruments([HANTEK, InstrumentConfig(FLUKE.id, "fluke123", FLUKE.port)])
    assert page.panel(FLUKE.id) is before                 # nothing about it changed
    page.widget.set_instruments([HANTEK, InstrumentConfig(FLUKE.id, "dso2d15", FLUKE.port)])
    assert FLUKE.id not in page.widget.panels             # a meter panel no longer fits this entry
    assert "shutdown" in worker.calls


def test_reload_keeps_the_panel_and_the_worker_of_an_unchanged_meter(make_page):
    page = make_page(FLUKE, OTHER)
    before = page.panel(FLUKE.id)
    page.widget.select(FLUKE.id)
    page.widget.reload()
    assert page.panel(FLUKE.id) is before
    assert page.worker(FLUKE.id).calls == []              # nothing was asked of it, and it was not stopped
    assert page.widget.current() == FLUKE.id              # and the person is still looking at it
    assert page.widget.instrument_list.current_id() == FLUKE.id


def test_a_removed_meter_is_shut_down_and_its_page_goes(make_page, registry):
    page = make_page(FLUKE, OTHER)
    page.widget.select(OTHER.id)
    worker = page.worker(OTHER.id)
    registry(FLUKE)
    page.widget.reload()
    assert OTHER.id not in page.widget.panels
    assert "shutdown" in worker.calls
    assert page.widget.current() == "hantek"
    assert page.rows() == [BENCH_LABEL, "Hantek DSO2D15", "Fluke 123 · COM6", ADD_LABEL]


def test_the_dots_come_from_the_service_status(make_page):
    page = make_page(FLUKE, OTHER)
    listing = page.widget.instrument_list
    status = {"usb": "ok", "holder": None, "clients": [], "instruments": {
        FLUKE.id: _slot(FLUKE.id, "COM6", state="open",
                        holder={"name": "notebook", "pid": 99, "kind": "client"}),
        OTHER.id: _slot(OTHER.id, "COM7", state="error", error="could not open COM7")}}
    page.widget.set_status(status, ME)
    assert listing.state_of(FLUKE.id) == "amber"
    assert listing.state_of(OTHER.id) == "red"
    assert listing.state_of(HANTEK.id) == "green"
    assert "could not open COM7" in listing.tooltip_of(OTHER.id)
    page.widget.set_status({"usb": "error", "holder": None, "clients": []}, ME)   # a v1 service knows no meters
    assert listing.state_of(FLUKE.id) == "red" and listing.state_of(HANTEK.id) == "red"
    page.widget.set_status(None, ME)                      # no service at all
    assert listing.state_of(HANTEK.id) == "red" and listing.state_of(OTHER.id) == "red"


def test_each_panel_shows_the_status_of_its_own_meter(make_page):
    page = make_page(FLUKE, OTHER)
    page.widget.set_status({"instruments": {OTHER.id: _slot(OTHER.id, "COM7", state="error",
                                                            error="the cable is out")}}, ME)
    assert "the cable is out" in page.panel(OTHER.id).status_label.text()
    assert not page.panel(OTHER.id).capture_ab_button.isEnabled()
    assert page.panel(OTHER.id).refresh_button.isEnabled()
    assert page.panel(FLUKE.id).capture_ab_button.isEnabled()   # its slot is simply not there yet
    assert not page.panel(FLUKE.id).status_label.text()


def test_close_stops_every_worker_and_drains_every_page(make_page):
    page = make_page(FLUKE, OTHER)
    workers = list(page.workers)
    page.widget.stop_workers()                    # no capture can arrive after the saves are drained
    assert [w.calls.count("shutdown") for w in workers] == [1, 1]
    page.widget.stop_workers()                    # a worker is stopped once, not twice
    assert [w.calls.count("shutdown") for w in workers] == [1, 1]
    page.widget.shutdown()                        # then every page's saves, the capture tab's too
    assert page.capture_tab.calls == ["shutdown"]
