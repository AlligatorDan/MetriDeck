"""The tray icon and the dark theme (Qt offscreen; skipped without PySide6)."""
import gc
import logging
import os
import threading
import time
import weakref

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtGui import QPalette  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from metrideck.drivers.loader import REGISTRY  # noqa: E402
from metrideck.fake import FakeTransport  # noqa: E402
from metrideck.instruments.registry import HANTEK  # noqa: E402
from metrideck.outputs.client import OutputClient  # noqa: E402
from metrideck.outputs.sim import SimInstrument  # noqa: E402
from metrideck.service import tray as tray_module  # noqa: E402
from metrideck.service.theme import apply_dark  # noqa: E402
from metrideck.service.tray import ServiceTray  # noqa: E402

from . import test_slots  # noqa: E402
from .conftest import call, raw_client, wait_until  # noqa: E402
from .test_slots import FLUKE, FLUKE2, Bench, err, exchange, ok  # noqa: E402

no_link_pauses = test_slots.no_link_pauses                  # autouse here too


@pytest.fixture(autouse=True)
def _gc_on_gui_thread():
    """Automatic GC off during a test, a full collection on the GUI thread after it: a ServiceTray and its
    widgets are reference cycles, and the cyclic GC must not destroy them on a service thread (the deadlock
    class fixed in MetriDeck, see tests/desk/test_gc.py)."""
    was = gc.isenabled()
    gc.disable()
    yield
    app = QApplication.instance()
    if app is not None:
        app.processEvents()
    gc.collect()
    if was:
        gc.enable()


def test_summary_includes_locks_and_unattended_boards(fake_service):
    status = fake_service[0].status_v2()
    status["io_left"] = [{"model": "stray", "endpoint": "COM8", "outputs": ["heater"]}]
    status["unusable"] = {"broken": "bad file"}
    colour, words = tray_module._summary(status)
    assert colour == "red" and "heater" in words and "broken" in words
    status["unusable"], status["io_left"] = {}, []
    entry = {"model": "gone", "port": "COM7", "state": "idle", "holder": None}
    status["instruments"]["fixture"] = entry
    for what in ("io", "outputs"):
        entry[what] = {"latched": True}
        colour, words = tray_module._summary(status)
        assert colour == "amber" and "Safe State" in words
        entry.pop(what)


def test_failed_stop_check_can_be_retried(qtbot, fake_service, monkeypatch):
    service = fake_service[0]
    tray = ServiceTray(service, QApplication.instance())
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args))
    monkeypatch.setattr(service, "why_not_stop", lambda: 1 / 0)
    try:
        tray.stop_service()
        qtbot.waitUntil(lambda: bool(messages), timeout=1500)
        assert tray._agreed is None and not service.is_stopped()
    finally:
        tray.close()


def test_dark_palette_applied(qtbot):
    app = QApplication.instance()
    apply_dark(app)
    pal = app.palette()
    assert pal.color(QPalette.Window).lightness() < 80
    assert pal.color(QPalette.WindowText).lightness() > 180
    assert app.style().objectName().lower() == "fusion"


def test_the_tray_gives_its_dialogs_the_metrideck_icon(qtbot, fake_service):
    """The tray icon is the status dot; the service's own windows (Show clients, Stop service) carry MetriDeck's
    icon, as the desktop app's do."""
    from PySide6.QtGui import QIcon
    service, fake, ep = fake_service
    app = QApplication.instance()
    app.setWindowIcon(QIcon())
    tray = ServiceTray(service, app)
    try:
        assert sorted(s.width() for s in app.windowIcon().availableSizes()) == [16, 24, 32, 48, 64, 128, 256]
    finally:
        tray.close()


