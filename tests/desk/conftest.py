import gc
import subprocess
import threading
import time
import weakref
from datetime import datetime

import numpy as np
import pytest

from metrideck.waveform import Capture, Trace

# the in-process fake scope service (and its safety net) from the service tests
from service.conftest import _stop_stray_services, fake_service, make_service, wait_until  # noqa: E402,F401


def make_capture(points: int = 4000, freq: float = 1e3, channels=(1, 2)) -> Capture:
    """CH1: 0-5 V square, CH2: 1 V-amplitude sine, both at `freq`; 1 MSa/s, trigger in the middle."""
    srate = 1e6
    t = np.arange(points) / srate
    traces = {}
    for ch in channels:
        if ch == 1:
            volts = np.where(np.sin(2 * np.pi * freq * t) >= 0, 5.0, 0.0)
        else:
            volts = np.sin(2 * np.pi * freq * t)
        traces[ch] = Trace(ch, volts, srate, 1.0, 0.0)
    return Capture(traces, True, datetime(2026, 11, 18, 9, 30, 15))


@pytest.fixture
def tmp_config(tmp_path, monkeypatch):
    path = tmp_path / "metrideck.json"
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(path))
    return path


# ---- isolation and leak guards (every desk test) ---------------------------------------------------

@pytest.fixture(autouse=True)
def _desk_home(tmp_path_factory, monkeypatch):
    """Never touch the user's real MetriDeck config or Documents library: a default DeskConfig() in a test
    points at a private temp folder."""
    from metrideck import config

    home = tmp_path_factory.mktemp("desk_home")
    monkeypatch.setenv("METRIDECK_DESK_CONFIG", str(home / "metrideck.json"))
    monkeypatch.setattr(config, "documents_dir", lambda: home / "Documents")
    return home


@pytest.fixture(autouse=True)
def _temp_registry(tmp_path, monkeypatch):
    """No desk test may read, write or lock the owner's instrument registry: every one gets a private, empty
    file (as the service tests do). A test that wants meters writes entries into that file itself."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))


@pytest.fixture(autouse=True)
def _private_service_dir(tmp_path, monkeypatch):
    """No desk test may talk to the owner's running scope service. `registry.find_instrument` - which the
    Capture tab's instrument list, the meter worker and the Log tab all fall back to - asks whatever
    service has an endpoint file in `METRIDECK_SERVICE_DIR`, so every desk test gets a private, empty
    service folder (as `tests/fluke/conftest.py` and the service tests do). A test that wants a service
    starts one in that folder, or points the variable at its own, as `test_fluke190_panel.py` does."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "service"))


@pytest.fixture(autouse=True)
def _no_service_process(monkeypatch):
    """No desk test may start a real scope-service process: fail loudly (also when the code under test
    swallows the error, as the worker does)."""
    real = subprocess.Popen
    spawned = []

    def guarded(args, *a, **k):
        text = " ".join(map(str, args)) if isinstance(args, (list, tuple)) else str(args)
        if "metrideck.service" in text:
            spawned.append(text)
            raise AssertionError(f"a desk test tried to start a scope service process: {text}")
        return real(args, *a, **k)
    monkeypatch.setattr(subprocess, "Popen", guarded)
    yield
    if spawned:
        pytest.fail(f"a scope service process was started: {spawned}")


_WORKERS: "weakref.WeakSet" = weakref.WeakSet()


def _worker_running(w) -> bool:
    if hasattr(w, "qthread"):
        return w.qthread is not None and w.qthread.isRunning()
    return any(t.is_alive() for t in getattr(w, "_threads", ()))


@pytest.fixture(scope="session", autouse=True)
def _track_workers():
    """Record every worker thread started in the session (checked after each test by `_no_leaked_workers`)."""
    pytest.importorskip("PySide6")
    from metrideck.desk.fluke_worker import FlukeWorker
    from metrideck.desk.io_worker import BoardWorker
    from metrideck.desk.log_worker import LogWorker
    from metrideck.desk.worker import ScopeWorker

    reals = {cls: cls.start for cls in (ScopeWorker, FlukeWorker, LogWorker, BoardWorker)}
    for cls, real in reals.items():
        def start(self, real=real):
            _WORKERS.add(self)
            return real(self)
        cls.start = start
    yield _WORKERS
    for cls, real in reals.items():
        cls.start = real
    running = [w for w in list(_WORKERS) if _worker_running(w)]
    assert not running, f"{len(running)} worker thread(s) still running at the end of the session"


