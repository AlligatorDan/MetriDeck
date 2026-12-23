"""`qtbot.waitSignal` on a signal that a worker thread emits.

pytest-qt receives it in a plain function, which PySide runs on the thread that emitted. There it ends the wait
from the wrong thread: if that comes just before the wait's event loop starts, the loop is never told, its timeout is
already disarmed, and the test run hangs (the likely cause of a CI job that never ended). `tests/conftest.py` has
the signal received on the GUI thread instead."""
import os
import threading

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot  # noqa: E402
from pytestqt.qt_compat import qt_api  # noqa: E402


class Source(QObject):
    happened = Signal(str, int)
    plain = Signal()
    ask = Signal(object, object)

    @Slot(object, object)
    def run(self, fn, done):
        fn()
        done.set()

    def in_its_thread(self, fn) -> None:
        """Returns when `fn` has run there."""
        done = threading.Event()
        self.ask.emit(fn, done)
        assert done.wait(5)


@pytest.fixture
def source(qtbot):
    """Lives in a thread of its own, as the desk's workers do; `in_its_thread` emits from there."""
    thread, source = QThread(), Source()
    source.moveToThread(thread)
    source.ask.connect(source.run)
    thread.start()
    yield source
    thread.quit()
    assert thread.wait(5000)


def test_a_signal_just_before_the_wait_begins_still_ends_it(qtbot, source, monkeypatch):
    real, rescued = qt_api.exec, []

    def emit_then_exec(loop):
        source.in_its_thread(lambda: source.happened.emit("now", 7))
        QTimer.singleShot(3000, loop, lambda: (rescued.append(True), loop.quit()))       # else this test hangs too
        return real(loop)
    monkeypatch.setattr(qt_api, "exec", emit_then_exec)
    with qtbot.waitSignal(source.happened, timeout=2000) as got:
        pass
    assert not rescued
    assert got.args == ["now", 7]


def test_the_check_runs_on_the_gui_thread(qtbot, source):
    threads = []

    def check(text, number):
        threads.append(threading.current_thread())
        return number == 2
    with qtbot.waitSignal(source.happened, timeout=2000, check_params_cb=check) as got:
        source.in_its_thread(lambda: [source.happened.emit("x", n) for n in (1, 2, 3)])
    assert got.args == ["x", 2]
    assert threads == [threading.main_thread()] * 2


def test_a_signal_without_arguments_and_one_from_the_gui_thread(qtbot, source):
    with qtbot.waitSignal(source.plain, timeout=2000) as got:
        source.in_its_thread(source.plain.emit)
    assert got.args == []
    source = Source()
    with qtbot.waitSignal(source.happened, timeout=2000) as got:
        source.happened.emit("here", 1)
        assert got.signal_triggered                    # at once, as ever
    assert got.args == ["here", 1]


def test_a_signal_that_never_comes_still_times_out(qtbot):
    source = Source()
    with pytest.raises(qtbot.TimeoutError):
        with qtbot.waitSignal(source.plain, timeout=50):
            pass
