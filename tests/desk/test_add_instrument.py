"""AddInstrumentDialog: the instrument list's "+ Add instrument…" row, and what Add and Remove change.

`rig` is the in-process service of the service tests, so an Add really does write the instrument list, reach
the running service through a sharing protocol-2 connection and make it read the list again, and a Remove
really does take its slot away. The autouse fixtures of `conftest.py` keep the owner's registry, any service
process, any real serial port and any modal dialog away from all of it; every wait is bounded.
"""
from __future__ import annotations

import functools
import json
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QThreadPool  # noqa: E402
from PySide6.QtWidgets import QFileDialog  # noqa: E402
from shiboken6 import isValid  # noqa: E402

from metrideck.desk.add_instrument import AddInstrumentDialog  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.instruments_page import ADD_LABEL, InstrumentsPage  # noqa: E402
from metrideck.desk.library import Library  # noqa: E402
from metrideck.desk.meters_page import MetersPage  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.errors import DsoError  # noqa: E402
from metrideck.fake import FakeTransport  # noqa: E402
from metrideck.instruments import registry  # noqa: E402
from metrideck.instruments.registry import HANTEK, Found, InstrumentConfig  # noqa: E402
from metrideck.service import client as client_module  # noqa: E402
from metrideck.service import launch  # noqa: E402
from metrideck.service.client import RemoteTransport  # noqa: E402

from auxio.rig import MODBUS, TEXT  # noqa: E402
from service import test_slots  # noqa: E402
from service.conftest import call, wait_until  # noqa: E402
from .looks import press, says  # noqa: E402
from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_instruments_page import StubCaptureTab  # noqa: E402
from .test_window import StubWorker  # noqa: E402

no_link_pauses = test_slots.no_link_pauses
FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")
OTHER = InstrumentConfig("fluke123-2", "fluke123", "COM7")
NEW = InstrumentConfig("fluke123-3", "fluke123", "COM8")


class LiveBench(test_slots.Bench):
    """The meters of `test_slots`, plus a simulated meter for whatever instrument the list comes to name."""

    def open(self, config):
        self.ports.setdefault(config.id, test_slots.MeterPort())
        return super().open(config)


@pytest.fixture
def rig(make_service):
    """The in-process bench service, reading the instrument list as a real service does - which is what the
    dialog's connection has to reach. (`test_slots.rig` does not read it, so its reload would be a no-op.)"""
    bench = LiveBench(test_slots.FLUKE, test_slots.FLUKE2)
    hantek = FakeTransport()

    def factory(resource, ms):
        hantek.closed = False
        return hantek

    service, endpoint = make_service(
        factory, instruments=[HANTEK, test_slots.FLUKE, test_slots.FLUKE2], open_fluke_link=bench.open,
        load_registry=functools.partial(registry.load_instruments, strict=True))
    rig = test_slots.Rig(service, endpoint, bench, hantek)
    yield rig
    for port in bench.ports.values():                # never leave a gate shut under the service's stop()
        port.gated = None
        port.gate.set()
    for sock in rig.sockets:
        sock.close()


@pytest.fixture(autouse=True)
def _own_service_dir(tmp_path, monkeypatch):
    """Never the owner's running service: the endpoint file of these tests lives in this test's folder."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))


@pytest.fixture(autouse=True)
def _no_job_outlives_the_test(_own_service_dir):
    """Every dialog job runs on the global pool, which no dialog waits for: wait here, before monkeypatch puts
    the owner's METRIDECK_SERVICE_DIR / METRIDECK_INSTRUMENTS back (this fixture depends on the one that set
    them, so it is torn down first). A job that outlived its test could reach the owner's running service."""
    yield
    assert QThreadPool.globalInstance().waitForDone(30_000), "a dialog job was still running 30 s after its test"


