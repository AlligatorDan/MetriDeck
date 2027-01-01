"""ScopeWorker on its QThread against the in-process fake scope service (Qt offscreen)."""
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Signal, Slot  # noqa: E402

from metrideck.desk.worker import ScopeWorker  # noqa: E402
from metrideck.errors import DsoError, Preempted  # noqa: E402
from metrideck.fake import FakeTransport  # noqa: E402
from metrideck.scope import Scope  # noqa: E402
from metrideck.service.client import RemoteTransport  # noqa: E402
from metrideck.transport import VisaTransport  # noqa: E402

from service import test_slots  # noqa: E402
from service.conftest import OTHER_PID  # noqa: E402


class Driver(QObject):
    """Queued calls into the worker thread, the way the window makes them."""
    read_settings = Signal()
    apply_settings = Signal(object)
    capture = Signal(object)
    set_live = Signal(bool)
    ask_release = Signal()
    override = Signal()

    def __init__(self, w: ScopeWorker):
        super().__init__()
        for name in ("read_settings", "apply_settings", "set_live", "ask_release", "override"):
            getattr(self, name).connect(getattr(w, name))
        self.capture.connect(lambda n: w.request_capture(n))   # as the capture tab does it: directly


class Recorder(QObject):
    """Collects the worker's signals on the test (main) thread, in order."""

    def __init__(self, w: ScopeWorker):
        super().__init__()
        self.views, self.settings, self.progress, self.captured = [], [], [], []
        self.live_flags = []
        self.failed, self.busy, self.released = [], [], []
        self.meter_failed = []
        self.meter_skipped = []
        self.release_asked = []
        self.finished, self.live_states = [], []
        self.service_statuses = []
        w.release_asked.connect(self.release_asked.append)
        if hasattr(w, "capture_finished"):
            w.capture_finished.connect(self.on_finished)
            w.live_state.connect(self.on_live_state)
        if hasattr(w, "service_status"):
            w.service_status.connect(self.on_service_status)
        w.status_changed.connect(self.on_view)
        w.settings_read.connect(self.on_settings)
        w.progress.connect(self.on_progress)
        w.captured.connect(self.on_captured)
        w.failed.connect(self.on_failed)
        if hasattr(w, "meter_failed"):
            w.meter_failed.connect(self.on_meter_failed)
        if hasattr(w, "meter_skipped"):
            w.meter_skipped.connect(self.on_meter_skipped)
        w.busy.connect(self.on_busy)
        w.released.connect(self.on_released)

    @Slot(object)
    def on_view(self, v):
        self.views.append(v)

    @Slot(object)
    def on_service_status(self, status):
        self.service_statuses.append(status)

    @Slot(dict)
    def on_settings(self, s):
        self.settings.append(s)

    @Slot(int, int)
    def on_progress(self, done, total):
        self.progress.append((done, total))

    @Slot(object, dict)
    def on_captured(self, cap, settings, live=False):
        self.live_flags.append(live)
        self.captured.append((cap, settings))

    @Slot(bool, str)
    def on_finished(self, ok, msg):
        self.finished.append((ok, msg))

    @Slot(bool, str)
    def on_live_state(self, running, reason):
        self.live_states.append((running, reason))

    @Slot(str)
    def on_failed(self, msg):
        self.failed.append(msg)

    @Slot(str)
    def on_meter_failed(self, msg):
        self.meter_failed.append(msg)

    @Slot(int)
    def on_meter_skipped(self, depth):
        self.meter_skipped.append(depth)

    @Slot(bool)
    def on_busy(self, on):
        self.busy.append(on)

    @Slot()
    def on_released(self):
        self.released.append(True)

    def holder_name(self):
        h = self.views[-1].holder if self.views else None
        return None if h is None else h["name"]


@pytest.fixture
def desk(qtbot, fake_service, monkeypatch):
    """(worker, driver, recorder, fake, endpoint, service); the worker is shut down and joined at teardown."""
    # belt and braces: an accidental auto-start stays on the simulator, and USB is never opened directly
    monkeypatch.setenv("METRIDECK_SERVICE_EXTRA_ARGS", "--fake --no-tray --idle-minutes 1")

    def no_usb(cls, *a, **k):
        raise AssertionError("the worker opened USB directly")
    monkeypatch.setattr(VisaTransport, "open", classmethod(no_usb))
    monkeypatch.setattr(ScopeWorker, "LIVE_INTERVAL_MS", 80)
    monkeypatch.setattr(ScopeWorker, "POLL_INTERVAL_MS", 250)
    service, fake, ep = fake_service
    w = ScopeWorker().start()
    rec = Recorder(w)
    drv = Driver(w)
    yield w, drv, rec, fake, ep, service
    w.shutdown()
    w.shutdown()                                   # safe twice
    assert w.qthread.wait(5000)
    assert w.qthread.isFinished()


def until(qtbot, pred, timeout: int = 5000) -> None:
    """qtbot.waitUntil for predicates that return any truthy value."""
    qtbot.waitUntil(lambda: bool(pred()), timeout=timeout)


def _done(rec, n_busy):
    """The slot call that started after `n_busy` busy signals has finished."""
    return len(rec.busy) >= n_busy + 2 and rec.busy[-1] is False


def test_capture_emits_progress_and_captured(qtbot, desk):
    w, drv, rec, fake, ep, _ = desk
    drv.capture.emit(40_000)
    until(qtbot, lambda: rec.captured, timeout=10000)
    cap, settings = rec.captured[0]
    assert len(cap.channel(1).volts) == 40_000
    assert settings and settings[":TIMebase:SCALe"]
    assert rec.progress and rec.progress[-1][0] == rec.progress[-1][1] > 0
    until(qtbot, lambda: rec.busy == [True, False])
    assert rec.failed == []
    assert fake.depth == 4000