def test_tray_tooltip_follows_status(qtbot, fake_service):
    service, fake, ep = fake_service
    tray = ServiceTray(service, QApplication.instance())
    try:
        assert tray.tooltip() == "Scope free"
        # a lifetime client (kind client, not share) holds the scope for as long as it is connected
        with raw_client(ep, name="pytest", pid=4):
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
        with raw_client(ep, name="pytest", pid=4):
            wait_until(lambda: service.status()["clients"])
            tray.stop_service()
            qtbot.waitUntil(lambda: bool(asked), timeout=5000)
            assert not service.is_stopped()
            monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
            tray.stop_service()
            qtbot.waitUntil(service.is_stopped, timeout=5000)
    finally:
        tray.close()


def test_the_question_does_not_block_the_qt_thread(qtbot, fake_service, monkeypatch):
    """The service asks the instruments first, which may take a second."""
    service, fake, ep = fake_service
    tray, looks = ServiceTray(service, QApplication.instance()), threading.Event()
    monkeypatch.setattr(service, "before_a_stop", lambda: looks.wait(5) and "psu1 CH1 is on.")
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No)
    try:
        begun = time.monotonic()
        tray.stop_service()
        tray.stop_service()                                             # (nor is it asked twice)
        assert time.monotonic() - begun < 3
        looks.set()
        qtbot.waitUntil(lambda: bool(asked), timeout=5000)
        qtbot.wait(300)
        assert len(asked) == 1 and "psu1 CH1 is on." in asked[0] and not service.is_stopped()
    finally:
        looks.set()
        tray.close()


def test_what_has_changed_while_the_question_was_open_is_asked_too(qtbot, fake_service, monkeypatch):
    """A person may take a minute to answer. What is on then counts, not what was on before."""
    service, fake, ep = fake_service
    tray = ServiceTray(service, QApplication.instance())
    stays_on = ["psu1 CH1 is on."]
    monkeypatch.setattr(service, "before_a_stop", lambda: " ".join(stays_on))
    asked = []

    def question(*a, **k):
        asked.append(a[2])
        if len(asked) == 1:
            stays_on.append("load1 input is on.")
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", question)
    try:
        tray.stop_service()
        qtbot.waitUntil(service.is_stopped, timeout=5000)
        assert len(asked) == 2 and "load1" not in asked[0] and "load1 input is on." in asked[1]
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
        assert time.monotonic() - t0 < 3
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

    from metrideck.service import app as service_app
    from metrideck.service import tray as tray_mod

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
    service = SimpleNamespace(stop=lambda: stopped.append(True), wait=lambda timeout: False)
    assert service_app._run_tray(service, logging.getLogger("test")) is True
    assert seen["gc_enabled"] is False
    assert seen["collected_on"] == "MainThread"
    assert stopped == [True]


def test_a_service_that_ends_while_its_icon_is_made_ends_the_program(qtbot, fake_service, monkeypatch):
    """Its `stopped` comes before anybody listens, and the event loop then ran for ever."""
    from metrideck.service import app as service_app
    from metrideck.service import tray as tray_mod

    service, _fake, _ep = fake_service
    made = tray_mod.ServiceTray

    def made_too_late(*args):
        tray = made(*args)
        service.stop()
        tray._watcher.join(5)                       # it has said so
        return tray

    monkeypatch.setattr(tray_mod, "ServiceTray", made_too_late)
    hung = []
    QTimer.singleShot(5000, lambda: (hung.append(True), QApplication.instance().quit()))
    assert service_app._run_tray(service, logging.getLogger("test")) is True
    assert hung == []


# ---- one line per instrument --------------------------------------------------------------------------

@pytest.fixture
def metered(make_service):
    """A service with the Hantek and two meters (COM6, COM7); a reload reads `registry`."""
    bench = Bench(FLUKE, FLUKE2)
    registry = [HANTEK, FLUKE, FLUKE2]
    service, ep = make_service(lambda r, ms: FakeTransport(), instruments=list(registry),
                               open_fluke_link=bench.open, load_registry=lambda: list(registry))
    sockets = []

    def client(name, pid, *, instrument, share=True, kind="client"):
        s = raw_client(ep, name=name, pid=pid, kind=kind, share=share, protocol=2, instrument=instrument)
        s.settimeout(20)
        sockets.append(s)
        return s

    yield service, bench, client, registry
    for s in sockets:
        s.close()