@pytest.fixture
def registry_file(tmp_path, monkeypatch):
    """The instrument list the dialog and the page read: the Hantek, then whatever `write` puts in the file."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))

    def write(*configs: InstrumentConfig) -> None:
        registry.instruments_path().write_text(json.dumps({"format": 1, "instruments": [
            {"id": c.id, "model": c.model, "port": c.port} for c in configs]}), encoding="utf-8")
    return write


class Page:
    """`InstrumentsPage` (Waveforms) + `MetersPage` (Meters), wired together the way `MainWindow` drives them."""

    def __init__(self, widget: InstrumentsPage, meters: MetersPage, workers: list[object]) -> None:
        self.widget, self.meters, self.workers = widget, meters, workers
        widget.add_requested.connect(widget.open_add_dialog)
        widget.instruments_changed.connect(meters.reload)
        meters.instruments_changed.connect(widget.sync_bench)

    @property
    def panels(self) -> dict[str, object]:
        return {**self.widget.panels, **self.meters.panels}

    def worker(self, ident: str):
        return self.meters.panels[ident].worker

    def current(self) -> str:
        return self.widget.current()

    def open_add_dialog(self) -> AddInstrumentDialog:
        self.widget.open_add_dialog()
        assert self.widget.add_dialog is not None
        return self.widget.add_dialog


@pytest.fixture
def make_page(qtbot, registry_file, tmp_path):
    """`make_page(FLUKE, OTHER)`, optionally with real `FlukeWorker`s; everything is closed afterwards."""
    pages: list[Page] = []

    def make(*configs: InstrumentConfig, real_workers: bool = False,
             library: Library | None = None) -> Page:
        registry_file(*configs)
        workers: list[object] = []

        def make_worker(instrument_id: str):
            worker = FlukeWorker(instrument_id).start() if real_workers else StubFlukeWorker(instrument_id)
            workers.append(worker)
            return worker

        lib = library or Library(tmp_path / "library")
        cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=lib.dir, reports_dir=tmp_path / "reports")
        meters = MetersPage(lib, cfg, make_worker)
        qtbot.addWidget(meters)
        widget = InstrumentsPage(StubCaptureTab(), lib, meter_panels=meters.panels)
        qtbot.addWidget(widget)
        pages.append(Page(widget, meters, workers))
        return pages[-1]

    try:
        yield make
    finally:
        for page in pages:
            if page.widget.add_dialog is not None:
                page.widget.add_dialog.close()
            page.meters.stop_workers()
            page.widget.stop_workers()
            page.meters.shutdown()
            page.widget.shutdown()


def build_dialog(qtbot, **kw) -> AddInstrumentDialog:
    dialog = AddInstrumentDialog(**kw)
    qtbot.addWidget(dialog)
    dialog.show()
    return dialog


def press_add(dialog: AddInstrumentDialog, port: str, model: str = "fluke123") -> None:
    dialog.model_combo.setCurrentIndex(dialog.model_combo.findData(model))
    dialog.port_combo.setCurrentText(port)
    dialog.add_button.click()


class Gate:
    """Stops one of the dialog's background jobs where a real one would wait, until the test lets it go."""

    def __init__(self, hold_s: float = 3.0) -> None:
        self.entered = threading.Event()        # the job is stopped here
        self.leave = threading.Event()          # the test lets it go with this
        self.finished = threading.Event()       # and the job has run past the gate
        self.hold_s = hold_s                    # a gate nobody releases must still let the job end

    def wait_here(self) -> None:                # called on the job's own thread
        self.entered.set()
        self.leave.wait(self.hold_s)

    def release(self) -> None:
        self.leave.set()


@pytest.fixture
def gates():
    """`gate = gates()` for each job a test stops. Every gate is released and the job's pool waited for
    before the test ends: no dialog job may outlive the test that started it."""
    made: list[Gate] = []

    def new() -> Gate:
        gate = Gate()
        made.append(gate)
        return gate

    try:
        yield new
    finally:
        for gate in made:
            gate.release()
        QThreadPool.globalInstance().waitForDone(30_000)


@pytest.fixture
def gated_add(monkeypatch, gates):
    """Holds `registry.add_instrument` on the job's thread until the returned gate is released - the wait an
    Add makes for the instrument list's lock, which a scan elsewhere can hold for up to a minute."""
    real = registry.add_instrument

    def install() -> Gate:
        gate = gates()

        def add(model, port, *, id=None, path=None):       # noqa: A002 - the registry's own signature
            gate.wait_here()
            config = real(model, port, id=id, path=path)
            gate.finished.set()
            return config

        monkeypatch.setattr(registry, "add_instrument", add)
        return gate

    return install


# ---- opening it, from the list and from the window ---------------------------------------------------

def test_the_add_row_opens_one_dialog_and_closing_it_allows_another(make_page):
    page = make_page(FLUKE)
    first = page.open_add_dialog()
    assert first.isVisible()
    page.widget.instrument_list.setCurrentRow(page.widget.instrument_list.ids().index(None))
    assert page.widget.add_dialog is first, "the Add row made a second dialog"
    assert page.current() == HANTEK.id                  # the row is not a page: the list went back
    first.close()
    assert page.widget.add_dialog is None
    assert page.open_add_dialog() is not first


def test_the_window_opens_the_add_dialog_from_the_add_row(qtbot, tmp_path, registry_file):
    registry_file(FLUKE)
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), StubWorker(), make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win)
    listing = win.instruments_page.instrument_list
    assert listing.item(listing.ids().index(None)).text() == ADD_LABEL
    listing.setCurrentRow(listing.ids().index(None))
    dialog = win.instruments_page.add_dialog
    assert isinstance(dialog, AddInstrumentDialog)
    assert win.instruments_page.current() == HANTEK.id
    assert not any("instruments add" in text for _when, text in win.messages), "it still only says where to add"