def test_cancel_deep_capture_restores_depth(qtbot, desk):
    w, drv, rec, fake, ep, _ = desk
    stages = []
    w.capture_stage.connect(stages.append)
    fake.delay_per_packet = 0.005              # ~200 packets: about a second, so the cancel lands mid-way
    drv.capture.emit(400_000)
    until(qtbot, lambda: rec.progress, timeout=10000)
    assert stages == ["connecting", "busy", "settings", "trigger"]
    assert rec.progress[-1][0] < rec.progress[-1][1]
    w.cancel()                                 # direct call: the worker thread is busy in the capture
    until(qtbot, lambda: rec.failed, timeout=15000)
    assert rec.failed == ["cancelled"]
    assert rec.captured == []
    assert fake.depth == 4000
    fake.delay_per_packet = 0.0
    drv.capture.emit(None)
    until(qtbot, lambda: rec.captured, timeout=10000)
    assert len(rec.captured[0][0].channel(1).volts) == 4000
    assert rec.failed == ["cancelled"]
    assert stages == ["connecting", "busy", "settings", "trigger", "connecting", "busy", "trigger"]


def test_cancel_while_waiting_for_trigger(qtbot, desk):
    worker, driver, recorder, fake, _, _ = desk
    fake.state["TRIG:SWE"] = "NORMal"
    fake.state["TRIG:EDG:SOUR"] = "CHANnel2"
    with qtbot.waitSignal(worker.capture_stage, timeout=5000, check_params_cb=lambda stage: stage == "trigger"):
        driver.capture.emit(4000)
    assert not recorder.progress
    with qtbot.waitSignal(worker.capture_finished, timeout=1500):
        worker.cancel()
    # waitSignal's callback runs on the worker thread, ahead of the recorder's queued slot: wait for the recorder
    until(qtbot, lambda: recorder.finished)
    assert recorder.finished == [(False, "cancelled")]
    assert not recorder.progress


def test_settings_locked_by_share_client(qtbot, desk):
    w, drv, rec, fake, ep, _ = desk
    before = fake.state["TIM:SCAL"]
    assert before != 1e-3
    nb = RemoteTransport.connect(ep, name="notebook", pid=77, share=True)
    try:
        drv.apply_settings.emit({"timebase": {"scale": 1e-3}})
        until(qtbot, lambda: rec.failed, timeout=5000)
        assert rec.failed == ["settings locked by notebook (PID 77)"]
        assert fake.state["TIM:SCAL"] == before
        until(qtbot, lambda: rec.views and rec.views[-1].settings_locked_by == "notebook (PID 77)")
    finally:
        nb.close()
    until(qtbot, lambda: rec.views[-1].settings_locked_by is None, timeout=5000)
    drv.apply_settings.emit({"timebase": {"scale": 1e-3}, "ch1": {"scale": 2.0}})
    until(qtbot, lambda: rec.settings, timeout=5000)
    assert fake.state["TIM:SCAL"] == 1e-3
    assert float(rec.settings[-1][":TIMebase:SCALe"]) == 1e-3
    assert rec.failed == ["settings locked by notebook (PID 77)"]


def test_apply_settings_groups(qtbot, desk):
    w, drv, rec, fake, ep, _ = desk
    drv.apply_settings.emit({
        "trigger": {"source": 2, "level": 0.4, "slope": "fall", "sweep": "normal"},
        "gen": {"shape": "square", "freq": 2000.0, "enabled": True},
    })
    until(qtbot, lambda: rec.settings or rec.failed, timeout=5000)
    assert rec.failed == []
    s = Scope(fake)
    assert s.trigger.source == 2 and s.trigger.level == 0.4 and s.trigger.slope == "fall"
    assert s.trigger.sweep == "normal"
    assert s.gen.shape == "square" and s.gen.freq == 2000.0 and s.gen.enabled
    drv.apply_settings.emit({"trigger_mode": {"mode": "pulse", "source": 1}})
    until(qtbot, lambda: len(rec.settings) == 2 or rec.failed, timeout=5000)
    assert rec.failed == []
    assert s.trigger.mode == "pulse"
    drv.apply_settings.emit({"trigger_mode": {"mode": "bogus"}})
    until(qtbot, lambda: rec.failed, timeout=5000)
    assert "bogus" in rec.failed[0]


def test_override_preempts_and_auto_releases(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    client = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))   # lifetime client: holds while open
    try:
        assert service.status()["holder"]["name"] == "pytest"
        drv.override.emit()
        until(qtbot, lambda: (service.status()["holder"] or {}).get("kind") == "gui", timeout=5000)
        with pytest.raises(Preempted):
            client.timebase.scale
        assert rec.released == []
        drv.capture.emit(None)
        until(qtbot, lambda: rec.captured and rec.released, timeout=10000)
        until(qtbot, lambda: service.status()["holder"] is None, timeout=5000)
        assert rec.failed == []
    finally:
        client.close()


def test_override_released_after_idle(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    monkeypatch.setattr(ScopeWorker, "OVERRIDE_KEEP_S", 0.3)
    client = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))
    try:
        drv.override.emit()
        until(qtbot, lambda: rec.released, timeout=5000)
        assert service.status()["holder"] is None
    finally:
        client.close()


def test_service_gone_then_back(qtbot, desk, make_service, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.captured and rec.views and rec.views[-1].color == "green", timeout=10000)

    service.stop()
    until(qtbot, lambda: rec.views[-1].text == "Scope service not running", timeout=5000)
    assert rec.views[-1].color == "red" and rec.views[-1].can_use_scope is False
    until(qtbot, lambda: rec.failed, timeout=5000)

    # while it stays down, a reconnect attempt (the worker tries to auto-start the service) fails the same
    # way: no second message. No service process is ever started by a test.
    from metrideck.service import launch
    attempts = []
    down = {"on": True}

    def start_or_down(*a, **k):
        attempts.append(1)
        if down["on"]:
            raise DsoError("could not start the scope service: still down (test)")
        raise AssertionError("the new in-process service should have been found first")
    monkeypatch.setattr(launch, "start_service", start_or_down)
    n = len(rec.busy)
    drv.capture.emit(None)
    until(qtbot, lambda: _done(rec, n), timeout=5000)
    qtbot.wait(100)
    assert attempts == [1]                         # it did try to reconnect (and to start the service)
    assert len(rec.failed) == 1
    assert len(rec.captured) == 1

    down["on"] = False
    fake2 = FakeTransport()
    make_service(lambda r, ms: fake2)              # a new service on the same directory
    drv.capture.emit(None)
    until(qtbot, lambda: len(rec.captured) == 2, timeout=10000)
    until(qtbot, lambda: rec.views[-1].color == "green", timeout=5000)
    assert len(rec.failed) == 1


