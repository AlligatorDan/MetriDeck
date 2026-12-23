from __future__ import annotations

import gc
import sys

import pytest

pytest_plugins = ["pytester"]

# Modules that drive SerialLink under a simulated clock (SimClock) and assert exact
# link.py sleep durations or worst-case budgets.
_REAL_PAUSE_TESTS = frozenset({
    "test_link.py",
    "test_link_budgets.py",
    "test_f123.py",
    "test_f123_setup.py",
    "test_recorder.py",
})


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
