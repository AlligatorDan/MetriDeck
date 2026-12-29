from __future__ import annotations

import gc
import itertools
import socket
import sys

import pytest

pytest_plugins = ["pytester"]


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        action="store",
        default=None,
        help="Run only shard K of N (1-indexed, e.g. 1/3) for parallel CI execution.",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    spec = config.getoption("--shard")
    if not spec:
        return
    try:
        index_str, total_str = spec.split("/", 1)
        index, total = int(index_str), int(total_str)
    except ValueError as exc:
        raise pytest.UsageError(f"--shard must be K/N (got {spec!r})") from exc
    if not (1 <= index <= total):
        raise pytest.UsageError(f"--shard K/N requires 1 <= K <= N (got {spec!r})")
    selected = items[index - 1 :: total]
    deselected = [item for i, item in enumerate(items) if i % total != index - 1]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected

# Modules that drive SerialLink under a simulated clock (SimClock) and assert exact
# link.py sleep durations or worst-case budgets.
_REAL_PAUSE_TESTS = frozenset({
    "test_link.py",
    "test_link_budgets.py",
    "test_f123.py",
    "test_f123_setup.py",
    "test_recorder.py",
})


_NUMBERS = itertools.count()
_NOBODYS_PORTS = ("/dev/pts/", "/dev/no-such-port")         # a test's own pair of ports; the name of none


@pytest.fixture(scope="session")
def _private(tmp_path_factory):
    return tmp_path_factory.mktemp("private")


def _tried_to_reach(what: str):
    raise AssertionError(f"a test tried to reach {what}")


@pytest.fixture(autouse=True)
def _nothing_of_the_owner(request, _private, monkeypatch):
    """No test sees the MetriDeck folders of whoever runs it, talks to their service, or opens a port, USB or the network.
    A test that wants a folder names one of its own; without that it has an empty one, also if it unsets the variables. A
    service process that is started by accident is a simulated one. (Tests against real instruments are another matter.)"""
    if "hardware" in request.path.parts:
        return
    import platformdirs

    home = _private / str(next(_NUMBERS))               # (made by whatever writes something there)
    for name, path in {"METRIDECK_DEMO_DIR": "demo", "METRIDECK_SERVICE_DIR": "service", "METRIDECK_INSTRUMENTS": "instruments.json",
                       "METRIDECK_DESK_CONFIG": "metrideck.json", "METRIDECK_PROFILES_DIR": "profiles"}.items():
        monkeypatch.setenv(name, str(home / path))
    monkeypatch.setenv("METRIDECK_SERVICE_EXTRA_ARGS", "--fake --no-tray --idle-minutes 1")
    for name in ("user_data_path", "user_config_path", "user_documents_path"):
        monkeypatch.setattr(platformdirs, name, lambda *_args, name=name, **_kw: home / name)

    def check(address):
        if address[0] not in ("127.0.0.1", "localhost", "::1"):
            _tried_to_reach(f"{address[0]}:{address[1]}")

    connects = socket.create_connection

    def create_connection(address, *args, **kw):
        check(address)
        return connects(address, *args, **kw)

    monkeypatch.setattr(socket, "create_connection", create_connection)
    for method in ("connect", "connect_ex"):
        def local_only(sock, address, original=getattr(socket.socket, method)):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check(address)
            return original(sock, address)
        monkeypatch.setattr(socket.socket, method, local_only)
    try:                                                # (where a package is missing, nothing can reach a port with it)
        import pyvisa
    except ImportError:
        pass
    else:
        monkeypatch.setattr(pyvisa, "ResourceManager", lambda *_args, **_kw: _tried_to_reach("USB, or a VISA instrument"))
    try:
        from serial import Serial
        from serial.tools import list_ports
    except ImportError:
        return
    monkeypatch.setattr(list_ports, "comports", lambda *args, **kwargs: [])
    opens = Serial.open
    monkeypatch.setattr(Serial, "open", lambda port: opens(port) if str(port.port).startswith(_NOBODYS_PORTS) else
                        _tried_to_reach(f"the port {port.port}"))