def test_live_pauses_while_client_holds(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    drv.set_live.emit(True)
    until(qtbot, lambda: len(rec.captured) >= 2, timeout=10000)
    client = RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID)          # lifetime client: holds
    try:
        until(qtbot, lambda: rec.holder_name() == "pytest", timeout=10000)
        qtbot.wait(100)
        n = len(rec.captured)
        qtbot.wait(1500)
        assert len(rec.captured) == n
        assert rec.failed == []
    finally:
        client.close()
    until(qtbot, lambda: len(rec.captured) > n, timeout=10000)
    drv.set_live.emit(False)
    assert rec.failed == []
    assert all(len(c.channel(1).volts) == 4000 for c, _ in rec.captured)


def test_live_pauses_at_another_depth(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    fake.depth = 40_000                       # e.g. a share client left the scope at 40K
    drv.set_live.emit(True)
    qtbot.wait(1200)
    assert rec.captured == [] and rec.failed == []
    fake.depth = 4000
    until(qtbot, lambda: rec.captured, timeout=5000)
    drv.set_live.emit(False)


def test_a_meters_poll_of_a_deep_memory_says_that_it_reads_nothing(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    fake.depth = 400_000
    w.set_meter_live(True)
    until(qtbot, lambda: rec.meter_skipped, timeout=10000)
    assert rec.meter_skipped[0] == 400_000
    assert rec.captured == [] and rec.failed == [] and rec.meter_failed == []
    fake.depth = 4000
    until(qtbot, lambda: rec.captured, timeout=5000)
    w.set_meter_live(False)


def test_settings_reread_when_desk_gets_scope_after_another(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    drv.read_settings.emit()
    until(qtbot, lambda: len(rec.settings) == 1, timeout=5000)
    other = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))
    other.timebase.set(scale=2e-3)
    other.close()
    until(qtbot, lambda: any(v.holder and v.holder["name"] == "pytest" for v in rec.views)
                    and rec.holder_name() is None, timeout=5000)
    assert len(rec.settings) == 1             # nothing re-read while MetriDeck itself is idle
    drv.capture.emit(None)                    # MetriDeck takes the scope again
    until(qtbot, lambda: len(rec.settings) == 2, timeout=5000)
    assert float(rec.settings[-1][":TIMebase:SCALe"]) == 2e-3
    qtbot.wait(300)
    assert len(rec.settings) == 2             # once per hand-over, not after every action
    drv.capture.emit(None)
    until(qtbot, lambda: len(rec.captured) == 2, timeout=5000)
    qtbot.wait(300)
    assert len(rec.settings) == 2


# ---- review round 1 --------------------------------------------------------------------

def test_never_owns_usb_directly(qtbot, desk, monkeypatch):
    """Scope.open fell back to direct USB (service could not start): closed at once, reported as an outage."""
    from metrideck.desk import worker as worker_mod
    from metrideck.service import launch

    w, drv, rec, fake, ep, service = desk
    opened = []

    class DirectFake(FakeTransport):
        closed_by_desk = False

        def close(self):
            self.closed_by_desk = True
            super().close()

    def direct(cls, *a, **k):
        t = DirectFake()
        opened.append(t)
        return t

    def no_service(*a, **k):
        raise DsoError("could not start the scope service: test")
    monkeypatch.setattr(launch, "ensure_service", no_service)
    monkeypatch.setattr(VisaTransport, "open", classmethod(direct))
    monkeypatch.setattr(worker_mod, "fetch_status", lambda ep, timeout_s=1.0, **kw: None)   # the poll agrees
    for _ in range(2):
        n = len(rec.busy)
        drv.capture.emit(None)
        until(qtbot, lambda: _done(rec, n))
    assert opened == []                            # USB is never opened, not even briefly
    assert w._scope is None
    assert rec.captured == []
    assert rec.failed == ["could not start the scope service"]
    assert rec.views[-1].text == "Scope service not running" and rec.views[-1].color == "red"


def test_override_kept_after_a_failed_action(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    client = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))
    nb = None
    try:
        drv.override.emit()
        until(qtbot, lambda: (service.status()["holder"] or {}).get("kind") == "gui")
        nb = RemoteTransport.connect(ep, name="notebook", pid=77, share=True)
        drv.apply_settings.emit({"timebase": {"scale": 1e-3}})          # refused: settings locked
        until(qtbot, lambda: rec.failed)
        qtbot.wait(200)
        assert rec.released == []
        assert (service.status()["holder"] or {}).get("kind") == "gui"
        drv.capture.emit(None)                                          # a completed action
        until(qtbot, lambda: rec.captured and rec.released, timeout=10000)
        until(qtbot, lambda: service.status()["holder"] is None)
    finally:
        client.close()
        if nb is not None:
            nb.close()


def _slow_queries(monkeypatch, fake, delay=0.01, entered=None, release=None):
    real = fake.query

    def slow(cmd):
        if entered is not None:
            entered.set()                   # the caller is waiting for this answer
        if release is not None:
            release.wait(delay)
        else:
            time.sleep(delay)
        return real(cmd)
    monkeypatch.setattr(fake, "query", slow)


