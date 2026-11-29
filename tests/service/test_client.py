"""RemoteTransport: the client side of the scope service."""
from __future__ import annotations

import socket
import threading

import pytest

from hantek_dso2000.errors import DsoError, Preempted, ScopeBusy
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.scope import Scope
from hantek_dso2000.service.broker import ClientInfo
from hantek_dso2000.service.client import RemoteTransport
from hantek_dso2000.service.protocol import recv_msg, send_msg

from .conftest import connect, hello_header, wait_until


def _join(t: threading.Thread) -> None:
    t.join(3)
    assert not t.is_alive()


def test_scope_over_remote_transport_reads_settings(fake_service):
    _, fake, ep = fake_service
    rt = RemoteTransport.connect(ep, name="t")
    try:
        assert Scope(rt).timebase.scale == fake.state["TIM:SCAL"]
    finally:
        rt.close()


def test_deep_capture_through_service(fake_service):
    _, fake, ep = fake_service
    rt = RemoteTransport.connect(ep, name="t")
    gui = RemoteTransport.connect(ep, name="g", kind="gui")
    seen: list[dict] = []
    calls: list[tuple[int, int]] = []

    def progress(done, total):
        calls.append((done, total))
        if not seen:
            seen.append(gui.status())

    try:
        s = Scope(rt)
        s.ch1.set(enabled=True)
        s.ch2.set(enabled=False)
        cap = s.capture(points=40_000, progress=progress)
        assert len(cap.ch1.volts) == 40_000
        assert calls[-1][0] == calls[-1][1]
        assert fake.depth == 4000
        assert seen[0]["holder"]["activity"].startswith("capture ")
    finally:
        gui.close()
        rt.close()


def test_share_client_holds_only_during_jobs(fake_service):
    service, _, ep = fake_service
    s = RemoteTransport.connect(ep, name="S", share=True)
    g = RemoteTransport.connect(ep, name="G", kind="gui")
    got = threading.Event()

    def gui_query():
        g.query("*IDN?")
        got.set()

    try:
        assert "DSO2D15" in g.query("*IDN?")            # S is idle: not blocked
        with Scope(s).preserved():
            t = threading.Thread(target=gui_query)
            t.start()
            wait_until(lambda: len(service.status()["waiting"]) == 1)
            assert not got.is_set()
        assert got.wait(3)
        _join(t)
    finally:
        g.close()
        s.close()


def test_waiting_notice_once(fake_service):
    _, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A", pid=4321)
    notices: list[dict] = []
    noticed = threading.Event()
    out: list[RemoteTransport] = []

    def on_wait(holder):
        notices.append(holder)
        noticed.set()

    def run():
        out.append(RemoteTransport.connect(ep, name="B", on_wait=on_wait))

    t = threading.Thread(target=run)
    t.start()
    try:
        assert noticed.wait(3)
        a.close()
        _join(t)
        assert len(notices) == 1
        assert notices[0]["name"] == "A" and notices[0]["pid"] == 4321
    finally:
        a.close()
        for b in out:
            b.close()


def test_wait_s_raises_scope_busy(fake_service):
    _, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A", pid=77)
    try:
        with pytest.raises(ScopeBusy) as e:
            RemoteTransport.connect(ep, name="B", wait_s=0.2, on_wait=lambda h: None)
        assert e.value.holder["name"] == "A" and "A" in str(e.value)
    finally:
        a.close()


def test_default_wait_notice_logged_once(fake_service, caplog):
    _, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A", pid=88)
    try:
        with caplog.at_level("WARNING", logger="hantek_dso2000"):
            with pytest.raises(ScopeBusy):
                RemoteTransport.connect(ep, name="B", wait_s=0.2)
    finally:
        a.close()
    msgs = [r.getMessage() for r in caplog.records if "waiting for" in r.getMessage()]
    assert msgs == ["waiting for A (PID 88) to finish with the scope…"]