def test_demo_mode_switches_the_scan_off_in_the_dialog_it_opens(make_page):
    page = make_page()
    assert page.open_add_dialog().scan_button.isEnabled()
    page.widget.add_dialog.close()
    page.widget.set_demo(True)
    dialog = page.open_add_dialog()
    assert not dialog.scan_button.isEnabled()
    assert "demo" in dialog.scan_button.toolTip().lower()


def test_the_demo_marks_its_window_so_the_dialog_cannot_scan(qtbot, tmp_path, registry_file):
    from metrideck.desk import demo

    registry_file()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), StubWorker(), make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win)
    demo.install_controls(win)
    assert win.instruments_page.demo is True
    win.instruments_page.open_add_dialog()
    assert not win.instruments_page.add_dialog.scan_button.isEnabled()


def test_scan_disabled_in_demo(qtbot):
    dialog = build_dialog(qtbot, demo=True, list_ports=lambda: ["COM6"])
    assert not dialog.scan_button.isEnabled()
    assert "demo" in dialog.scan_button.toolTip().lower()


# ---- closing it while a job is still running ---------------------------------------------------------

def test_closing_the_dialog_while_its_job_runs_does_not_wait_for_it(qtbot, make_page, gated_add):
    """An Add waits up to a minute for the instrument list's lock, and a person closing the dialog is not
    asking to wait for that: it returns at once, and the dialog that still has a job is not forgotten."""
    page = make_page(FLUKE)
    dialog = page.open_add_dialog()
    gate = gated_add()
    press_add(dialog, "COM8")
    assert gate.entered.wait(10), "the add never reached the instrument list"

    started = time.monotonic()
    dialog.close()
    took = time.monotonic() - started
    assert took < 1.0, f"closing the dialog waited {took:.1f} s for its job"
    assert page.widget.add_dialog is dialog, "the dialog still working was dropped"
    assert not dialog.isVisible()


def test_the_add_row_while_a_job_runs_brings_that_same_dialog_back(qtbot, make_page, gated_add):
    """The job is still going, so the Add row must show the dialog that owns it: a second dialog would
    start a second job on the same instrument list, its buttons enabled while the first is unsaved."""
    page = make_page(FLUKE)
    dialog = page.open_add_dialog()
    gate = gated_add()
    press_add(dialog, "COM8")
    assert gate.entered.wait(10), "the add never reached the instrument list"
    dialog.close()

    listing = page.widget.instrument_list
    listing.setCurrentRow(listing.ids().index(None))            # "+ Add instrument…" again
    assert page.widget.add_dialog is dialog, "the Add row opened a second dialog over the running job"
    assert dialog.isVisible()
    assert not dialog.add_button.isEnabled()                    # it cannot start a second job either


def test_the_closed_dialog_is_deleted_once_its_job_lands(qtbot, make_page, gated_add):
    """Kept while its job runs (the job reports back into it), and gone once that job has landed: nothing
    else holds it, and the Add row makes a working dialog again."""
    page = make_page(FLUKE)
    dialog = page.open_add_dialog()
    gate = gated_add()
    press_add(dialog, "COM8")
    assert gate.entered.wait(10), "the add never reached the instrument list"
    dialog.close()

    gate.release()
    qtbot.waitUntil(lambda: not isValid(dialog), timeout=10000)
    assert page.widget.add_dialog is None
    assert page.open_add_dialog() is not dialog
    # the change the job was making is kept: it was saved before its dialog went away
    assert registry.load_instruments() == [HANTEK, FLUKE, InstrumentConfig("fluke123-2", "fluke123", "COM8")]


def test_closing_the_window_while_the_dialog_job_runs_does_not_wait_for_it(qtbot, tmp_path, registry_file,
                                                                          gated_add):
    """Closing MetriDeck must not wait on a dialog job either, and the job that lands afterwards may not
    touch what has gone: its change stays saved, its dialog goes, and nothing is raised."""
    registry_file(FLUKE)
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), StubWorker(), make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win)
    win.show()
    page = win.instruments_page
    page.open_add_dialog()
    dialog = page.add_dialog
    gate = gated_add()
    press_add(dialog, "COM8")
    assert gate.entered.wait(10), "the add never reached the instrument list"

    started = time.monotonic()
    win.close()
    took = time.monotonic() - started
    assert took < 1.0, f"closing the window waited {took:.1f} s for the dialog's job"
    assert page.add_dialog is dialog, "the dialog still working was dropped"
    assert not dialog.isVisible()

    gate.release()
    qtbot.waitUntil(lambda: not isValid(dialog), timeout=10000)
    assert page.add_dialog is None
    assert registry.load_instruments() == [HANTEK, FLUKE, InstrumentConfig("fluke123-2", "fluke123", "COM8")]