def test_cancel_reaches_a_queued_capture(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    _slow_queries(monkeypatch, fake)              # the settings re-read after the apply: about a second
    drv.apply_settings.emit({"timebase": {"scale": 1e-3}})
    drv.capture.emit(None)                        # queued behind the apply
    until(qtbot, lambda: rec.busy)
    w.cancel()
    until(qtbot, lambda: len(rec.busy) >= 4 and rec.busy[-1] is False, timeout=10000)
    assert rec.failed == ["cancelled"]
    assert rec.captured == []
    drv.capture.emit(None)                        # the cancel was used up: the next capture runs
    until(qtbot, lambda: rec.captured, timeout=10000)
    assert rec.failed == ["cancelled"]


def test_cancel_while_idle_is_ignored(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    w.cancel()
    qtbot.wait(100)
    drv.capture.emit(None)
    until(qtbot, lambda: rec.captured or rec.failed, timeout=10000)
    assert rec.failed == [] and rec.captured


def test_shutdown_drops_queued_capture(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)
    w.shutdown()
    qtbot.wait(200)
    assert rec.captured == [] and rec.busy == [] and rec.failed == []
    assert service.status()["clients"] == []


def test_cancel_reaches_a_capture_that_is_still_queued(qtbot, desk, monkeypatch):
    """The worker is idle, but the capture is still in its event queue: the cancel must reach it.

    The worker's poll (a status check, not a job) is held up, so the worker is busy without a job
    running: the capture asked for in the meantime waits in the queue."""
    from metrideck.desk import worker as worker_mod

    w, drv, rec, fake, ep, service = desk
    entered, release = threading.Event(), threading.Event()

    def slow_status(*a, **k):
        entered.set()
        release.wait(10)
        return None
    monkeypatch.setattr(worker_mod, "fetch_status", slow_status)
    try:
        assert entered.wait(10)                 # the poll is in flight: the worker is not running a job
        w.request_capture(None)                 # the capture waits in the worker's event queue
        w.cancel()                              # ... and the user cancels it
    finally:
        release.set()
    until(qtbot, lambda: rec.failed or rec.captured, timeout=10000)
    assert rec.failed == ["cancelled"]
    assert rec.captured == []
    assert rec.finished == [(False, "cancelled")]


def test_live_reuses_settings_between_frames(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    calls = []
    real = Scope.settings

    def counted(self, *a, **k):
        calls.append(1)
        return real(self, *a, **k)
    monkeypatch.setattr(Scope, "settings", counted)
    drv.set_live.emit(True)
    until(qtbot, lambda: len(rec.captured) >= 4, timeout=10000)
    drv.set_live.emit(False)
    qtbot.wait(100)
    assert len(calls) == 1
    drv.apply_settings.emit({"timebase": {"scale": 1e-3}})           # an apply re-reads ...
    until(qtbot, lambda: rec.settings)
    n = len(rec.captured)
    drv.set_live.emit(True)
    until(qtbot, lambda: len(rec.captured) >= n + 2, timeout=10000)
    drv.set_live.emit(False)
    assert len(calls) == 2                                           # ... and Live uses that read
    assert float(rec.captured[-1][1][":TIMebase:SCALe"]) == 1e-3


def test_live_resumes_after_outage(qtbot, desk, make_service):
    w, drv, rec, fake, ep, service = desk
    drv.set_live.emit(True)
    until(qtbot, lambda: rec.captured, timeout=10000)
    service.stop()
    until(qtbot, lambda: rec.failed)
    n = len(rec.captured)
    fake2 = FakeTransport()
    make_service(lambda r, ms: fake2)
    until(qtbot, lambda: len(rec.captured) > n, timeout=15000)       # the poll sees it, Live reconnects
    drv.set_live.emit(False)
    assert len(rec.failed) == 1


def test_apply_rejects_non_dict_group(qtbot, desk, caplog):
    w, drv, rec, fake, ep, service = desk
    before = fake.state["TIM:SCAL"]
    drv.apply_settings.emit({"timebase": 1e-3})
    until(qtbot, lambda: rec.failed)
    assert rec.failed == ["setting group 'timebase' needs a dict of values, got 0.001"]
    assert fake.state["TIM:SCAL"] == before
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_apply_partial_failure_reports_what_the_scope_has(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    drv.apply_settings.emit({"timebase": {"scale": 1e-3}, "ch1": {"scale": 999}})
    until(qtbot, lambda: rec.failed and rec.settings)
    assert "out of range" in rec.failed[0]
    assert fake.state["TIM:SCAL"] == 1e-3
    assert float(rec.settings[-1][":TIMebase:SCALe"]) == 1e-3


def test_handover_reread_is_quiet(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    client = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))
    calls = []

    def broken(self, *a, **k):
        calls.append(1)
        raise DsoError("boom")
    try:
        monkeypatch.setattr(Scope, "settings", broken)
        drv.override.emit()                        # MetriDeck holds after pytest: a background re-read
        until(qtbot, lambda: calls)
        qtbot.wait(200)
        assert rec.failed == []
    finally:
        client.close()


def test_shutdown_during_slow_capture_returns_at_once(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    fake.delay_per_packet = 0.05                   # 400K: ~10 s, and as long again to drain
    drv.capture.emit(400_000)
    until(qtbot, lambda: rec.progress, timeout=10000)
    t0 = time.monotonic()
    w.shutdown()                                   # the window must not freeze: no 30 s wait first
    assert w.qthread.isFinished()
    assert time.monotonic() - t0 < 2
    fake.delay_per_packet = 0.0                    # the service finishes the abandoned transfer quickly


def test_shutdown_during_a_slow_settings_read_returns_at_once(qtbot, desk, monkeypatch):
    """A settings read takes ~25 s on the real scope: closing the window must not wait for it.

    The read is a job like any other: it is cut like a capture, the service finishes the abandoned
    transfer itself, and the window closes at once."""
    w, drv, rec, fake, ep, service = desk
    entered = threading.Event()
    release = threading.Event()
    _slow_queries(monkeypatch, fake, delay=5.0, entered=entered, release=release)
    try:
        drv.read_settings.emit()
        assert entered.wait(10)                        # the read is in flight: the scope is not answering
        t0 = time.monotonic()
        w.shutdown()                                   # the window must not freeze for the read
        assert time.monotonic() - t0 < 2
        assert w.qthread.isFinished()
    finally:
        release.set()


def test_late_cancel_never_hits_the_next_capture(qtbot, desk):
    """A cancel that lands after a capture's transfer is over must not cancel the capture queued behind it."""
    from PySide6.QtCore import Qt

    w, drv, rec, fake, ep, service = desk
    late = []

    def cancel_after_transfer(cap, settings):      # on the worker thread, still inside the first job
        if not late:
            late.append(True)
            w.cancel()
    w.captured.connect(cancel_after_transfer, Qt.DirectConnection)
    drv.capture.emit(None)
    drv.capture.emit(None)                         # queued behind the first
    until(qtbot, lambda: len(rec.captured) == 2 or rec.failed, timeout=10000)
    assert rec.failed == [] and len(rec.captured) == 2


def test_shutdown_during_connect_starts_no_transfer(qtbot, desk, monkeypatch):
    from metrideck.service import launch

    w, drv, rec, fake, ep, service = desk
    real = launch.ensure_service
    entered = []

    def slow_ensure(*a, **k):
        entered.append(True)
        time.sleep(0.5)                            # shutdown() lands while connecting
        return real(*a, **k)
    monkeypatch.setattr(launch, "ensure_service", slow_ensure)
    n = len(fake.log)
    drv.capture.emit(None)
    until(qtbot, lambda: entered)
    w.shutdown()
    assert w.qthread.isFinished()
    assert not any("WAV" in c.upper() for c in fake.log[n:])
    assert rec.captured == []


def test_shutdown_says_whether_the_thread_stopped(qtbot, desk, monkeypatch):
    """A service that answers status but never the connection request: the window has to ask again later, and is
    not made to wait the whole time again."""
    from metrideck.service import launch

    w, drv, rec, fake, ep, service = desk
    for name in ("SHUTDOWN_WAIT_MS", "SHUTDOWN_ABORT_WAIT_MS", "SHUTDOWN_STUCK_WAIT_MS"):
        monkeypatch.setattr(ScopeWorker, name, 100)
    real, entered, release = launch.ensure_service, threading.Event(), threading.Event()

    def stuck(*a, **k):
        entered.set()
        release.wait(20)
        return real(*a, **k)

    monkeypatch.setattr(launch, "ensure_service", stuck)
    drv.capture.emit(None)
    try:
        until(qtbot, entered.is_set)
        assert w.shutdown() is False
        monkeypatch.setattr(ScopeWorker, "SHUTDOWN_STUCK_WAIT_MS", 20_000)
        t0 = time.monotonic()
        assert w.shutdown() is False and time.monotonic() - t0 < 2
    finally:
        release.set()
    until(qtbot, lambda: w.shutdown() is True)


def test_ask_release_reports_delivery(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    client = Scope(RemoteTransport.connect(ep, name="pytest", pid=4121))
    try:
        assert service.status()["holder"]["name"] == "pytest"
        drv.ask_release.emit()
        until(qtbot, lambda: rec.release_asked == [False])         # holder has no handler
        client.transport.on_release_request(lambda req: None)
        drv.ask_release.emit()
        until(qtbot, lambda: rec.release_asked == [False, True])
        assert rec.failed == []
    finally:
        client.close()


# ---- final review ----------------------------------------------------------------------

def _count_settings(monkeypatch):
    calls = []
    real = Scope.settings

    def counted(self, *a, **k):
        calls.append(time.monotonic())
        return real(self, *a, **k)
    monkeypatch.setattr(Scope, "settings", counted)
    return calls


def test_explicit_capture_after_a_fresh_read_does_not_reread(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    calls = _count_settings(monkeypatch)
    drv.read_settings.emit()
    until(qtbot, lambda: rec.settings)
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)
    assert rec.finished == [(True, "")]
    assert len(calls) == 1                              # the read, not the capture
    assert rec.captured[0][1] == rec.settings[0]


def test_capture_rereads_after_another_client_held(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    calls = _count_settings(monkeypatch)
    drv.read_settings.emit()
    until(qtbot, lambda: rec.settings)
    other = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))
    other.timebase.set(scale=2e-3)
    other.close()
    until(qtbot, lambda: any(v.holder and v.holder["name"] == "pytest" for v in rec.views))
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)
    assert len(calls) == 2                              # re-read inside the capture's own hold
    assert float(rec.captured[0][1][":TIMebase:SCALe"]) == 2e-3


def test_share_client_calls_do_not_reread_for_live(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    calls = _count_settings(monkeypatch)
    nb = RemoteTransport.connect(ep, name="notebook", pid=77, share=True)
    try:
        until(qtbot, lambda: rec.views and rec.views[-1].settings_locked_by == "notebook (PID 77)")
        drv.set_live.emit(True)
        until(qtbot, lambda: rec.captured, timeout=10000)
        for _ in range(8):                              # the notebook keeps using the scope between frames
            nb.query(":TIMebase:SCALe?")
            qtbot.wait(120)
        n = len(rec.captured)
        until(qtbot, lambda: len(rec.captured) > n, timeout=10000)
        drv.set_live.emit(False)
    finally:
        nb.close()
    assert len(calls) == 1                              # the first frame's read only


def test_override_hold_kept_without_a_user_action(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    client = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))
    try:
        drv.override.emit()
        until(qtbot, lambda: (service.status()["holder"] or {}).get("kind") == "gui")
        until(qtbot, lambda: rec.settings)              # the hand-over re-read (not a user action)
        qtbot.wait(1000)
        assert rec.released == []
        assert (service.status()["holder"] or {}).get("kind") == "gui"
    finally:
        client.close()


def test_capture_finished_once_per_capture(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)
    assert rec.finished == [(True, "")]
    fake.delay_per_packet = 0.005
    n = len(rec.progress)
    drv.capture.emit(400_000)
    until(qtbot, lambda: len(rec.progress) > n, timeout=10000)
    w.cancel()
    until(qtbot, lambda: len(rec.finished) == 2, timeout=15000)
    assert rec.finished[1] == (False, "cancelled")
    fake.delay_per_packet = 0.0
    from metrideck.desk import worker as worker_mod
    from metrideck.service import launch

    def no_service(*a, **k):
        raise DsoError("could not start the scope service: test")
    service.stop()
    until(qtbot, lambda: rec.failed and rec.failed[-1].startswith("lost connection"))
    monkeypatch.setattr(launch, "ensure_service", no_service)
    monkeypatch.setattr(worker_mod, "fetch_status", lambda ep, timeout_s=1.0, **kw: None)
    nfail = len(rec.failed)
    drv.capture.emit(None)                              # an outage already reported: no new message ...
    drv.capture.emit(None)
    until(qtbot, lambda: len(rec.finished) == 4, timeout=10000)
    qtbot.wait(100)
    assert len(rec.failed) == nfail
    assert [ok for ok, _ in rec.finished[2:]] == [False, False]     # ... but each capture still ends
    assert all(m for _, m in rec.finished[2:])
    assert len(rec.finished) == 4


def test_live_state_reports_pause_and_resume(qtbot, desk):
    w, drv, rec, fake, ep, service = desk
    fake.depth = 40_000
    drv.set_live.emit(True)
    until(qtbot, lambda: rec.live_states)
    running, reason = rec.live_states[-1]
    assert not running and "40000" in reason
    fake.depth = 4000
    until(qtbot, lambda: rec.live_states[-1] == (True, ""), timeout=5000)
    client = RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID)          # lifetime client: holds
    try:
        until(qtbot, lambda: rec.live_states[-1] == (False, "waiting for pytest"), timeout=5000)
    finally:
        client.close()
    until(qtbot, lambda: rec.live_states[-1] == (True, ""), timeout=5000)
    drv.set_live.emit(False)
    until(qtbot, lambda: rec.live_states[-1] == (False, ""))


def test_live_does_not_reconnect_every_tick_while_usb_is_down(qtbot, desk, monkeypatch):
    from metrideck.errors import ScopeNotFound
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)                            # connected
    until(qtbot, lambda: rec.finished, timeout=10000)
    unplugged = {"on": True}
    real_query = type(fake).query

    def query(self, cmd, *a, **k):
        if unplugged["on"]:
            raise ScopeNotFound("scope unplugged")
        return real_query(self, cmd, *a, **k)
    monkeypatch.setattr(type(fake), "query", query)
    other = RemoteTransport.connect(ep, name="metrideck find", pid=555)       # another program hits the unplug
    with pytest.raises(ScopeNotFound):
        other.query("*IDN?")
    other.close()
    until(qtbot, lambda: rec.views[-1].text == "Scope not connected")
    gen = w._gen
    drv.set_live.emit(True)
    until(qtbot, lambda: rec.live_states and rec.live_states[-1] == (False, "scope not connected"))
    qtbot.wait(1500)                                  # three Live ticks
    drv.set_live.emit(False)
    assert w._gen == gen                              # Live waits; it doesn't reconnect on every tick
    assert w._scope is not None
    unplugged["on"] = False


# ---- open items ------------------------------------------------------------------------

def test_reconnect_then_capture_reports_the_fresh_settings_once(qtbot, desk, make_service, monkeypatch):
    """A settings read the worker does itself (inside a capture, after a reconnect) reaches the setup panel."""
    w, drv, rec, fake, ep, service = desk
    drv.read_settings.emit()
    until(qtbot, lambda: len(rec.settings) == 1)
    assert float(rec.settings[0][":TIMebase:SCALe"]) != 2e-3
    service.stop()
    until(qtbot, lambda: rec.views[-1].text == "Scope service not running", timeout=5000)
    fake2 = FakeTransport()
    _svc2, ep2 = make_service(lambda r, ms: fake2)
    other = Scope(RemoteTransport.connect(ep2, name="pytest", pid=OTHER_PID))
    other.timebase.set(scale=2e-3)
    other.close()
    calls = _count_settings(monkeypatch)
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)
    assert rec.finished == [(True, "")]
    qtbot.wait(100)
    assert len(calls) == 1                              # re-read inside the capture's hold
    assert len(rec.settings) == 2                       # ... and shown once, with the fresh values
    assert float(rec.settings[1][":TIMebase:SCALe"]) == 2e-3
    assert rec.settings[1] == rec.captured[0][1]


