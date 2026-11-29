"""The tray icon and the dark theme (Qt offscreen; skipped without PySide6)."""
import gc
import os
import threading
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from hantek_dso2000.service.theme import apply_dark  # noqa: E402
from hantek_dso2000.service.tray import ServiceTray  # noqa: E402

from .conftest import raw_client, wait_until  # noqa: E402


@pytest.fixture(autouse=True)
def _gc_on_gui_thread():
    """Automatic GC off during a test, a full collection on the GUI thread after it: a ServiceTray and its
    widgets are reference cycles, and the cyclic GC must not destroy them on a service thread (the deadlock
    class fixed in Scope Desk, see tests/desk/test_gc.py)."""
    was = gc.isenabled()
    gc.disable()
    yield
    app = QApplication.instance()
    if app is not None:
        app.processEvents()
    gc.collect()
    if was:
        gc.enable()


def test_dark_palette_applied(qtbot):
    app = QApplication.instance()
    apply_dark(app)
    pal = app.palette()
    assert pal.color(QPalette.Window).lightness() < 80
    assert pal.color(QPalette.WindowText).lightness() > 180
    assert app.style().objectName().lower() == "fusion"


def test_tray_tooltip_follows_status(qtbot, fake_service):
    service, fake, ep = fake_service
    tray = ServiceTray(service, QApplication.instance())
    try:
        assert tray.tooltip() == "Scope free"
        sock = raw_client(ep, name="pytest", pid=4)
        # a lifetime client (kind client, not share) holds the scope for as long as it is connected
        qtbot.waitUntil(lambda: tray.tooltip() == "In use by pytest (PID 4)", timeout=3000)
        assert tray.color_name() == "amber"
        service._usb = "error"
        service._changed()
        qtbot.waitUntil(lambda: tray.tooltip() == "Scope not connected", timeout=3000)
        assert tray.color_name() == "red"
    finally:
        tray.close()


def test_stop_asks_when_clients_connected(qtbot, fake_service, monkeypatch):
    service, fake, ep = fake_service
    tray = ServiceTray(service, QApplication.instance())
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a) or QMessageBox.StandardButton.No)
    try:
        sock = raw_client(ep, name="pytest", pid=4)
        wait_until(lambda: service.status()["clients"])
        tray.stop_service()
        assert asked
        assert not service.is_stopped()
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
        tray.stop_service()
        wait_until(service.is_stopped, 5)
    finally:
        tray.close()


def test_stop_does_not_block_the_qt_thread(qtbot, fake_service, monkeypatch):
    import threading
    import time

    service, fake, ep = fake_service
    tray = ServiceTray(service, QApplication.instance())
    real_stop = service.stop
    release = threading.Event()

    def slow_stop():
        release.wait(5)
        real_stop()

    monkeypatch.setattr(service, "stop", slow_stop)
    try:
        t0 = time.monotonic()
        tray.stop_service()
        assert time.monotonic() - t0 < 0.5
        assert not service.is_stopped()
        with qtbot.waitSignal(tray.stopped, timeout=5000):
            release.set()
    finally:
        release.set()
        tray.close()


class _Probe:
    def __init__(self, cycle):
        self.cycle = cycle
        cycle.append(self)


def test_tray_app_path_collects_garbage_on_the_gui_thread(qtbot, monkeypatch):
    """`_run_tray` (Qt on the main thread, many service threads) turns automatic GC off and collects on a
    GUI-thread timer instead."""
    from types import SimpleNamespace

    from hantek_dso2000.service import app as service_app
    from hantek_dso2000.service import tray as tray_mod

    monkeypatch.setattr(tray_mod, "ServiceTray",
                        lambda service, app: SimpleNamespace(stopped=SimpleNamespace(connect=lambda f: None),
                                                             close=lambda: None))
    seen = {}

    def fake_exec(*a):
        seen["gc_enabled"] = gc.isenabled()
        box = []
        box.append(box)                       # cyclic garbage
        ref = weakref.ref(_Probe(box))
        del box
        junk = [[] for _ in range(2000)]      # enough live allocations for the timer to collect
        qtbot.waitUntil(lambda: ref() is None, timeout=4000)
        seen["collected_on"] = threading.current_thread().name
        del junk
        return 0

    monkeypatch.setattr(QApplication, "exec", fake_exec)
    stopped = []
    service = SimpleNamespace(stop=lambda: stopped.append(True))
    import logging
    assert service_app._run_tray(service, logging.getLogger("test")) is True
    assert seen["gc_enabled"] is False
    assert seen["collected_on"] == "MainThread"
    assert stopped == [True]