def test_destroying_the_dialog_does_not_wait_for_its_job(qtbot, registry_file, gated_add):
    """A `QThreadPool`'s destructor waits for its tasks, so the dialog's jobs may not live in a pool the
    dialog owns: a dialog deleted while its Add waits for the list's lock would freeze the GUI for that wait."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    registry_file(FLUKE)
    dialog = AddInstrumentDialog(list_ports=lambda: [])       # not qtbot.addWidget: this one is deleted here
    dialog.show()
    gate = gated_add()
    press_add(dialog, "COM8")
    assert gate.entered.wait(10), "the add never reached the instrument list"

    started = time.monotonic()
    dialog.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    took = time.monotonic() - started
    assert took < 1.0, f"destroying the dialog waited {took:.1f} s for its job"

    gate.release()
    qtbot.waitUntil(lambda: gate.finished.is_set(), timeout=10000)   # no job outlives this test


# ---- adding ------------------------------------------------------------------------------------------

def test_add_writes_registry_and_reloads(qtbot, rig, make_page):
    page = make_page(FLUKE, OTHER)                     # as the bench's own slots, so the reload is a real change
    told: list[str] = []
    page.widget.message.connect(told.append)
    dialog = page.open_add_dialog()
    press_add(dialog, "com8")                          # lower case: the registry normalizes it

    wait_until(lambda: NEW.id in rig.status()["instruments"], timeout=20)
    assert rig.status()["instruments"][NEW.id]["port"] == "COM8"
    assert rig.status()["instruments"][NEW.id]["model"] == "fluke123"
    # the change is saved, the running service took it, and the page followed with a panel for the new meter
    qtbot.waitUntil(lambda: NEW.id in page.panels, timeout=10000)
    assert registry.load_instruments() == [HANTEK, FLUKE, OTHER, NEW]
    assert told and "restart" not in told[-1].lower() and registry.RELOAD_LOCKED not in told[-1]
    # and our connection is gone again: it said hello, asked for one reload, and said bye
    wait_until(lambda: rig.status()["clients"] == [], timeout=10)


def test_reload_while_hantek_held(qtbot, rig, make_page):
    """Another program is working with the scope: adding a meter is not queued behind it, because the
    connection that tells the service owns nothing."""
    held = rig.scope("pytest", share=False)
    call(held, {"op": "acquire"})
    assert test_slots.holder_name(rig.status()) == "pytest"

    page = make_page(FLUKE, OTHER)
    dialog = page.open_add_dialog()
    started = time.monotonic()
    press_add(dialog, "COM8")
    wait_until(lambda: NEW.id in rig.status()["instruments"], timeout=5)
    took = time.monotonic() - started
    assert took < 2.0, f"the add waited {took:.1f} s behind the program holding the scope"
    assert test_slots.holder_name(rig.status()) == "pytest"      # it never touched its scope
    qtbot.waitUntil(lambda: NEW.id in page.panels, timeout=10000)


def test_old_service_message_after_add(qtbot, rig, make_page, monkeypatch):
    """An older service would take our hello for the scope's and queue it for the scope's lock, so it is not
    asked to reload: the list is saved and the person is told to restart it."""
    page = make_page(FLUKE, OTHER)
    told: list[str] = []
    page.widget.message.connect(told.append)
    monkeypatch.setattr(launch, "fetch_status", lambda ep, timeout_s=1.0, **kw: {"usb": "ok"})   # protocol 1
    press_add(page.open_add_dialog(), "COM8")
    qtbot.waitUntil(lambda: bool(told), timeout=10000)
    assert "older" in told[-1] and "restart" in told[-1].lower()
    assert registry.load_instruments() == [HANTEK, FLUKE, OTHER, NEW]
    assert NEW.id not in rig.status()["instruments"]             # it was never asked to reload
    assert rig.status()["clients"] == []


def test_add_with_no_running_service_says_so(qtbot, make_page):
    """No service is running (and none may be started): the instrument is saved anyway, and the person is
    told when it will be used."""
    page = make_page()
    told: list[str] = []
    page.widget.message.connect(told.append)
    press_add(page.open_add_dialog(), "COM6")
    qtbot.waitUntil(lambda: bool(told), timeout=10000)
    assert "no metrideck service is running" in told[-1].lower() and "restart" not in told[-1].lower()
    assert registry.load_instruments() == [HANTEK, FLUKE]
    qtbot.waitUntil(lambda: FLUKE.id in page.panels, timeout=10000)


def test_a_locked_reload_gets_its_own_message(qtbot, rig, make_page, monkeypatch):
    """G3: the service could not reload because the instrument list is locked (a scan is running). The
    change is still saved; saying "after a restart" here would send the person to the wrong fix."""
    page = make_page(FLUKE, OTHER)
    told: list[str] = []
    page.widget.message.connect(told.append)

    def locked(self) -> dict:
        raise DsoError(registry.RELOAD_LOCKED)

    monkeypatch.setattr(RemoteTransport, "reload_instruments", locked)
    press_add(page.open_add_dialog(), "COM8")
    qtbot.waitUntil(lambda: bool(told), timeout=10000)
    assert registry.RELOAD_LOCKED in told[-1] and "restart" not in told[-1].lower()
    assert registry.load_instruments() == [HANTEK, FLUKE, OTHER, NEW]
    wait_until(lambda: rig.status()["clients"] == [], timeout=10)


def test_duplicate_port_refused_with_message(qtbot, rig, make_page):
    page = make_page(FLUKE, OTHER)
    told: list[str] = []
    page.widget.message.connect(told.append)
    press_add(page.open_add_dialog(), "com6")          # the first meter's port
    qtbot.waitUntil(lambda: bool(told), timeout=10000)
    assert "COM6" in told[-1] and "fluke123" in told[-1]
    assert registry.load_instruments() == [HANTEK, FLUKE, OTHER]     # nothing was added
    assert set(rig.status()["instruments"]) == {HANTEK.id, FLUKE.id, OTHER.id}   # and the service was not asked
    assert page.open_add_dialog().result_label.text() == told[-1]    # and the dialog says it too


def test_registry_and_service_work_run_off_the_gui_thread(qtbot, rig, make_page, monkeypatch):
    """The instrument list may wait a minute for its lock and the service is a socket round trip: neither may
    happen on the GUI thread, and both are reported back to it as a signal."""
    where: list[str] = []
    real_add = registry.add_instrument

    def add(model, port, *, id=None, path=None):       # noqa: A002
        where.append(threading.current_thread().name)
        return real_add(model, port, id=id, path=path)

    real_connect = RemoteTransport.connect

    def connect(ep, **kw):
        where.append(threading.current_thread().name)
        return real_connect(ep, **kw)

    page = make_page(FLUKE, OTHER)
    monkeypatch.setattr(registry, "add_instrument", add)
    monkeypatch.setattr(RemoteTransport, "connect", staticmethod(connect))
    press_add(page.open_add_dialog(), "COM8")
    wait_until(lambda: NEW.id in rig.status()["instruments"], timeout=20)
    assert len(where) == 2 and "MainThread" not in where


def test_the_connection_that_tells_the_service_owns_nothing(qtbot, rig, make_page, monkeypatch):
    """G8: the hello names no instrument - the Hantek is the default there, and sending it would put us in
    the scope's queue - it shares, speaks protocol 2, asks for exactly one reload, and says bye."""
    hello: dict = {}
    ops: list[str] = []
    real_send = client_module.send_msg

    def send(sock, header, payload=b""):
        if header.get("op") == "hello" and header.get("name") == "MetriDeck":
            hello.update(header)
        if hello:
            ops.append(header["op"])
        real_send(sock, header, payload)

    monkeypatch.setattr(client_module, "send_msg", send)
    page = make_page(FLUKE, OTHER)
    press_add(page.open_add_dialog(), "COM8")
    wait_until(lambda: NEW.id in rig.status()["instruments"], timeout=20)
    assert "instrument" not in hello and "port" not in hello
    assert (hello["kind"], hello["share"], hello["protocol"]) == ("client", True, 2)
    assert hello["name"] == "MetriDeck"
    wait_until(lambda: ops == ["hello", "reload_instruments", "bye"], timeout=10)