@pytest.mark.parametrize("own_failure", [False, True], ids=["other-client-hits-it", "live-hits-it"])
def test_live_resumes_after_a_replug_by_itself(qtbot, desk, monkeypatch, own_failure):
    from metrideck.errors import ScopeNotFound
    monkeypatch.setattr(ScopeWorker, "PROBE_INTERVAL_S", 0.15)
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)
    unplugged = {"on": True}
    real_query = type(fake).query

    def query(self, cmd, *a, **k):
        if unplugged["on"]:
            raise ScopeNotFound("scope unplugged")
        return real_query(self, cmd, *a, **k)
    monkeypatch.setattr(type(fake), "query", query)
    if own_failure:
        drv.set_live.emit(True)
        until(qtbot, lambda: rec.failed, timeout=10000)
    else:
        other = RemoteTransport.connect(ep, name="metrideck find", pid=555)
        with pytest.raises(ScopeNotFound):
            other.query("*IDN?")
        other.close()
        until(qtbot, lambda: rec.views[-1].text == "Scope not connected")
        drv.set_live.emit(True)
    until(qtbot, lambda: rec.live_states and rec.live_states[-1] == (False, "scope not connected"))
    assert rec.views[-1].color == "red"
    nfail = len(rec.failed)
    qtbot.wait(450)                                   # a few probes fail: quietly
    assert len(rec.failed) == nfail
    assert rec.live_states[-1] == (False, "scope not connected")
    unplugged["on"] = False                           # replugged
    n = len(rec.captured)
    until(qtbot, lambda: len(rec.captured) > n and rec.live_states[-1] == (True, ""), timeout=8000)
    assert rec.views[-1].color != "red"
    drv.set_live.emit(False)
    assert len(rec.failed) == nfail


