"""Qt's own object for the main thread must outlive every worker.

"Oldest packages" crashed in CI now and then, always in a test that only waited for Qt. An earlier test had asked a
worker which thread it lives on (`QObject.thread()`). PySide6 6.10.2 to 6.11.1 then makes Qt's main thread object a
child of that worker, and hands it to Python when both are collected as one piece of garbage: Python deletes it, and
the next event loop reads freed memory."""
import gc
import re
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QCoreApplication, QThread  # noqa: E402

from metrideck import desk  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.openlcr_worker import OpenLcrWorker  # noqa: E402
from metrideck.desk.worker import ScopeWorker, runs_on  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402


@pytest.mark.parametrize("make", [
    lambda: ScopeWorker(),
    lambda: FlukeWorker(InstrumentConfig("f", "fluke123", "COM8")),
    lambda: OpenLcrWorker(InstrumentConfig("l", "openlcr", "COM9")),
], ids=["scope", "fluke", "openlcr"])
def test_a_collected_worker_leaves_the_main_thread_object_alone(qtbot, make):
    alive = make()
    assert alive.shutdown()                       # never started: everything happens on the GUI thread
    gc.collect()                                  # whatever PySide made for it is older than the next worker
    gone = make()
    gone.itself = gone                            # only the garbage collector frees it
    assert gone.shutdown()
    del gone
    gc.collect()
    assert QCoreApplication.instance().thread() is not None


def test_which_thread_the_caller_is_on(qtbot):
    thread = QThread()
    assert runs_on(None) and not runs_on(thread)
    seen = []

    class Other(QThread):
        def run(self) -> None:
            seen.append((runs_on(None), runs_on(other), runs_on(thread)))

    other = Other()
    other.start()
    assert other.wait(5000)
    assert seen == [(False, True, False)]


def test_no_object_of_the_desktop_is_asked_for_its_thread():
    asked = [f"{path.name}:{number}" for path in sorted(Path(desk.__file__).parent.glob("*.py"))
             for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
             if re.search(r"(?<!QObject)\.thread\(\)", line)]
    assert asked == []                            # `runs_on()` in worker.py says why