def shows(qtbot, tray, colour, *lines):
    tip = "\n".join(lines)
    try:
        qtbot.waitUntil(lambda: (tray.tooltip(), tray.color_name()) == (tip, colour), timeout=5000)
    except Exception:
        assert (tray.tooltip(), tray.color_name()) == (tip, colour)
        raise


def test_tray_hantek_only_unchanged(qtbot, fake_service):
    service, fake, ep = fake_service
    tray = ServiceTray(service, QApplication.instance())
    try:
        shows(qtbot, tray, "green", "Scope free")
        sock = raw_client(ep, name="pytest", pid=12, share=True, protocol=2)
        shows(qtbot, tray, "green", "Scope free")
        ok(call(sock, {"op": "acquire"}))
        shows(qtbot, tray, "amber", "In use by pytest (PID 12)")
        service._usb = "error"
        service._changed()
        shows(qtbot, tray, "red", "Scope not connected")      # an error outranks a holder
        sock.close()
    finally:
        tray.close()


def test_tray_mixed_states_and_red_precedence(qtbot, metered):
    service, bench, client, _ = metered
    tray = ServiceTray(service, QApplication.instance())
    try:
        shows(qtbot, tray, "green", "Hantek DSO2D15: free", "Fluke 123 (COM6): free",
              "Fluke 123 (COM7): free")
        a = client("pytest", 12, instrument="fluke123")
        ok(call(a, {"op": "acquire"}))
        shows(qtbot, tray, "amber", "Hantek DSO2D15: free", "Fluke 123 (COM6): in use by pytest (PID 12)",
              "Fluke 123 (COM7): free")
        bench.failures.append(PermissionError(13, "Access is denied", "COM7"))
        b = client("cli", 13, instrument="fluke123-2")
        message = err(exchange(b, "IS"))
        error = service.status_v2()["instruments"]["fluke123-2"]["error"]
        assert "Access is denied" in error and error in message
        shows(qtbot, tray, "red", "Hantek DSO2D15: free", "Fluke 123 (COM6): in use by pytest (PID 12)",
              f"Fluke 123 (COM7): error: {error}")
        ok(exchange(b, "IS"))                                 # the next op opens the port
        shows(qtbot, tray, "amber", "Hantek DSO2D15: free", "Fluke 123 (COM6): in use by pytest (PID 12)",
              "Fluke 123 (COM7): free")
        ok(call(a, {"op": "release"}))
        shows(qtbot, tray, "green", "Hantek DSO2D15: free", "Fluke 123 (COM6): free",
              "Fluke 123 (COM7): free")
    finally:
        tray.close()


def test_tray_hantek_line_among_meters(qtbot, metered):
    service, bench, client, _ = metered
    tray = ServiceTray(service, QApplication.instance())
    try:
        h = client("pytest", 12, instrument="hantek", share=False)
        shows(qtbot, tray, "amber", "Hantek DSO2D15: in use by pytest (PID 12)", "Fluke 123 (COM6): free",
              "Fluke 123 (COM7): free")
        service._usb = "error"
        service._changed()
        shows(qtbot, tray, "red", "Hantek DSO2D15: error: not connected", "Fluke 123 (COM6): free",
              "Fluke 123 (COM7): free")
        h.close()
    finally:
        tray.close()


def test_tray_follows_a_reload(qtbot, metered):
    service, bench, client, registry = metered
    tray = ServiceTray(service, QApplication.instance())
    try:
        del registry[2]
        service.reload_instruments()
        shows(qtbot, tray, "green", "Hantek DSO2D15: free", "Fluke 123 (COM6): free")
        del registry[1]
        service.reload_instruments()
        shows(qtbot, tray, "green", "Scope free")             # only the Hantek: as it always was
    finally:
        tray.close()