def _event_threads():
    return [t for t in threading.enumerate() if t.name == "scope-service-events" and t.is_alive()]


@pytest.fixture(autouse=True)
def _no_leaked_workers(_gc_on_gui_thread, _track_workers):
    """Fail loudly when a test leaves a worker thread (or a service event subscription) running: a leaked
    thread keeps talking to Qt and to services from later tests (it hung the whole desk suite once)."""
    before = set(_event_threads())
    yield
    running = [w for w in list(_track_workers) if _worker_running(w)]
    for w in running:                                   # stop them, so one leak doesn't cascade
        w.shutdown()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and set(_event_threads()) - before:
        time.sleep(0.05)
    events = set(_event_threads()) - before
    problems = []
    if running:
        problems.append(f"{len(running)} worker thread(s) still running after the test")
    if events:
        problems.append(f"{len(events)} service event subscription thread(s) still running after the test")
    if _WORKERS:
        gc.collect()                    # here, on the GUI thread (see `_gc_on_gui_thread`), also without `qtbot`
    if problems:
        pytest.fail("; ".join(problems))


@pytest.fixture(autouse=True)
def _no_modal_dialogs(monkeypatch):
    """A modal dialog nobody answers blocks an offscreen test run forever: answer it with its default
    (No / Close) and fail the test. Tests that expect a dialog patch it themselves."""
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

    from metrideck.desk import files

    monkeypatch.setattr(files, "_own", False)           # (a window with a supply sets it)
    shown = []

    def box(kind):
        def answer(*a, **k):
            shown.append(f"QMessageBox.{kind}: {a[2] if len(a) > 2 else a}")
            default = a[4] if len(a) > 4 else QMessageBox.StandardButton.NoButton
            return default if default != QMessageBox.StandardButton.NoButton else QMessageBox.StandardButton.No
        return staticmethod(answer)
    for kind in ("question", "warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, box(kind))

    def dialog(self, *a, **k):
        shown.append(f"{type(self).__name__}.exec")
        return 0
    monkeypatch.setattr(QDialog, "exec", dialog)
    for name in ("getOpenFileName", "getExistingDirectory", "getSaveFileName"):
        monkeypatch.setattr(QFileDialog, name, staticmethod(
            lambda *a, n=name, **k: shown.append(f"QFileDialog.{n}") or ("" if n == "getExistingDirectory" else ("", ""))))
    yield
    if shown:
        pytest.fail(f"unexpected modal dialog(s): {shown}")


@pytest.fixture
def int_digit_limit():
    """A known integer-string conversion limit (4300), restored afterwards. Yields whether the
    limit is active: False where the Python build has no `sys.set_int_max_str_digits` to set."""
    import sys
    if not hasattr(sys, "get_int_max_str_digits"):
        yield False
        return
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        yield True
    finally:
        sys.set_int_max_str_digits(old)


# ---- supplies and loads ----------------------------------------------------------------------------

@pytest.fixture
def make_instrument(monkeypatch):
    """`make_instrument(model)`: a simulated supply (or load); the panel's next connection goes to it."""
    pytest.importorskip("PySide6")
    from .output_rig import SUPPLY, Instrument

    made = []

    def make(model: str = SUPPLY) -> Instrument:
        made.append(Instrument(monkeypatch, model))
        return made[-1]
    yield make
    for inst in made:
        inst.close()


@pytest.fixture
def make_panel(qtbot, make_instrument):
    from .output_rig import Panel

    made = []

    def make(inst) -> Panel:
        made.append(Panel(qtbot, inst))
        return made[-1]
    yield make
    for panel in made:
        panel.close()


@pytest.fixture
def spd(make_instrument):
    return make_instrument()


@pytest.fixture
def panel(make_panel, spd):
    return make_panel(spd)


@pytest.fixture
def sdl(make_instrument):
    from .output_rig import LOAD

    return make_instrument(LOAD)


@pytest.fixture
def load(make_panel, sdl):
    return make_panel(sdl)