def test_reconnect_probe_never_restarts_a_stopped_service(qtbot, desk, monkeypatch):
    """The user stops the service during a USB outage: the Live probe must not start it again."""
    from metrideck.errors import ScopeNotFound
    from metrideck.service import launch
    monkeypatch.setattr(ScopeWorker, "PROBE_INTERVAL_S", 0.12)
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)

    def unplugged(self, cmd, *a, **k):
        raise ScopeNotFound("scope unplugged")
    monkeypatch.setattr(type(fake), "query", unplugged)
    drv.set_live.emit(True)
    until(qtbot, lambda: rec.live_states and rec.live_states[-1] == (False, "scope not connected"), timeout=10000)
    starts = []

    def start_service(*a, **k):
        starts.append(1)
        raise DsoError("could not start the scope service (test)")
    monkeypatch.setattr(launch, "start_service", start_service)
    n_states = len(rec.live_states)
    service.stop()
    # Live says "service not running" only once a probe has found it stopped (and set the outage): wait for
    # that queued signal, then give several more probe intervals the chance to start the service again
    until(qtbot, lambda: "scope service not running" in [r for _, r in rec.live_states[n_states:]])
    qtbot.wait(3 * int(ScopeWorker.PROBE_INTERVAL_S * 1000))
    drv.set_live.emit(False)
    assert starts == []
    assert w._outage == "service"
    until(qtbot, lambda: rec.views[-1].text == "Scope service not running")