def test_closing_the_window_takes_the_add_dialog_with_it(qtbot, tmp_path, registry_file):
    """The dialog is a window of its own. Left open it would be the last window of the program, so closing
    the MetriDeck window closes it."""
    from PySide6.QtWidgets import QApplication

    registry_file()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), StubWorker(), make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win)
    win.show()
    dialog = win.instruments_page.add_dialog
    assert dialog is None
    win.instruments_page.open_add_dialog()
    assert win.instruments_page.add_dialog.isVisible()
    win.close()
    assert win.instruments_page.add_dialog is None
    left = [w for w in QApplication.instance().topLevelWidgets()
            if isinstance(w, AddInstrumentDialog) and w.isVisible()]
    assert left == []


# ---- scanning ----------------------------------------------------------------------------------------

def test_scan_results_fill_form(qtbot, registry_file):
    registry_file(FLUKE)
    where: list[str] = []

    def scan(**kw):
        where.append(threading.current_thread().name)
        return [Found("fluke123", "COM7", "FLUKE 123;V02.04"), Found("fluke123", "COM9", "FLUKE 123;V01.02")]

    dialog = build_dialog(qtbot, scan=scan, list_ports=lambda: ["COM3"])
    dialog.scan_button.click()
    assert not dialog.scan_button.isEnabled(), "the scan ran on the GUI thread"
    qtbot.waitUntil(lambda: dialog.results.count() == 2, timeout=10000)
    assert dialog.results.item(0).text() == "Fluke 123 on COM7 — FLUKE 123;V02.04"
    assert where and "MainThread" not in where
    assert dialog.scan_button.isEnabled()                       # it is over: the form may change again

    dialog.results.itemDoubleClicked.emit(dialog.results.item(0))
    assert dialog.model_combo.currentData() == "fluke123"
    assert dialog.port_combo.currentText() == "COM7"
    press_add(dialog, dialog.port_combo.currentText())          # the form it filled really adds that meter
    qtbot.waitUntil(lambda: len(registry.load_instruments()) == 3, timeout=10000)
    assert registry.load_instruments()[-1] == InstrumentConfig("fluke123-2", "fluke123", "COM7")