@pytest.fixture(autouse=True)
def _no_fluke_link_pauses(request, monkeypatch):
    """Zero Fluke SerialLink hardware-pacing sleeps for simulated meters.

    Timing tests that use SimClock (`clock` fixture) keep the real constants so exact
    pause/settle/retry assertions stay intact, and individual tests remain free to
    override link constants (such as `_SETTLE_S`) locally after fixture setup.
    """
    if "clock" in request.fixturenames or request.path.name in _REAL_PAUSE_TESTS:
        return
    from metrideck.instruments.fluke import link as fluke_link

    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(fluke_link, name, 0.0)
    monkeypatch.setattr(fluke_link, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))


@pytest.fixture
def board_files(tmp_path, monkeypatch):
    """The folder with the description files of I/O boards: the two examples of the design (`auxio/rig.py`)."""
    from auxio import rig
    from metrideck.drivers.loader import REGISTRY

    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / "bench-fixture.yaml").write_text(rig.TEXT, "utf-8")
    (folder / "relay-module.yaml").write_text(rig.MODBUS, "utf-8")
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(folder))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    REGISTRY.reload()
    yield folder
    monkeypatch.delenv("METRIDECK_PROFILES_DIR")
    REGISTRY.reload()


# ---- Qt and threads (the desk tests, and the few Qt tests elsewhere) ---------------------------------

@pytest.fixture(autouse=True)
def _gc_on_gui_thread(request):
    """Automatic GC off during a Qt test, a full collection on the GUI thread after it (widgets closed by then).

    The root cause of the desk suite hanging: closed windows and stub workers are reference cycles, and the
    cyclic GC ran on a service / subscription / worker thread, destroying a QObject there while the GUI
    thread held the GIL - a deadlock between the GIL and Qt's signal-slot lock (see desk/test_gc.py)."""
    qt_widgets = sys.modules.get("PySide6.QtWidgets")
    uses_qt = "qtbot" in request.fixturenames or request.path.name == "test_gc.py"
    if not uses_qt and (qt_widgets is None or qt_widgets.QApplication.instance() is None):
        yield
        return
    was = gc.isenabled()
    gc.disable()
    yield
    qt_widgets = sys.modules.get("PySide6.QtWidgets")
    app = qt_widgets.QApplication.instance() if qt_widgets is not None else None
    if app is not None:
        from PySide6.QtCore import QEvent

        # what the test closed goes first: a window that puts its closing off would try again in `processEvents`, and
        # could open a real question by now, which is then deleted together with the window while it waits
        qt_widgets.QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
        qt_widgets.QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        if uses_qt:
            gc.collect()
    if was:
        gc.enable()


@pytest.fixture(autouse=True)
def _wait_signal_on_gui_thread(request, monkeypatch):
    """`qtbot.waitSignal` receives its signal on the GUI thread, whichever thread emits it.

    pytest-qt connects a plain method, which PySide runs on the emitting worker's thread. From there it disarms
    the timeout and ends the event loop; if the loop has not started yet that is lost, and the test waits
    forever (see test_qt_waits.py)."""
    if "qtbot" not in request.fixturenames:
        return
    from PySide6.QtCore import QObject
    from pytestqt.wait_signal import SignalBlocker, _AbstractSignalBlocker

    class Receiver(QObject):                # its slots run on the thread it was made on: the GUI thread
        def __init__(self, blocker) -> None:
            super().__init__()
            self.blocker = blocker

        def receive(self, *args) -> None:
            if self.blocker is not None:
                self.blocker._quit_loop_by_signal(*args)

    def connect(self, signal) -> None:
        self.signal_name = self.determine_signal_name(potential_signal_tuple=signal)
        actual = self.get_signal_from_potential_signal_tuple(signal)
        receiver = Receiver(self)
        actual.connect(receiver.receive)
        self._signals.append((actual, receiver))

    def cleanup(self) -> None:
        _AbstractSignalBlocker._cleanup(self)
        for actual, receiver in self._signals:
            receiver.blocker = None         # what is still on its way to it comes too late
            try:
                actual.disconnect(receiver.receive)
            except (RuntimeError, TypeError):           # the sender is gone
                pass
        self._signals = []
    monkeypatch.setattr(SignalBlocker, "connect", connect)
    monkeypatch.setattr(SignalBlocker, "_cleanup", cleanup)