@pytest.fixture
def described(make_io):  # noqa: F811
    """A board and a supply, as their description files have them: neither is in MetriDeck's own table of models."""
    return make_io(power={"psu1": SimInstrument(REGISTRY.get("siglent-spd3303x").profile)})


def test_tray_with_instruments_that_have_a_description_file(qtbot, described):
    """(Without the name it needs, the tray icon could not be made, and the service ended as soon as it had begun.)"""
    tray = ServiceTray(described.service, QApplication.instance())
    hantek, supply, board = "Hantek DSO2D15: free", "Siglent SPD3303X-E (PSU) (tcp://127.0.0.1:5025)", "Bench fixture (Mega) (COM7)"
    try:
        shows(qtbot, tray, "green", hantek, f"{supply}: free", f"{board}: free")
        psu = OutputClient.connect(described.endpoint, "psu1", name="charger.py")
        psu.apply("CH1", volts=5.0, amps=0.5, on=True)
        shows(qtbot, tray, "amber", hantek, f"{supply}: controlled by charger.py (PID {os.getpid()})", f"{board}: free")
        script = described.client("fans.py")
        script.set("dut_power", "on")
        shows(qtbot, tray, "amber", hantek, f"{supply}: controlled by charger.py (PID {os.getpid()})",
              f"{board}: controlled by fans.py (PID {os.getpid()})")
        psu.close()
        script.close()
        described.board.unplug()
        qtbot.waitUntil(lambda: tray.color_name() == "red" and f"{board}: error: " in tray.tooltip(), timeout=10000)
    finally:
        tray.close()


def test_tray_with_a_model_that_nobody_knows_any_more(qtbot, metered, monkeypatch):
    """Its file has been taken away, for example. It is still listed, and the service still has it."""
    service, _bench, _client, _ = metered
    status = service.status_v2()
    status["instruments"]["fluke123"]["model"] = "gone"
    monkeypatch.setattr(service, "status_v2", lambda: status)
    tray = ServiceTray(service, QApplication.instance())
    try:
        shows(qtbot, tray, "green", "Hantek DSO2D15: free", "gone (COM6): free", "Fluke 123 (COM7): free")
    finally:
        tray.close()


@pytest.mark.parametrize("at", ["__init__", "_show"])
def test_the_service_goes_on_without_its_tray_icon(qtbot, metered, monkeypatch, caplog, at):
    """Whatever is wrong with the icon, the instruments need the service."""
    from metrideck.service import app as service_app

    service, _bench, _client, _ = metered

    def broken(*_args):
        raise RuntimeError("no icon today")
    monkeypatch.setattr(ServiceTray, at, broken)
    with caplog.at_level("ERROR"):
        assert service_app._run_tray(service, logging.getLogger("test")) is False
    assert not service.is_stopped() and "no icon today" in caplog.text and gc.isenabled()
    service._changed()                                      # (nobody listens any more who is not there)


def test_a_change_that_the_icon_cannot_show_is_logged(qtbot, metered, monkeypatch, caplog):
    service, _bench, _client, _ = metered
    tray = ServiceTray(service, QApplication.instance())
    try:
        with monkeypatch.context() as patched:
            patched.setattr(tray_module, "_summary", lambda _status: 1 / 0)
            with caplog.at_level("ERROR"):
                service._changed()
                qtbot.waitUntil(lambda: "ZeroDivisionError" in caplog.text, timeout=3000)
        service._changed()
        shows(qtbot, tray, "green", "Hantek DSO2D15: free", "Fluke 123 (COM6): free", "Fluke 123 (COM7): free")
    finally:
        tray.close()