def test_a_scan_that_finds_nothing_says_so(qtbot, registry_file):
    dialog = build_dialog(qtbot, scan=lambda **kw: [], list_ports=lambda: [])
    dialog.scan_button.click()
    qtbot.waitUntil(lambda: dialog.scan_button.isEnabled(), timeout=10000)
    assert dialog.results.count() == 0
    assert "nothing" in dialog.scan_status.text().lower()


def test_a_scan_that_cannot_run_is_explained(qtbot, registry_file):
    def scan(**kw):
        raise DsoError("COM6 cannot be opened while the MetriDeck service owns it")

    told: list[str] = []
    dialog = build_dialog(qtbot, scan=scan, list_ports=lambda: [])
    dialog.message.connect(told.append)
    dialog.scan_button.click()
    qtbot.waitUntil(lambda: bool(told), timeout=10000)
    assert "COM6 cannot be opened" in told[-1]
    assert dialog.scan_button.isEnabled() and dialog.results.count() == 0


def test_port_combo_excludes_configured_ports(qtbot, registry_file):
    registry_file(FLUKE, OTHER)
    dialog = build_dialog(qtbot, list_ports=lambda: ["com3", "\\\\.\\COM6", "COM7", "COM7"])
    ports = [dialog.port_combo.itemText(row) for row in range(dialog.port_combo.count())]
    assert ports == ["COM3"]                          # COM6/COM7 are configured; the list has no duplicates


def test_the_configured_list_shows_what_is_set_up_and_the_hantek_cannot_be_removed(qtbot, registry_file):
    registry_file(FLUKE, OTHER)
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    assert dialog.configured_ids() == [HANTEK.id, FLUKE.id, OTHER.id]
    assert "built in" in dialog.configured_list.item(0).text().lower()
    dialog.select_configured(HANTEK.id)
    assert not dialog.remove_button.isEnabled(), "the Hantek can be removed"
    dialog.select_configured(OTHER.id)
    assert dialog.remove_button.isEnabled()


def test_two_of_one_kind_can_be_told_apart_in_the_list(qtbot, registry_file):
    registry_file(FLUKE, OTHER)
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    rows = [dialog.configured_list.item(row).text() for row in range(1, 3)]
    assert rows[0].endswith("· COM6") and rows[1].endswith("· COM7 · fluke123-2")


# ---- a name, and a board from its description file ------------------------------------------------------

@pytest.fixture
def profiles(tmp_path, monkeypatch):
    """The profile folder of this test. (The dialog is opened after this.)"""
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(tmp_path / "profiles"))
    REGISTRY.reload()
    yield tmp_path / "profiles"
    monkeypatch.delenv("METRIDECK_PROFILES_DIR")
    REGISTRY.reload()


@pytest.fixture
def from_a_file(tmp_path, monkeypatch, qtbot):
    """`from_a_file(dialog, text, name)`: somebody clicks **From a file…** and chooses one that says this."""
    (tmp_path / "Downloads").mkdir()

    def choose(dialog: AddInstrumentDialog, text: str = TEXT, name: str = "fixture.yaml"):
        path = tmp_path / "Downloads" / name
        path.write_text(text, "utf-8")
        monkeypatch.setattr("metrideck.desk.add_instrument.QFileDialog.getOpenFileName", lambda *_a, **_k: (str(path), ""))
        dialog.file_button.click()
        picker = next(d for d in dialog.findChildren(QFileDialog) if d.isVisible())
        assert not picker.isModal()
        picker.selectFile(str(path))
        picker.accept()
        qtbot.waitUntil(lambda: not dialog.busy(), timeout=10000)
        return path
    return choose


def models_in(dialog: AddInstrumentDialog) -> list[str]:
    return [dialog.model_combo.itemData(row) for row in range(dialog.model_combo.count())]


def test_a_board_is_added_from_its_file(qtbot, rig, make_page, profiles, from_a_file):
    page = make_page(FLUKE, OTHER)
    dialog = page.open_add_dialog()
    assert "bench-fixture" not in models_in(dialog)
    from_a_file(dialog)
    assert (profiles / "fixture.yaml").read_text("utf-8") == TEXT
    assert dialog.model_combo.currentData() == "bench-fixture" and models_in(dialog).count("bench-fixture") == 1
    assert "Bench fixture (Mega)" in dialog.result_label.text() and "Add" in dialog.result_label.text()
    dialog.port_combo.setCurrentText("COM9")
    dialog.add_button.click()
    wait_until(lambda: "bench-fixture" in rig.status()["instruments"], timeout=20)        # without a restart