def test_reconnect_probe_keeps_an_override_hold(qtbot, desk, monkeypatch):
    """A probe drops the connection; while an override hold is active that would let the scope go."""
    monkeypatch.setattr(ScopeWorker, "PROBE_INTERVAL_S", 0.1)
    w, drv, rec, fake, ep, service = desk
    client = Scope(RemoteTransport.connect(ep, name="pytest", pid=OTHER_PID))
    try:
        drv.override.emit()
        until(qtbot, lambda: (service.status()["holder"] or {}).get("kind") == "gui")
        until(qtbot, lambda: w._override_held)
        until(qtbot, lambda: rec.settings)            # the hand-over re-read is done: no op reopens USB
        qtbot.wait(100)
        service._close_usb("error")                   # USB fails while MetriDeck holds the scope
        until(qtbot, lambda: rec.views[-1].text == "Scope not connected")
        gen = w._gen
        drv.set_live.emit(True)
        qtbot.wait(350)                               # several probe intervals
        drv.set_live.emit(False)
        assert rec.released == []
        assert w._override_held and w._gen == gen
        assert (service.status()["holder"] or {}).get("kind") == "gui"
    finally:
        client.close()


def test_reconnect_probe_connects_to_the_service_it_checked(qtbot, desk, monkeypatch):
    """The service stops between the probe's check and its connect: the probe must not start a new one."""
    from metrideck.desk import worker as worker_mod
    from metrideck.errors import ScopeNotFound
    from metrideck.service import launch
    monkeypatch.setattr(ScopeWorker, "PROBE_INTERVAL_S", 0.1)
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)

    def unplugged(self, cmd, *a, **k):
        raise ScopeNotFound("scope unplugged")
    monkeypatch.setattr(type(fake), "query", unplugged)
    other = RemoteTransport.connect(ep, name="metrideck find", pid=555)       # another program hits the unplug
    with pytest.raises(ScopeNotFound):
        other.query("*IDN?")
    other.close()
    until(qtbot, lambda: rec.views[-1].text == "Scope not connected")
    assert w._scope is not None                       # still connected: only the probe path reads the status
    starts, stopped = [], []

    def start_service(*a, **k):
        starts.append(1)
        raise DsoError("could not start the scope service (test)")
    monkeypatch.setattr(launch, "start_service", start_service)
    real_fetch = worker_mod.fetch_status

    def fetch_then_stop(e, *a, **k):
        status = real_fetch(e, *a, **k)
        if status is not None and not stopped:
            stopped.append(1)
            service.stop()                            # gone right after the check
        return status
    monkeypatch.setattr(worker_mod, "fetch_status", fetch_then_stop)
    drv.set_live.emit(True)
    until(qtbot, lambda: stopped, timeout=5000)
    qtbot.wait(400)
    drv.set_live.emit(False)
    assert starts == []


def test_reconnect_probe_lost_connection_is_a_service_outage(qtbot, desk, monkeypatch):
    """The service stops right after the probe's status check, so connect says "lost connection": that is
    an outage (not an UnboundLocalError), and nothing starts a service."""
    from metrideck.desk import worker as worker_mod
    from metrideck.errors import ScopeNotFound
    from metrideck.service import launch
    monkeypatch.setattr(ScopeWorker, "PROBE_INTERVAL_S", 0.3)
    w, drv, rec, fake, ep, service = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.finished, timeout=10000)

    def unplugged(self, cmd, *a, **k):
        raise ScopeNotFound("scope unplugged")
    monkeypatch.setattr(type(fake), "query", unplugged)
    other = RemoteTransport.connect(ep, name="metrideck find", pid=555)
    with pytest.raises(ScopeNotFound):
        other.query("*IDN?")
    other.close()
    until(qtbot, lambda: rec.views[-1].text == "Scope not connected")
    starts, errors = [], []
    monkeypatch.setattr(launch, "start_service", lambda *a, **k: starts.append(1))

    def lost(*a, **k):
        raise DsoError("lost connection to the scope service (test)")
    monkeypatch.setattr(worker_mod.RemoteTransport, "connect", staticmethod(lost))
    real_failure = w._failure
    monkeypatch.setattr(w, "_failure", lambda e, *a, **k: (errors.append(e), real_failure(e, *a, **k)))
    n_views = len(rec.views)
    drv.set_live.emit(True)
    until(qtbot, lambda: errors, timeout=5000)
    drv.set_live.emit(False)
    assert isinstance(errors[0], DsoError)
    # `status_changed` and then `live_state` are two queued signals: wait for each. Only connect fails here, the
    # service still runs, so the next poll shows "Scope not connected" again: look among the views since Live.
    until(qtbot, lambda: "Scope service not running" in [v.text for v in rec.views[n_views:]])
    until(qtbot, lambda: "scope service not running" in [r for _, r in rec.live_states])
    assert starts == []


NO_TRIGGER = "no waveform (test): the scope waits for a trigger"


def _no_trigger(monkeypatch, fail: dict) -> list:
    """Scope.capture fails with NoTrigger while fail["on"] (Normal sweep, no signal). Returns its call log."""
    from metrideck.errors import NoTrigger
    real, calls = Scope.capture, []

    def capture(self, *a, **k):
        calls.append(fail["on"])
        if fail["on"]:
            raise NoTrigger(NO_TRIGGER)
        return real(self, *a, **k)
    monkeypatch.setattr(Scope, "capture", capture)
    return calls


def test_a_failed_meters_poll_is_said_to_the_meters_tab_once(qtbot, desk, monkeypatch):
    """The Meters tab polls the scope for its Hantek tiles. A failed poll is `meter_failed`, once per problem, not
    `failed` (the status bar's, and a Waveforms settings read waiting for its answer takes it as its own); the
    problem is said again when polling starts again. A capture's failure is still `failed`."""
    w, drv, rec, fake, ep, service = desk
    fail = {"on": False}
    calls = _no_trigger(monkeypatch, fail)
    w.set_meter_live(True)
    until(qtbot, lambda: rec.captured, timeout=10000)
    fail["on"] = True
    until(qtbot, lambda: rec.meter_failed, timeout=5000)
    n = sum(calls)
    until(qtbot, lambda: sum(calls) >= n + 3, timeout=5000)      # more failing polls, each one finished
    qtbot.wait(100)
    assert rec.meter_failed == [NO_TRIGGER]
    assert rec.failed == []
    assert rec.live_states == []                                 # Waveforms Live is not on: nothing says it is

    w.set_meter_live(False)                                      # Live All paused, then resumed
    w.set_meter_live(True)
    until(qtbot, lambda: len(rec.meter_failed) == 2, timeout=5000)
    assert rec.meter_failed == [NO_TRIGGER, NO_TRIGGER]

    drv.capture.emit(None)                                       # the Waveforms Capture button, while Meters polls
    until(qtbot, lambda: rec.failed, timeout=10000)
    w.set_meter_live(False)
    assert rec.failed == [NO_TRIGGER]
    assert len(rec.meter_failed) == 2