def test_ctrl_c_while_queued_leaves_queue(fake_service):
    """A real SIGINT while queued in hello interrupts the wait promptly (Windows can't interrupt a blocking
    recv) and the dropped socket takes the client out of the queue."""
    import signal
    import time

    service, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A")
    fired: list[float] = []
    finished = threading.Event()

    def interrupt():
        try:
            wait_until(lambda: [w["name"] for w in service.status()["waiting"]] == ["B"], timeout=5)
        except AssertionError:
            return
        fired.append(time.monotonic())
        signal.raise_signal(signal.SIGINT)
        if not finished.wait(3):
            a.close()                                    # safety net: never leave the main thread stuck

    t = threading.Thread(target=interrupt, daemon=True)
    t.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            RemoteTransport.connect(ep, name="B", on_wait=lambda h: None)
        elapsed = time.monotonic() - fired[0]
        assert elapsed < 1.0, f"KeyboardInterrupt took {elapsed:.1f} s"
        wait_until(lambda: service.status()["waiting"] == [])
        assert service.status()["holder"]["name"] == "A"
    finally:
        finished.set()
        a.close()
        t.join(5)


def test_service_gone_raises_dso_error(fake_service):
    service, _, ep = fake_service
    rt = RemoteTransport.connect(ep, name="t")
    service.stop()
    with pytest.raises(DsoError, match="^lost connection to the scope service"):
        rt.query("*IDN?")
    rt.close()
    rt.close()                                           # idempotent, never raises


def test_usb_unplug_and_replug_through_scope(make_service):
    class Unplugged(FakeTransport):
        def query(self, cmd):
            raise DsoError("USB I/O error: unplugged")

    transports = [Unplugged(), FakeTransport()]
    service, ep = make_service(lambda r, ms: transports.pop(0))
    rt = RemoteTransport.connect(ep, name="t")
    try:
        s = Scope(rt)
        with pytest.raises(DsoError):
            s.measure(1, "vpp")
        assert s.measure(1, "vpp")["vpp"] is not None
    finally:
        rt.close()


def test_preempted_is_sticky(fake_service):
    service, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A")
    try:
        service._broker.revoke(ClientInfo(id=99, name="Scope Desk", pid=77, kind="gui"))   # revoke A
        with pytest.raises(Preempted) as first:
            a.query("*IDN?")
        service.stop()                                   # no contact needed any more
        with pytest.raises(Preempted) as second:
            a.write(":RUN")
        assert str(second.value) == str(first.value)
    finally:
        a.close()


def test_hold_is_reentrant_and_released(fake_service):
    service, _, ep = fake_service
    s = RemoteTransport.connect(ep, name="S", share=True)
    try:
        with s.hold():
            with s.hold():
                assert service.status()["holder"]["name"] == "S"
            assert service.status()["holder"]["name"] == "S"
        assert service.status()["holder"] is None
    finally:
        s.close()


def test_report_activity_throttled_and_forced(fake_service):
    service, _, ep = fake_service
    rt = RemoteTransport.connect(ep, name="t")
    try:
        rt.report_activity("one", force=True)
        assert service.status()["holder"]["activity"] == "one"
        rt.report_activity("two")                        # within a second: dropped
        assert service.status()["holder"]["activity"] == "one"
        rt.report_activity("three", force=True)
        assert service.status()["holder"]["activity"] == "three"
    finally:
        rt.close()


def test_report_activity_swallows_lost_service(fake_service):
    service, _, ep = fake_service
    rt = RemoteTransport.connect(ep, name="t")
    service.stop()
    rt.report_activity("x", force=True)                  # no exception
    rt.close()


def test_timeout_setter_and_status(fake_service):
    _, _, ep = fake_service
    rt = RemoteTransport.connect(ep, name="t", timeout_ms=1500)
    try:
        assert rt.timeout_ms == 1500
        rt.timeout_ms = 4000
        assert rt.timeout_ms == 4000
        assert rt.status()["usb"] in ("open", "closed")
    finally:
        rt.close()


def test_preserved_releases_hold_after_exception(fake_service):
    service, _, ep = fake_service
    s = RemoteTransport.connect(ep, name="S", share=True)
    try:
        with pytest.raises(RuntimeError):
            with Scope(s).preserved():
                assert service.status()["holder"]["name"] == "S"
                raise RuntimeError("boom")
        assert service.status()["holder"] is None
    finally:
        s.close()