def test_a_file_with_a_mistake_is_not_taken(qtbot, profiles, registry_file, from_a_file):
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    before, told = models_in(dialog), []
    dialog.message.connect(told.append)
    from_a_file(dialog, TEXT.replace("safe: off", "safe: maybe"))
    assert "maybe" in dialog.result_label.text() and dialog.result_label.text().startswith("Not used:") and told
    assert not profiles.exists() and models_in(dialog) == before and not dialog.question.isVisible()


def test_no_file_chosen(qtbot, profiles, registry_file, monkeypatch):
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    monkeypatch.setattr("metrideck.desk.add_instrument.QFileDialog.getOpenFileName", lambda *_a, **_k: ("", ""))
    dialog.file_button.click()
    dialog.findChild(QFileDialog).reject()
    assert not dialog.busy() and dialog.result_label.text() == ""


def test_a_file_that_would_be_replaced_is_asked_about_in_the_dialog(qtbot, profiles, registry_file, from_a_file):
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    from_a_file(dialog)
    assert not dialog.question.isVisible()
    new = TEXT.replace("Bench fixture (Mega)", "Fixture, new")
    path = from_a_file(dialog, new)
    assert dialog.question.isVisible() and str(profiles / "fixture.yaml") in says(dialog.question) and str(path) in \
        says(dialog.question)
    press(dialog.question, "Keep the old one")
    assert not dialog.question.isVisible() and (profiles / "fixture.yaml").read_text("utf-8") == TEXT
    from_a_file(dialog, new)
    press(dialog.question, "Replace it")
    qtbot.waitUntil(lambda: not dialog.busy(), timeout=10000)
    assert (profiles / "fixture.yaml").read_text("utf-8") == new and not dialog.question.isVisible()
    assert dialog.model_combo.currentText() == "Fixture, new" and models_in(dialog).count("bench-fixture") == 1


def test_the_question_goes_with_the_next_file(qtbot, profiles, registry_file, from_a_file):
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    from_a_file(dialog)
    from_a_file(dialog, TEXT.replace("(Mega)", "(Uno)"))
    assert dialog.question.isVisible()
    from_a_file(dialog, MODBUS, "relays.yaml")
    assert not dialog.question.isVisible() and dialog.model_combo.currentData() == "relay-module"


def test_the_name_is_empty_and_says_what_it_would_be(qtbot, profiles, registry_file, from_a_file):
    registry_file(FLUKE, OTHER)
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    dialog.model_combo.setCurrentIndex(dialog.model_combo.findData("fluke123"))
    assert dialog.name_edit.text() == "" and dialog.name_edit.placeholderText() == "fluke123-3"
    from_a_file(dialog)
    assert dialog.name_edit.placeholderText() == "bench-fixture"
    press_add(dialog, "COM8", "bench-fixture")
    qtbot.waitUntil(lambda: "bench-fixture" in dialog.configured_ids(), timeout=10000)
    assert dialog.name_edit.placeholderText() == "bench-fixture-2"


def test_a_name_of_ones_own(qtbot, registry_file):
    registry_file(FLUKE)
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    dialog.name_edit.setText(" left ")
    press_add(dialog, "COM8")
    qtbot.waitUntil(lambda: "left" in dialog.configured_ids(), timeout=10000)
    assert dialog.name_edit.text() == "", "the next one is another one"
    dialog.name_edit.setText("right")
    dialog.select_configured("left")
    dialog.remove_button.click()
    qtbot.waitUntil(lambda: "left" not in dialog.configured_ids(), timeout=10000)
    assert dialog.name_edit.text() == "right"


@pytest.mark.parametrize("name, words", [("left fixture", "a-z, 0-9 and '-'"), ("fluke123", "already used")])
def test_a_name_that_is_not_possible(qtbot, registry_file, name, words):
    registry_file(FLUKE)
    dialog = build_dialog(qtbot, list_ports=lambda: [])
    dialog.name_edit.setText(name)
    press_add(dialog, "COM8")
    qtbot.waitUntil(lambda: words in dialog.result_label.text(), timeout=10000)
    assert name in dialog.result_label.text() and dialog.name_edit.text() == name
    assert dialog.configured_ids() == [HANTEK.id, FLUKE.id]


# ---- removing ----------------------------------------------------------------------------------------

