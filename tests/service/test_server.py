import struct
import threading
import time

import numpy as np
import pytest

from metrideck import hardware as hw
from metrideck.arb import arb_block
from metrideck.errors import DsoError, ScopeTimeout
from metrideck.fake import FakeTransport
from metrideck.service.endpoint import read_endpoint
from metrideck.service.protocol import recv_msg
from metrideck.waveform import parse_header

from .conftest import call, connect, hello_header, raw_client, wait_until


def _bg(fn):
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    return t


def _query(sock, cmd):
    reply, _ = call(sock, {"op": "query", "cmd": cmd})
    assert reply.get("ok"), reply
    return reply["reply"]


def _packet(sock):
    call(sock, {"op": "write", "cmd": hw.WAVEFORM_QUERY})
    reply, pkt = call(sock, {"op": "read_raw"})
    assert reply.get("ok"), reply
    return pkt


def _transfer(sock):
    """Read one complete waveform transfer with raw ops; returns its byte count."""
    data, total = b"", None
    for _ in range(200):
        h = parse_header(_packet(sock))
        if h.empty:
            continue
        if h.offset == 0:
            data, total = b"", h.total
        assert total is not None and h.offset == len(data)
        data += b"x" * (h.length - hw.HEADER_LEN)
        if len(data) >= total:
            return total
    raise AssertionError("transfer did not complete")


def test_bad_token_rejected_and_closed(fake_service):
    service, fake, ep = fake_service
    s = connect(ep)
    reply, _ = call(s, hello_header(ep, token="nope"))
    assert reply["ok"] is False and reply["error"] == "DsoError" and reply["message"] == "bad service token"
    with pytest.raises(ConnectionError):
        recv_msg(s)
    s.close()
    # any op before a successful hello: error and close
    s = connect(ep)
    reply, _ = call(s, {"op": "query", "cmd": "*IDN?"})
    assert reply["ok"] is False
    with pytest.raises(ConnectionError):
        recv_msg(s)
    s.close()
    assert fake.log == []


def test_query_and_binary_ops_reach_fake(fake_service):
    service, fake, ep = fake_service
    s = raw_client(ep)
    assert "DSO2D15" in _query(s, "*IDN?")
    codes = (np.arange(4096) % 4096).astype(np.uint16)
    assert call(s, {"op": "write", "cmd": ":DDS:TYPE ARB1"})[0]["ok"]
    assert call(s, {"op": "write_raw"}, arb_block(codes))[0]["ok"]
    assert np.array_equal(fake.arb[1], codes)
    assert call(s, {"op": "timeout", "ms": 1500})[0]["ok"]
    _query(s, "*IDN?")
    assert fake.timeout_ms == 1500
    reply, _ = call(s, {"op": "frobnicate"})
    assert reply["ok"] is False and reply["message"] == "unknown op 'frobnicate'"
    assert "DSO2D15" in _query(s, "*IDN?")      # connection still open
    s.close()


