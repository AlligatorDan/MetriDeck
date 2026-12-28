"""The main window with a real ScopeWorker against the in-process fake scope service (Qt offscreen)."""
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from metrideck.desk import worker as worker_mod  # noqa: E402
from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402
from metrideck.desk.worker import ScopeWorker  # noqa: E402
from metrideck.errors import DsoError, ScopeNotFound  # noqa: E402
from metrideck.scope import Scope  # noqa: E402
from metrideck.service import launch  # noqa: E402
from metrideck.service.client import RemoteTransport  # noqa: E402
from metrideck.transport import VisaTransport  # noqa: E402

from service.conftest import OTHER_PID  # noqa: E402


def _no_usb(*a, **k):
    raise AssertionError("the worker opened USB directly")


@pytest.fixture
def win(qtbot, fake_service, tmp_path, monkeypatch):
    """(window, settings-read times, fake, endpoint, service)."""
    monkeypatch.setattr(VisaTransport, "open", classmethod(_no_usb))
    reads = []
    real = Scope.settings

    def counting(self, *a, **k):
        reads.append(time.monotonic())
        return real(self, *a, **k)
    monkeypatch.setattr(Scope, "settings", counting)
    service, fake, ep = fake_service
    w = MainWindow(DeskConfig(path=tmp_path / "c.json", captures_dir=tmp_path / "caps",
                              reports_dir=tmp_path / "reps"))
    qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.desk_status.color() == "green" and bool(reads), timeout=10000)
    qtbot.waitUntil(lambda: not w.worker._job_active, timeout=10000)
    yield w, reads, fake, ep, service
    w.close()


def _holder(w):
    return (w._view.holder or {}) if w._view else {}


def test_share_client_calls_cause_no_settings_reads(qtbot, win):
    w, reads, fake, ep, service = win
    qtbot.wait(500)
    n0 = len(reads)
    nb = RemoteTransport.connect(ep, name="notebook", pid=77, share=True)
    try:
        for _ in range(20):
            nb.query(":TIMebase:SCALe?")
            qtbot.wait(100)
    finally:
        nb.close()
    qtbot.wait(1500)
    assert len(reads) == n0


def test_override_hold_lasts_until_an_action(qtbot, win):
    w, reads, fake, ep, service = win
    holder = RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID)          # lifetime client: holds
    released = []
    w.worker.released.connect(lambda: released.append(time.monotonic()))
    try:
        qtbot.waitUntil(lambda: _holder(w).get("name") == "pytest", timeout=10000)
        w._override.emit()
        qtbot.waitUntil(lambda: (service.status()["holder"] or {}).get("kind") == "gui", timeout=10000)
        qtbot.wait(1000)
        assert released == []                       # nothing done yet: still ours
        assert (service.status()["holder"] or {}).get("kind") == "gui"
        w.capture_tab.capture_button.click()        # the next user action ends the hold
        qtbot.waitUntil(lambda: bool(released), timeout=10000)
        qtbot.waitUntil(lambda: service.status()["holder"] is None, timeout=5000)
    finally:
        holder.close()


def test_override_hold_released_by_the_timer(qtbot, win, monkeypatch):
    w, reads, fake, ep, service = win
    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 0.5)
    holder = RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID)
    released = []
    w.worker.released.connect(lambda: released.append(time.monotonic()))
    try:
        qtbot.waitUntil(lambda: _holder(w).get("name") == "pytest", timeout=10000)
        t0 = time.monotonic()
        w._override.emit()
        qtbot.waitUntil(lambda: bool(released), timeout=5000)
        assert released[0] - t0 >= 0.45
        qtbot.waitUntil(lambda: service.status()["holder"] is None, timeout=5000)
    finally:
        holder.close()


def test_capture_ends_even_when_the_outage_is_not_reported_again(qtbot, win, monkeypatch):
    w, reads, fake, ep, service = win
    tab = w.capture_tab

    def no_service(*a, **k):
        raise DsoError("could not start the scope service: test")
    service.stop()
    qtbot.waitUntil(lambda: w.desk_status.color() == "red", timeout=5000)
    monkeypatch.setattr(launch, "ensure_service", no_service)
    monkeypatch.setattr(worker_mod, "fetch_status", lambda ep, timeout_s=1.0, **kw: None)
    for _ in range(2):
        qtbot.waitUntil(lambda: tab.capture_button.isEnabled(), timeout=5000)
        tab.capture_button.click()
        assert tab.progress.isVisibleTo(tab)
        qtbot.waitUntil(lambda: not tab.progress.isVisibleTo(tab), timeout=5000)
        assert not tab.cancel_button.isVisibleTo(tab)
    qtbot.waitUntil(lambda: tab.capture_button.isEnabled(), timeout=5000)


def test_replugged_scope_recovers_on_the_next_capture(qtbot, win, monkeypatch):
    """Another program saw the scope unplugged (the service marks USB as failed); after a replug MetriDeck's
    Capture stays usable and its next capture reconnects and succeeds."""
    w, reads, fake, ep, service = win
    unplugged = {"on": True}
    real_query = type(fake).query

    def query(self, cmd, *a, **k):
        if unplugged["on"]:
            raise ScopeNotFound("scope unplugged")
        return real_query(self, cmd, *a, **k)
    monkeypatch.setattr(type(fake), "query", query)
    other = RemoteTransport.connect(ep, name="metrideck find", pid=555)
    with pytest.raises(ScopeNotFound):
        other.query("*IDN?")
    other.close()
    qtbot.waitUntil(lambda: w.desk_status.text() == "Scope not connected", timeout=5000)
    assert w.desk_status.color() == "red"
    assert w.capture_tab.capture_button.isEnabled()           # recoverable: the user can try again
    unplugged["on"] = False                                   # replugged
    saved = []
    w.capture_tab.capture_saved.connect(saved.append)
    w.capture_tab.capture_button.click()
    qtbot.waitUntil(lambda: bool(saved), timeout=10000)
    qtbot.waitUntil(lambda: w.desk_status.color() == "green", timeout=5000)