def test_remove_selected_instrument(qtbot, rig, make_page):
    page = make_page(FLUKE, OTHER)
    page.meters.select(OTHER.id)
    worker = page.worker(OTHER.id)
    told: list[str] = []
    page.widget.message.connect(told.append)

    dialog = page.open_add_dialog()
    dialog.select_configured(OTHER.id)
    dialog.remove_button.click()

    wait_until(lambda: OTHER.id not in rig.status()["instruments"], timeout=20)   # the service let the slot go
    qtbot.waitUntil(lambda: OTHER.id not in page.panels, timeout=10000)
    assert "shutdown" in worker.calls                 # its meter thread was stopped, and its saves drained
    assert page.meters.current() == FLUKE.id          # selection falls back to remaining meter
    assert page.current() == HANTEK.id
    assert registry.load_instruments() == [HANTEK, FLUKE]
    assert dialog.configured_ids() == [HANTEK.id, FLUKE.id]
    assert told and "restart" not in told[-1].lower()


def test_removing_an_instrument_with_no_service_running_still_removes_it(qtbot, make_page):
    page = make_page(FLUKE)
    told: list[str] = []
    page.widget.message.connect(told.append)
    dialog = page.open_add_dialog()
    dialog.select_configured(FLUKE.id)
    dialog.remove_button.click()
    qtbot.waitUntil(lambda: bool(told), timeout=10000)
    assert "no metrideck service is running" in told[-1].lower() and "restart" not in told[-1].lower()
    assert registry.load_instruments() == [HANTEK]
    qtbot.waitUntil(lambda: FLUKE.id not in page.panels, timeout=10000)
    assert "shutdown" in page.workers[0].calls


def test_remove_during_transfer(qtbot, rig, make_page, tmp_path):
    """A meter mid-transfer (its screen takes ~20 s) is removed: the removal completes once its worker has
    stopped, the transfer that never finished saves nothing, and no thread outlives the panel."""
    library = Library(tmp_path / "library")
    page = make_page(FLUKE, OTHER, real_workers=True, library=library)
    panel = page.panels[FLUKE.id]
    panel.capture_ab_button.click()                   # a capture that really finishes and saves
    qtbot.waitUntil(lambda: bool(library.list_captures()), timeout=30000)
    qtbot.waitUntil(lambda: panel.capture_ab_button.isEnabled(), timeout=10000)

    rig.port.arm("QW 11")                             # the next transfer stops in front of the meter
    panel.capture_ab_button.click()
    assert rig.port.entered.wait(10), "the meter was never reached"

    dialog = page.open_add_dialog()
    dialog.select_configured(FLUKE.id)
    started = time.monotonic()
    dialog.remove_button.click()
    qtbot.waitUntil(lambda: FLUKE.id not in page.panels, timeout=20000)
    took = time.monotonic() - started
    rig.port.gate.set()                               # the service finishes the transaction it was in
    assert took < 10, f"the removal waited {took:.1f} s for the meter"

    worker = panel.worker
    qtbot.waitUntil(lambda: worker.qthread.isFinished(), timeout=10000)   # no thread outlives the panel
    qtbot.wait(1000)                                  # a late capture would have been saved by now
    assert len(library.list_captures()) == 1           # the one that finished, once, and nothing else
    assert page.current() == HANTEK.id


# ---- the demo's own service (G7) ---------------------------------------------------------------------

def test_the_demo_service_really_reloads_its_instruments(qtbot, tmp_path, monkeypatch):
    """`metrideck --demo` has an in-process service. It reads the demo's own instrument list on a reload, so
    Add in the demo shows a new meter at once instead of only after a restart."""
    from metrideck.desk import demo

    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")
    with demo.session():
        assert registry.load_instruments() == [HANTEK, *demo.DEMO_INSTRUMENTS]
        dialog = build_dialog(qtbot, demo=True, list_ports=lambda: ["COM6"])
        told: list[str] = []
        dialog.change_finished.connect(told.append)
        press_add(dialog, "COM6")
        qtbot.waitUntil(lambda: bool(told), timeout=20000)
        assert "restart" not in told[-1].lower() and "no metrideck service is running" not in told[-1].lower()
        live = launch.fetch_status(launch.find_service(), protocol=2)
        assert live["instruments"]["fluke123-2"]["port"] == "COM6"    # its simulated meter, a new slot
        assert registry.load_instruments()[-1] == InstrumentConfig("fluke123-2", "fluke123", "COM6")
        assert launch.find_service() is not None


def test_the_demo_service_reads_the_list_it_started_with(tmp_path, monkeypatch):
    """The demo reloads the list `configure` wrote it, not wherever `METRIDECK_INSTRUMENTS` points when the
    reload happens: that environment belongs to whoever set it last (another program, or a later test)."""
    from metrideck.desk import demo

    monkeypatch.setattr(demo, "demo_root", lambda: tmp_path / "demo")
    with demo.session():
        monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "somewhere_else.json"))
        endpoint = launch.find_service()
        assert endpoint is not None
        connection = RemoteTransport.connect(endpoint, kind="client", share=True, protocol=2, name="MetriDeck")
        try:
            connection.reload_instruments()
        finally:
            connection.close()
        live = launch.fetch_status(endpoint, protocol=2)
        assert live["instruments"][demo.SIMULATED_METER.id]["port"] == demo.SIMULATED_METER.port