def test_a_failed_waveforms_live_frame_is_still_failed(qtbot, desk, monkeypatch):
    w, drv, rec, fake, ep, service = desk
    _no_trigger(monkeypatch, {"on": True})
    drv.set_live.emit(True)
    until(qtbot, lambda: rec.failed, timeout=10000)
    until(qtbot, lambda: (False, NO_TRIGGER) in rec.live_states)
    drv.set_live.emit(False)
    assert rec.failed == [NO_TRIGGER]
    assert rec.meter_failed == []


def test_startup_settings_read_is_small(qtbot, desk, monkeypatch):
    """The window's first read asks the panel keys only (a full snapshot is ~24 s on the real scope)."""
    from metrideck.scope import PANEL_KEYS
    w, drv, rec, fake, ep, service = desk
    queries = []
    real_query = type(fake).query

    def counting(self, cmd, *a, **k):
        queries.append(cmd)
        return real_query(self, cmd, *a, **k)
    monkeypatch.setattr(type(fake), "query", counting)
    drv.read_settings.emit()
    until(qtbot, lambda: rec.settings)
    assert len(queries) <= 30
    assert set(rec.settings[0]) == set(PANEL_KEYS)
    drv.capture.emit(None)
    until(qtbot, lambda: rec.captured, timeout=10000)
    assert set(rec.captured[0][1]) == set(PANEL_KEYS)


# ---- the status of every instrument (Plan 3, Task 1) ----------------------------------------

rig = test_slots.rig            # an in-process service with two simulated Fluke 123 meters


def test_status_changed_still_carries_statusview(qtbot, desk):
    """A1: `status_changed` still carries a `StatusView` and `last_view` is unchanged; behind it the worker
    now publishes the service's own status, which covers every instrument."""
    from metrideck.desk.status import StatusView

    w, drv, rec, fake, ep, _ = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.captured, timeout=10000)
    assert rec.views and all(isinstance(v, StatusView) for v in rec.views)
    # the capture is delivered before the service says that the scope is free again: on a loaded runner the test
    # looked in between (seen on GitHub's ubuntu runner)
    until(qtbot, lambda: (rec.views[-1].color, rec.views[-1].text) == ("green", "Free"))
    until(qtbot, lambda: w.last_view is rec.views[-1], timeout=1000)
    until(qtbot, lambda: rec.service_statuses and "instruments" in rec.service_statuses[-1])
    until(qtbot, lambda: w.last_service_status == rec.service_statuses[-1], timeout=2000)

    n = len(rec.service_statuses)
    nb = RemoteTransport.connect(ep, name="notebook", pid=77, share=True)   # follows changes, not just polls
    try:
        until(qtbot, lambda: len(rec.service_statuses) > n, timeout=1500)
    finally:
        nb.close()


def test_service_status_emitted_for_fluke_only_change(qtbot, rig):
    """One meter's slot changing is news of its own: the Hantek's `StatusView` never moves."""
    w = ScopeWorker().start()
    rec = Recorder(w)
    holder = None
    try:
        until(qtbot, lambda: rec.service_statuses and "instruments" in rec.service_statuses[-1], timeout=8000)
        idle = rec.service_statuses[-1]["instruments"]["fluke123"]
        assert (idle["id"], idle["port"], idle["state"]) == ("fluke123", "COM6", "closed")
        assert idle["holder"] is None and idle["retiring"] is False
        views = list(rec.views)
        holder = rig.fluke("A", share=True)                       # a share client, and it takes the meter
        test_slots.ok(test_slots.fcall(holder, {"op": "acquire"}))
        until(qtbot, lambda: (rec.service_statuses[-1]["instruments"]["fluke123"]["holder"] or {}).get("name")
                          == "A", timeout=8000)
        assert rec.views == views          # nothing about the Hantek changed, and its share client locks nothing
        assert w.last_service_status == rec.service_statuses[-1]
        assert w.last_view is views[-1]
    finally:
        if holder is not None:
            holder.close()
        w.shutdown()
        assert w.qthread.wait(5000)


@pytest.fixture
def v1_service(monkeypatch):
    """The in-process service exactly as an older one answers: no `protocol` field ever reaches it."""
    from metrideck.service import server

    real_hello = server.ScopeService._op_hello
    real_subscribe = server.ScopeService._serve_subscriber

    def without_protocol(header):
        return {k: v for k, v in header.items() if k != "protocol"}

    def hello(self, conn, header, payload=b""):
        return real_hello(self, conn, without_protocol(header), payload)

    def subscribe(self, conn, header):
        return real_subscribe(self, conn, without_protocol(header))

    monkeypatch.setattr(server.ScopeService, "_op_hello", hello)
    monkeypatch.setattr(server.ScopeService, "_serve_subscriber", subscribe)


def test_hantek_against_v1_service_unchanged(qtbot, v1_service, desk):
    """A service older than protocol 2 keeps today's behaviour: the capture works, the status is the v1 dict,
    and the Hantek page shows what it always showed."""
    w, drv, rec, fake, ep, _ = desk
    drv.capture.emit(None)
    until(qtbot, lambda: rec.captured, timeout=10000)
    assert rec.failed == []
    until(qtbot, lambda: (rec.views[-1].color, rec.views[-1].text) == ("green", "Free"), timeout=2000)
    assert rec.service_statuses
    assert all("instruments" not in s and "protocol" not in s for s in rec.service_statuses)
    assert set(rec.service_statuses[-1]) == {"usb", "resource", "holder", "waiting", "clients"}