def test_share_queued_op_outlasts_socket_timeout(fake_service, monkeypatch):
    import time

    from hantek_dso2000.service import client

    monkeypatch.setattr(client, "_MIN_SOCKET_TIMEOUT_S", 0.3)
    service, _, ep = fake_service
    s1 = RemoteTransport.connect(ep, name="S1", share=True, timeout_ms=100)
    s2 = RemoteTransport.connect(ep, name="S2", share=True, timeout_ms=100)
    out: list = []

    def run():
        try:
            out.append(s2.query("*IDN?"))
        except Exception as e:  # noqa: BLE001
            out.append(e)

    try:
        with s1.hold():
            t = threading.Thread(target=run)
            t.start()
            wait_until(lambda: len(service.status()["waiting"]) == 1)
            time.sleep(0.7)                              # well past the shortened socket timeout
        _join(t)
        assert isinstance(out[0], str) and "DSO2D15" in out[0]
        assert "DSO2D15" in s2.query("*IDN?")            # still in step
    finally:
        s1.close()
        s2.close()


def test_socket_timeout_drops_connection_never_stale_reply(fake_service, monkeypatch):
    from hantek_dso2000.service import client

    monkeypatch.setattr(client, "_MIN_SOCKET_TIMEOUT_S", 0.3)
    service, _, ep = fake_service
    rt = RemoteTransport.connect(ep, name="A", timeout_ms=100)
    service._usb_mutex.acquire()                         # the service's USB op stalls behind this
    try:
        with pytest.raises(DsoError, match="^lost connection to the scope service"):
            rt.query("*IDN?")
    finally:
        service._usb_mutex.release()
    with pytest.raises(DsoError, match="^lost connection to the scope service"):
        rt.query("*IDN?")
    rt.close()


def _start_contender(service, ep):
    """Another client queries the scope on a thread; returns (client, thread, done) once it is queued or done."""
    other = RemoteTransport.connect(ep, name="other", kind="gui")
    done = threading.Event()

    def q():
        other.query("*IDN?")
        done.set()

    t = threading.Thread(target=q, daemon=True)
    t.start()
    try:
        wait_until(lambda: len(service.status()["waiting"]) == 1 or done.is_set())
    except AssertionError:
        pass
    return other, t, done


def _finish(contenders: list) -> None:
    for other, t, _ in contenders:
        t.join(3)
        other.close()


def test_release_inside_hold_keeps_later_holds_atomic(fake_service):
    service, _, ep = fake_service
    s = RemoteTransport.connect(ep, name="S", kind="gui")
    contenders: list = []
    try:
        with s.hold():
            s.release()                                  # nothing taken by override: a no-op
            assert (service.status()["holder"] or {}).get("name") == "S"
        assert service.status()["holder"] is None
        with s.hold():                                   # must still acquire
            contenders.append(_start_contender(service, ep))
            assert not contenders[-1][2].is_set()        # the other client waits for this job
            assert (service.status()["holder"] or {}).get("name") == "S"
        assert contenders[-1][2].wait(3)
    finally:
        _finish(contenders)
        s.close()


def test_override_inside_hold(fake_service):
    service, _, ep = fake_service
    g = RemoteTransport.connect(ep, name="Scope Desk", kind="gui")
    contenders: list = []
    try:
        with g.hold():
            assert g.override() is None                  # already holding: nothing revoked, nothing extra
            g.release()                                  # so this is a no-op
            assert (service.status()["holder"] or {}).get("name") == "Scope Desk"
        assert service.status()["holder"] is None
        with g.hold():
            contenders.append(_start_contender(service, ep))
            assert not contenders[-1][2].is_set()
        assert contenders[-1][2].wait(3)
    finally:
        _finish(contenders)
        g.close()