def test_stop_warning_and_client_list_count_meter_clients(qtbot, metered, monkeypatch):
    service, bench, client, _ = metered
    tray = ServiceTray(service, QApplication.instance())
    asked, informed = [], []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: informed.append(a[2]))
    try:
        client("pytest", 12, instrument="fluke123")           # the only client is a meter's
        qtbot.waitUntil(lambda: tray.client_count() == 1, timeout=3000)
        tray.stop_service()
        qtbot.waitUntil(lambda: len(asked) == 1, timeout=3000)
        assert asked == ["These programs are connected: pytest (PID 12).\nStop the service anyway?"]
        assert not service.is_stopped()
        client("scope-user", 13, instrument="hantek")
        client("logger", 14, instrument="fluke123-2")
        tray.stop_service()
        qtbot.waitUntil(lambda: len(asked) == 2, timeout=3000)
        assert asked[1] == ("These programs are connected: pytest (PID 12), scope-user (PID 13), "
                            "logger (PID 14).\nStop the service anyway?")
        tray.show_clients()
        assert informed == ["pytest (PID 12)\nscope-user (PID 13)\nlogger (PID 14)"]
        qtbot.waitUntil(lambda: tray.client_count() == 3, timeout=3000)
    finally:
        tray.close()


def test_stop_asks_if_a_supply_stays_on_while_the_boards_go_safe(qtbot, fake_service, monkeypatch):
    service, _fake, _ep = fake_service
    tray = ServiceTray(service, QApplication.instance())
    asked, answers = [], [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or answers.pop(0))
    monkeypatch.setattr(service, "before_a_stop", lambda: "When the service stops, this stays as it is: psu1 CH1 is on.")
    try:
        tray.stop_service()
        qtbot.waitUntil(lambda: len(asked) == 1, timeout=3000)
        assert asked == ["When the service stops, this stays as it is: psu1 CH1 is on. To switch everything off first, in "
                         "the right order: metrideck safe.\nStop the service anyway?"]
        assert not service.wait(0.3)
        tray.stop_service()
        qtbot.waitUntil(service.is_stopped, timeout=5000)
    finally:
        tray.close()


def test_safe_state_from_the_tray(qtbot, described, monkeypatch):
    """At once, without a question and without MetriDeck. It works also while the desktop is closed."""
    service, asked = described.service, []
    psu = OutputClient.connect(described.endpoint, "psu1", name="charger.py")
    psu.apply("CH1", volts=5.0, amps=0.5, on=True)
    real = service.bench_safe
    monkeypatch.setattr(service, "bench_safe", lambda by, pid: asked.append((by, threading.current_thread())) or real(by, pid))
    tray = ServiceTray(service, QApplication.instance())
    try:
        (action,) = [a for a in tray._menu.actions() if "Safe State" in a.text()]
        assert action.isVisible()
        action.trigger()
        window = tray._safe_window
        qtbot.waitUntil(window.isVisible, timeout=10000)
        assert psu.view().output("CH1").state == "off" and "CH1" in window.text()
        (by, thread), = asked
        assert by == "the tray icon" and thread is not threading.main_thread()
        assert not window.isModal() and window.rows == {} and "in MetriDeck" in window.text()
        qtbot.waitUntil(lambda: "locked by Safe State" in tray.tooltip(), timeout=3000)
    finally:
        tray.close()
        psu.close()
    assert not tray._safe_window.isVisible()


def test_safe_state_from_the_tray_that_fails_says_so(qtbot, described, monkeypatch):
    def broken(by, pid):
        raise OSError("the notes cannot be read")

    monkeypatch.setattr(described.service, "bench_safe", broken)
    tray = ServiceTray(described.service, QApplication.instance())
    try:
        tray._safe_action.trigger()
        qtbot.waitUntil(tray._safe_window.isVisible, timeout=5000)
        assert "SAFE STATE FAILED" in tray._safe_window.text() and "The notes cannot be read" in tray._safe_window.text()
    finally:
        tray.close()


def test_no_safe_state_in_the_tray_with_nothing_to_switch(qtbot, metered):
    service, _bench, _client, _ = metered
    tray = ServiceTray(service, QApplication.instance())
    try:
        assert not tray._safe_action.isVisible()
    finally:
        tray.close()