def test_lifetime_client_blocks_second_client(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A", pid=11)
    b = connect(ep)
    waits, result = [], {}
    queued = threading.Event()

    def b_hello():
        from metrideck.service.protocol import send_msg
        send_msg(b, hello_header(ep, name="B", pid=22))
        first, _ = recv_msg(b)
        waits.append(first)
        queued.set()
        result["reply"] = recv_msg(b)[0]

    t = _bg(b_hello)
    assert queued.wait(2)
    assert waits[0] == {"waiting": {"id": 1, "name": "A", "pid": 11, "kind": "client", "share": False}}
    assert "reply" not in result
    a.close()
    t.join(2)
    assert result["reply"]["ok"] is True and result["reply"]["client_id"] == 2
    assert service.status()["holder"]["name"] == "B"
    b.close()


def test_gui_waits_behind_queued_client(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    g = raw_client(ep, name="G", kind="gui")
    c = connect(ep)
    got = {}
    tg = _bg(lambda: got.__setitem__("g", call(g, {"op": "acquire", "wait_s": None})[0]))
    wait_until(lambda: [w["name"] for w in service.status()["waiting"]] == ["G"])
    tc = _bg(lambda: got.__setitem__("c", call(c, hello_header(ep, name="C"))[0]))
    wait_until(lambda: len(service.status()["waiting"]) == 2)
    assert [w["name"] for w in service.status()["waiting"]] == ["C", "G"]
    a.close()
    tc.join(2)
    assert got["c"]["ok"] and service.status()["holder"]["name"] == "C"
    assert "g" not in got
    c.close()
    tg.join(2)
    assert got["g"]["ok"] and service.status()["holder"]["name"] == "G"
    assert call(g, {"op": "release"})[0]["ok"]
    assert service.status()["holder"] is None
    g.close()


def test_share_client_query_pair_is_atomic(fake_service):
    service, fake, ep = fake_service
    s = raw_client(ep, name="S", share=True)
    g = raw_client(ep, name="G", kind="gui")
    assert service.status()["holder"] is None           # share clients don't hold at hello
    assert call(s, {"op": "write", "cmd": "*IDN?"})[0]["ok"]
    assert service.status()["holder"]["name"] == "S"    # implicit lock kept: unread reply
    got = {}
    t = _bg(lambda: got.__setitem__("g", _query(g, ":TIMebase:SCALe?")))
    wait_until(lambda: [w["name"] for w in service.status()["waiting"]] == ["G"])
    assert "g" not in got
    reply, data = call(s, {"op": "read_raw"})
    assert reply["ok"] and b"DSO2D15" in data
    t.join(2)
    assert float(got["g"]) == fake.state["TIM:SCAL"]
    assert service.status()["holder"] is None
    s.close()
    g.close()


def test_killed_holder_mid_query_reply_discarded(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    assert call(a, {"op": "write", "cmd": "*IDN?"})[0]["ok"]
    a.close()
    b = raw_client(ep, name="B")
    assert float(_query(b, ":TIMebase:SCALe?")) == fake.state["TIM:SCAL"]
    b.close()


def test_killed_holder_mid_deep_transfer_recovered(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    assert call(a, {"op": "write", "cmd": ":ACQuire:POINts 400000"})[0]["ok"]
    for _ in range(3):
        _packet(a)
    a.close()
    b = raw_client(ep, name="B")
    assert _query(b, ":ACQuire:POINts?") == "4000"
    # the first frame after a depth change may still be the old (stale) one, as on the unit
    totals = [_transfer(b) for _ in range(2)]
    assert totals[-1] == 4000 and set(totals) <= {4000, 400000}
    assert fake.jammed is False
    b.close()


def test_wrong_resource_rejected(make_service):
    fake = FakeTransport()
    service, ep = make_service(lambda r, ms: fake)
    a = raw_client(ep, name="A", resource="USB0::A", share=True)
    _query(a, "*IDN?")                                    # opens USB: owned resource is USB0::A
    assert service.status()["resource"] == "USB0::A"
    b = connect(ep)
    reply, _ = call(b, hello_header(ep, name="B", resource="USB0::B"))
    assert reply["ok"] is False and reply["error"] == "ScopeNotFound"
    assert "USB0::A" in reply["message"] and "USB0::B" in reply["message"]
    b.close()
    c = raw_client(ep, name="C", resource="USB0::A", kind="gui")   # same resource is fine
    c.close()
    a.close()


def test_usb_closed_when_last_client_leaves(make_service):
    fake = FakeTransport()
    calls = []

    def factory(resource, ms):
        calls.append((resource, ms))
        fake.closed = False
        return fake

    service, ep = make_service(factory)
    assert service.status()["usb"] == "closed"
    a = raw_client(ep, name="A", timeout_ms=2500)
    _query(a, "*IDN?")
    assert service.status()["usb"] == "open" and calls == [(None, 2500)]
    a.close()
    wait_until(lambda: service.status()["usb"] == "closed")
    assert fake.closed is True
    b = raw_client(ep, name="B")
    _query(b, "*IDN?")
    assert len(calls) == 2 and fake.closed is False
    b.close()


def test_usb_io_error_then_reconnect(make_service):
    class Unplugged(FakeTransport):
        def query(self, cmd):
            raise DsoError("USB I/O error: unplugged")

    transports = [Unplugged(), FakeTransport()]
    service, ep = make_service(lambda r, ms: transports.pop(0))
    a = raw_client(ep, name="A")
    reply, _ = call(a, {"op": "query", "cmd": "*IDN?"})
    assert reply["ok"] is False and reply["message"] == "USB I/O error: unplugged"
    assert service.status()["usb"] == "error"
    g = raw_client(ep, name="G", kind="gui")                # still accepting
    g.close()
    assert "DSO2D15" in _query(a, "*IDN?")
    assert service.status()["usb"] == "open" and transports == []
    a.close()


def test_open_failure_reported(make_service):
    from metrideck.errors import ScopeNotFound

    def factory(resource, ms):
        raise ScopeNotFound("no scope")

    service, ep = make_service(factory)
    a = raw_client(ep, name="A")
    reply, _ = call(a, {"op": "query", "cmd": "*IDN?"})
    assert reply["ok"] is False and reply["error"] == "ScopeNotFound"
    assert service.status()["usb"] == "error"
    a.close()


def test_idle_shutdown(make_service, tmp_path):
    service, ep = make_service(lambda r, ms: FakeTransport(), idle_s=0.2)
    assert read_endpoint(tmp_path) == ep
    a = raw_client(ep, name="A")
    a.close()
    t = _bg(service.wait)
    t.join(2)
    assert not t.is_alive()
    assert read_endpoint(tmp_path) is None


def test_status_lists_holder_waiting_and_clients(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A", pid=11)
    g = raw_client(ep, name="G", pid=33, kind="gui")
    assert call(a, {"op": "activity", "text": "capture 37 %"})[0]["ok"]
    b = connect(ep)
    tb = _bg(lambda: call(b, hello_header(ep, name="B", pid=22)))
    wait_until(lambda: len(service.status()["waiting"]) == 1)
    reply, _ = call(g, {"op": "status"})
    st = reply["status"]
    assert st["usb"] == "closed" and st["resource"] is None
    h = st["holder"]
    assert (h["name"], h["pid"], h["activity"]) == ("A", 11, "capture 37 %")
    assert isinstance(h["since"], float)
    assert [w["name"] for w in st["waiting"]] == ["B"]
    assert sorted(c["name"] for c in st["clients"]) == ["A", "B", "G"]
    a.close()
    tb.join(2)
    st = service.status()
    assert st["holder"]["name"] == "B" and st["holder"]["activity"] is None
    assert sorted(c["name"] for c in st["clients"]) == ["B", "G"]
    b.close()
    g.close()


def test_queued_client_closing_leaves_queue(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    b = connect(ep)
    waits = []
    def b_hello():
        try:
            call(b, hello_header(ep, name="B"), b"", waits)
        except OSError:          # the test closes b's socket under it
            pass

    tb = _bg(b_hello)
    wait_until(lambda: len(waits) == 1)
    b.shutdown(2)
    b.close()
    wait_until(lambda: service.status()["waiting"] == [])
    tb.join(2)
    a.close()
    wait_until(lambda: service.status()["holder"] is None)
    wait_until(lambda: service.status()["clients"] == [])


class Gated(FakeTransport):
    """read_raw/query block on `gate` while `armed`; `entered` is set when one does."""

    def __init__(self):
        super().__init__()
        self.armed = False
        self.gate, self.entered = threading.Event(), threading.Event()

    def _block(self):
        if self.armed:
            self.entered.set()
            assert self.gate.wait(2)

    def read_raw(self):
        self._block()
        return super().read_raw()

    def query(self, cmd):
        self._block()
        return super().query(cmd)


class TimesOutOnce(FakeTransport):
    armed = False

    def read_raw(self):
        if self.armed:
            self.armed = False
            raise ScopeTimeout("scope did not answer within 3000 ms")
        return super().read_raw()


def test_lifetime_release_below_hello_lock_is_noop(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    assert call(a, {"op": "acquire", "wait_s": None})[0]["ok"]     # re-entrant
    assert call(a, {"op": "release"})[0]["ok"]
    assert call(a, {"op": "release"})[0]["ok"]                      # below the hello lock: no-op
    assert call(a, {"op": "release"})[0]["ok"]
    assert service.status()["holder"]["name"] == "A"
    assert "DSO2D15" in _query(a, "*IDN?")
    a.close()


def test_resource_checked_per_op(make_service):
    fake = FakeTransport()
    service, ep = make_service(lambda r, ms: fake)
    a = raw_client(ep, name="A", resource="USB0::A", share=True)
    b = raw_client(ep, name="B", resource="USB0::B", share=True)
    _query(b, "*IDN?")                                    # B opens USB: owned is USB0::B
    reply, _ = call(a, {"op": "query", "cmd": "*IDN?"})
    assert reply["ok"] is False and reply["error"] == "ScopeNotFound"
    assert reply["message"] == "the service owns USB0::B, not USB0::A"
    assert service.status()["holder"] is None             # A's implicit lock was released
    a.close()
    b.close()


def test_bye_ends_lock_normally_keeps_depth_but_drains(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    assert call(a, {"op": "write", "cmd": ":ACQuire:POINts 400000"})[0]["ok"]
    for _ in range(3):
        _packet(a)
    assert call(a, {"op": "bye"})[0]["ok"]
    with pytest.raises(ConnectionError):
        recv_msg(a)                                       # the service closed the connection
    a.close()
    b = raw_client(ep, name="B")
    assert _query(b, ":ACQuire:POINts?") == "400000"      # clean end: the depth A set stays
    assert _transfer(b) == 400000 and fake.jammed is False   # but the half-read transfer was drained
    b.close()


def test_waiting_during_handover_and_close_leaves_queue(make_service):
    fake = Gated()
    service, ep = make_service(lambda r, ms: fake)
    a = raw_client(ep, name="A")
    assert call(a, {"op": "write", "cmd": "*IDN?"})[0]["ok"]
    fake.armed = True
    a.close()                                             # recovery blocks in read_raw: handover
    assert fake.entered.wait(2)
    b = connect(ep)
    waits = []

    def b_hello():
        try:
            call(b, hello_header(ep, name="B"), b"", waits)
        except OSError:
            pass

    tb = _bg(b_hello)
    wait_until(lambda: waits == [None])
    b.shutdown(2)
    b.close()
    wait_until(lambda: service.status()["waiting"] == [])
    fake.armed = False
    fake.gate.set()
    tb.join(2)
    wait_until(lambda: service.status()["holder"] is None and service.status()["clients"] == [])


def test_queued_client_sending_data_then_closing_leaves_queue(fake_service):
    from metrideck.service.protocol import send_msg
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    b = connect(ep)
    waits = []

    def b_hello():
        try:
            call(b, hello_header(ep, name="B"), b"", waits)
        except OSError:
            pass

    tb = _bg(b_hello)
    wait_until(lambda: len(waits) == 1)
    send_msg(b, {"op": "status"})                         # data while queued: keep watching
    wait_until(lambda: len(service.status()["waiting"]) == 1)
    b.shutdown(2)
    b.close()
    wait_until(lambda: service.status()["waiting"] == [])
    tb.join(2)
    a.close()


def test_implicit_lock_released_after_timeout(make_service):
    fake = TimesOutOnce()
    service, ep = make_service(lambda r, ms: fake)
    s = raw_client(ep, name="S", share=True)
    assert call(s, {"op": "write", "cmd": "*IDN?"})[0]["ok"]
    assert service.status()["holder"]["name"] == "S"
    fake.armed = True
    reply, _ = call(s, {"op": "read_raw"})
    assert reply["ok"] is False and reply["error"] == "ScopeTimeout"
    assert service.status()["holder"] is None
    waits = []
    c = connect(ep)
    reply, _ = call(c, hello_header(ep, name="C"), b"", waits)
    assert reply["ok"] and waits == []                    # granted at once
    assert float(_query(c, ":TIMebase:SCALe?")) == fake.state["TIM:SCAL"]   # IDN reply was discarded
    c.close()
    s.close()


def test_hello_not_blocked_by_usb_op(make_service):
    fake = Gated()
    service, ep = make_service(lambda r, ms: fake)
    s = raw_client(ep, name="S", share=True)
    fake.armed = True
    t = _bg(lambda: call(s, {"op": "query", "cmd": "*IDN?"}))
    assert fake.entered.wait(2)                           # S's query holds the USB mutex
    g = connect(ep)
    g.settimeout(1.0)
    try:
        reply, _ = call(g, hello_header(ep, name="G", kind="gui", resource="USB0::X"))
        assert reply["ok"]
    finally:
        fake.armed = False
        fake.gate.set()
        t.join(2)
        g.close()
        s.close()


def test_silent_connection_closed_after_hello_timeout(make_service):
    service, ep = make_service(lambda r, ms: FakeTransport(), hello_timeout_s=0.2)
    s = connect(ep)
    s.settimeout(2)
    with pytest.raises(ConnectionError):
        recv_msg(s)
    s.close()


def test_stop_closes_connection_before_hello(make_service):
    service, ep = make_service(lambda r, ms: FakeTransport())
    s = connect(ep)
    s.settimeout(2)
    wait_until(lambda: service._pending_count() == 1)
    service.stop()
    with pytest.raises(ConnectionError):
        recv_msg(s)
    s.close()


def test_stop_survives_a_locked_endpoint_file(fake_service, tmp_path, caplog, monkeypatch):
    """Another process holding service.json open must not stop stop() from finishing (WinError 32)."""
    import logging
    import os
    import threading
    from pathlib import Path

    service, fake, ep = fake_service
    target = tmp_path / "service.json"
    if os.name != "nt":
        # POSIX permits unlinking an open file; simulate WinError 32 to exercise the same retry-and-warn path.
        real_unlink = Path.unlink

        def locked_unlink(self, *args, **kwargs):
            if self == target:
                raise PermissionError("service.json is held open by another process")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", locked_unlink)

    done = threading.Thread(target=service.stop, daemon=True)
    with open(target, "rb"), caplog.at_level(logging.WARNING, logger="metrideck.service"):
        done.start()
        done.join(10)
        assert not done.is_alive()
        assert service.wait(5)
    assert service.is_stopped()
    assert any("service.json" in r.getMessage() for r in caplog.records)


def test_change_listeners_are_independent(fake_service):
    service, fake, ep = fake_service
    a, b = [], []
    remove_a = service.add_change_listener(lambda: a.append(1))
    service.add_change_listener(lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    service.add_change_listener(lambda: b.append(1))
    service._changed()
    assert a and b
    remove_a()
    a.clear()
    service._changed()
    assert not a and b


def test_failed_waiting_notice_drops_the_client(monkeypatch, fake_service):
    """A failing "waiting" notice must not leave a ghost waiter: it would be handed the scope for ever."""
    from metrideck.service import server as server_mod

    service, fake, ep = fake_service
    a = raw_client(ep, name="A")                    # holds the scope
    orig_send = server_mod._Conn.send

    def send(self, header, payload=b""):
        if "waiting" in header:                     # the peer is gone: EPIPE/ECONNRESET
            raise ConnectionResetError("peer gone")
        return orig_send(self, header, payload)

    monkeypatch.setattr(server_mod._Conn, "send", send)
    b = connect(ep)
    reply, _ = call(b, hello_header(ep, name="B"))
    assert reply["ok"] is False                     # the queued client is dropped, not left in the queue
    wait_until(lambda: service.status()["waiting"] == [])
    a.close()
    wait_until(lambda: service.status()["holder"] is None)
    assert service.status()["holder"] is None       # the scope was not handed to the ghost
    b.close()


def test_stop_cancels_the_queue_instead_of_granting_the_scope(fake_service):
    """While the service stops, a queued client must be woken, not handed the scope (it would open USB
    after the service closed it)."""
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")                    # holds the scope
    b = connect(ep)
    done = threading.Event()
    holders = []
    service.add_change_listener(lambda: holders.append(service._broker.holder))

    def b_hello():
        try:
            call(b, hello_header(ep, name="B"))
        except OSError:                             # the service closed the connection
            pass
        finally:
            done.set()

    tb = _bg(b_hello)
    wait_until(lambda: len(service.status()["waiting"]) == 1)
    service.stop()
    assert done.wait(3)                             # the queued client is woken, not left hanging
    tb.join(2)
    assert service.status()["waiting"] == []
    assert service.status()["holder"] is None        # the scope was not handed to the queued client
    assert all(h is None or h.name != "B" for h in holders), "the queued client was handed the scope"


def test_stale_idle_timer_does_not_stop_the_service(make_service):
    """A timer that was already running when its deadline passed must not stop a live service."""
    service, ep = make_service(lambda r, ms: FakeTransport(), idle_s=60)
    with service._state:
        stale = service._idle                       # the timer armed when the service started
    a = raw_client(ep, name="A")
    a.close()
    wait_until(lambda: service._idle is not stale)  # a new timer is armed for the next idle period
    service._idle_fire(stale)                       # the old timer fires late
    assert not service.is_stopped()
    wait_until(lambda: service.status()["clients"] == [])   # the service is still serving


def test_bye_reply_precedes_the_recovery(make_service):
    """The bye reply goes out before the service drains an abandoned transfer: the client's socket
    timeout is 30 s, the drain of a 4 M point transfer takes minutes."""
    fake = Gated()
    service, ep = make_service(lambda r, ms: fake)
    a = raw_client(ep, name="A")
    assert call(a, {"op": "write", "cmd": ":ACQuire:POINts 400000"})[0]["ok"]
    for _ in range(3):
        _packet(a)
    fake.armed = True                              # the recovery blocks in the drain
    t0 = time.monotonic()
    reply, _ = call(a, {"op": "bye"})
    assert reply["ok"]
    assert time.monotonic() - t0 < 1.0              # the reply did not wait for the drain
    assert fake.entered.wait(2)                    # the drain runs in the background
    fake.armed = False
    fake.gate.set()
    a.close()


def test_malformed_op_is_rejected_without_closing_the_connection(fake_service):
    """A JSON list as the op must not raise out of the dict lookup and kill the connection thread."""
    service, fake, ep = fake_service
    s = raw_client(ep, name="A")
    reply, _ = call(s, {"op": ["x"]})
    assert reply["ok"] is False and "unknown op" in reply["message"]
    assert "DSO2D15" in _query(s, "*IDN?")         # the connection is still open
    s.close()


def test_bad_token_is_rejected_before_the_payload_is_kept(fake_service):
    """The handshake checks the token first: an unauthenticated peer cannot make the service keep a
    buffer of the announced size (the payload is drained in small chunks)."""
    import json
    import struct

    service, fake, ep = fake_service
    s = connect(ep)
    head = json.dumps({"op": "hello", "token": "nope"}).encode()
    s.sendall(struct.pack(">II", len(head), 4096) + head + b"x" * 4096)
    reply, _ = recv_msg(s)
    assert reply["ok"] is False and reply["message"] == "bad service token"
    s.close()


def test_oversize_payload_is_rejected_before_it_is_allocated(fake_service):
    from metrideck.service import protocol

    service, fake, ep = fake_service
    s = connect(ep)
    s.sendall(struct.pack(">II", 2, protocol.MAX_PAYLOAD + 1) + b"{}")
    s.settimeout(5)
    with pytest.raises(ConnectionError):
        recv_msg(s)
    s.close()