def test_override_and_release_balance(fake_service):
    service, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A", share=True)
    g = RemoteTransport.connect(ep, name="Scope Desk", kind="gui")
    contenders: list = []
    try:
        with Scope(a).preserved():
            assert g.override()["name"] == "A"
        assert service.status()["holder"]["name"] == "Scope Desk"
        g.release()
        assert service.status()["holder"] is None
        g.release()                                      # second release: no-op, no error
        b = RemoteTransport.connect(ep, name="B")        # another client gets the scope
        try:
            assert service.status()["holder"]["name"] == "B"
        finally:
            b.close()
        with g.hold():                                   # holds still work after an override/release
            contenders.append(_start_contender(service, ep))
            assert not contenders[-1][2].is_set()
        assert contenders[-1][2].wait(3)
    finally:
        _finish(contenders)
        g.close()
        a.close()


def test_abandoned_transfer_warning_through_service(fake_service, monkeypatch, caplog):
    """Through the service a failed drain is not the user's problem: the service finishes the transfer itself."""
    from hantek_dso2000 import scope as scope_mod

    _, _, ep = fake_service
    rt = RemoteTransport.connect(ep, name="t")

    def no_drain(*a, **k):
        raise DsoError("link died")
    monkeypatch.setattr(scope_mod, "drain_transfer", no_drain)
    from hantek_dso2000.service import guard as guard_mod
    monkeypatch.setattr(guard_mod, "drain_transfer", lambda *a, **k: 0)   # the service's own drain: not tested here

    def stop(done, total):
        if done < total:
            raise KeyboardInterrupt

    try:
        s = Scope(rt)
        s.ch1.set(enabled=True)
        s.ch2.set(enabled=False)
        with caplog.at_level("WARNING", logger="hantek_dso2000"):
            with pytest.raises(KeyboardInterrupt):
                s.capture(points=40_000, progress=stop)
        msgs = [r.getMessage() for r in caplog.records]
        assert not any("reopen the connection" in m for m in msgs), msgs
        assert any("the scope service finishes it before" in m for m in msgs), msgs
    finally:
        rt.close()


class Gated(FakeTransport):
    """read_raw blocks on `gate` while `armed`; `entered` is set when one does."""

    def __init__(self):
        super().__init__()
        self.armed = False
        self.gate, self.entered = threading.Event(), threading.Event()

    def read_raw(self):
        if self.armed:
            self.entered.set()
            assert self.gate.wait(2)
        return super().read_raw()


def test_queued_client_can_be_closed(fake_service):
    """A client queued for the scope must be closable: close() may not wait for the queued acquire."""
    import time

    service, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A")           # holds the scope
    s = RemoteTransport.connect(ep, name="S", share=True)
    errors: list[Exception] = []

    def hold():
        try:
            with s.hold():
                time.sleep(5)
        except DsoError as e:
            errors.append(e)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    try:
        wait_until(lambda: len(service.status()["waiting"]) == 1)
        closed = threading.Event()
        threading.Thread(target=lambda: (s.close(), closed.set()), daemon=True).start()
        assert closed.wait(3)                            # the close returns at once
        wait_until(lambda: service.status()["waiting"] == [])
        t.join(5)
        assert errors and "lost connection" in str(errors[0])
    finally:
        a.close()


def test_close_does_not_wait_for_the_service_drain(make_service, monkeypatch):
    """The bye reply must not wait for the service's recovery: the client's socket timeout is 30 s and
    the drain of an abandoned transfer takes minutes."""
    import time

    from hantek_dso2000 import hardware as hw
    from hantek_dso2000.service import client as client_mod

    monkeypatch.setattr(client_mod, "_MIN_SOCKET_TIMEOUT_S", 1.0)
    fake = Gated()
    service, ep = make_service(lambda r, ms: fake)
    rt = RemoteTransport.connect(ep, name="A")
    rt.write(":ACQuire:POINts 400000")
    for _ in range(3):
        rt.write(hw.WAVEFORM_QUERY)
        rt.read_raw()
    fake.armed = True                                 # the recovery blocks in the drain
    t0 = time.monotonic()
    try:
        rt.close()
        elapsed = time.monotonic() - t0
    finally:
        fake.armed = False
        fake.gate.set()
    assert elapsed < 0.5, f"close() waited {elapsed:.1f} s for the service's drain"
