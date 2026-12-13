"""Status events, release requests and override."""
from __future__ import annotations

import queue

import pytest

from freescope.errors import DsoError, Preempted
from freescope.scope import Scope
from freescope.service.client import RemoteTransport

from .conftest import call, connect, raw_client
from .test_server import _packet, _query


@pytest.fixture
def clients(fake_service):
    """connect(**kw) -> RemoteTransport; all closed at teardown."""
    _, fake, ep = fake_service
    made: list[RemoteTransport] = []

    def make(**kw):
        kw.setdefault("name", "t")
        rt = RemoteTransport.connect(ep, **kw)
        made.append(rt)
        return rt

    yield make, fake, ep
    for rt in made:
        rt.close()


def _events():
    q: queue.Queue = queue.Queue()
    return q, q.put


def _until(q: queue.Queue, pred, timeout: float = 2.0) -> dict:
    """Next event satisfying pred (earlier ones are skipped); bounded wait."""
    while True:
        ev = q.get(timeout=timeout)
        if pred(ev):
            return ev


def _holder_name(ev):
    h = ev.get("status", {}).get("holder")
    return None if h is None else h["name"]


def test_status_events_follow_holder_changes(clients):
    make, _, _ = clients
    g = make(name="G", kind="gui")
    q, fn = _events()
    unsub = g.subscribe(fn)
    first = q.get(timeout=2)
    assert first["event"] == "status" and first["status"]["holder"] is None
    a = make(name="A")
    _until(q, lambda e: e.get("event") == "status" and _holder_name(e) == "A")
    a.close()
    _until(q, lambda e: e.get("event") == "status" and _holder_name(e) is None)
    unsub()


def test_subscriber_is_not_a_client(fake_service):
    service, _, ep = fake_service
    rt = RemoteTransport.connect(ep, name="G", kind="gui")
    unsub = rt.subscribe(lambda e: None)
    assert [c["name"] for c in rt.status()["clients"]] == ["G"]
    unsub()
    rt.close()


def test_subscribe_bad_token_and_unknown_client(fake_service):
    from freescope.service.endpoint import Endpoint
    _, _, ep = fake_service
    s = connect(ep)
    reply, _ = call(s, {"op": "subscribe", "token": "nope", "client_id": None})
    assert not reply["ok"]
    s.close()
    s = connect(ep)
    reply, _ = call(s, {"op": "subscribe", "token": ep.token, "client_id": 9999})
    assert not reply["ok"]
    s.close()
    bad = Endpoint(port=ep.port, token="nope", pid=ep.pid)
    rt = RemoteTransport(connect(bad), 3000, None)
    rt._ep = bad
    with pytest.raises(DsoError):
        rt.subscribe(lambda e: None)
    rt.close()


def test_ask_release_delivered_to_handler(clients):
    make, _, _ = clients
    a = make(name="A", share=True)
    got: queue.Queue = queue.Queue()
    g = make(name="G", kind="gui")
    assert g.ask_release() is False                 # nobody holds
    a.query("*IDN?")
    with a.hold():
        assert g.ask_release() is False             # holder has no handler
        a.on_release_request(got.put)
        assert g.ask_release() is True
        req = got.get(timeout=2)
        assert req["name"] == "G" and req["kind"] == "gui"
        assert a.ask_release() is False             # the holder itself


def _slow_registration(monkeypatch, delay=0.3):
    """The hub takes `delay` seconds to register a subscriber (a loaded machine), so a subscribe that is
    acknowledged before it registers is caught every time."""
    import time
    from freescope.service.events import EventHub
    real = EventHub.add

    def slow(self, sub):
        time.sleep(delay)
        return real(self, sub)
    monkeypatch.setattr(EventHub, "add", slow)


def test_release_request_right_after_subscribe_is_delivered(clients, monkeypatch):
    """The subscribe OK means "registered": one request sent the moment `on_release_request` returns reaches
    the holder, and is reported delivered (no retry)."""
    make, _, _ = clients
    a = make(name="A", share=True)
    got: queue.Queue = queue.Queue()
    g = make(name="G", kind="gui")
    a.query("*IDN?")
    with a.hold():
        _slow_registration(monkeypatch)
        a.on_release_request(got.put)
        assert g.ask_release() is True                  # ONE request, straight after the subscription
        assert got.get(timeout=2)["name"] == "G"


def test_subscribe_ok_is_the_first_message_on_the_wire(fake_service, monkeypatch):
    """Registering before the OK must not let an event overtake it: the OK comes first, then the queued status."""
    _, _, ep = fake_service
    _slow_registration(monkeypatch, 0.1)
    s = connect(ep)
    try:
        s.settimeout(3)
        from freescope.service.protocol import recv_msg, send_msg
        send_msg(s, {"op": "subscribe", "token": ep.token, "client_id": None})
        first, _ = recv_msg(s)
        second, _ = recv_msg(s)
        assert first.get("ok") is True and "event" not in first
        assert second.get("event") == "status"
    finally:
        s.close()


def test_subscriber_is_unregistered_when_its_ok_cannot_be_sent(fake_service, monkeypatch):
    import socket
    import threading
    from freescope.service.server import _Conn
    service, _, ep = fake_service

    def broken(self, header, payload=b""):
        raise OSError("peer gone")
    monkeypatch.setattr(_Conn, "send", broken)
    a, b = socket.socketpair()
    try:
        t = threading.Thread(target=service._serve_subscriber,
                             args=(_Conn(a), {"op": "subscribe", "token": ep.token, "client_id": None}),
                             daemon=True)
        t.start()
        t.join(3)
        assert not t.is_alive()
        assert service._hub._subs == []                   # registered, then removed again
    finally:
        b.close()


def test_subscriber_is_unregistered_when_its_thread_cannot_start(fake_service, monkeypatch):
    """M1: a sender thread that fails to start must not leave the subscriber registered in the hub."""
    import socket
    import threading
    from freescope.service.events import Subscriber
    from freescope.service.server import _Conn
    service, _, ep = fake_service

    def broken_start(self):
        raise RuntimeError("cannot start thread")
    monkeypatch.setattr(Subscriber, "start", broken_start)
    a, b = socket.socketpair()

    def serve():
        try:
            service._serve_subscriber(_Conn(a), {"op": "subscribe", "token": ep.token, "client_id": None})
        except RuntimeError:
            pass                            # the injected failure propagates; the hub must be clean

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    t.join(3)
    try:
        assert not t.is_alive()
        assert service._hub._subs == []                   # registered, then removed again
    finally:
        b.close()


def test_scope_on_release_request(clients, fake_service):
    make, fake, _ = clients
    rt = make(name="A")
    assert Scope(rt).on_release_request(lambda p: None) is True
    assert Scope(fake).on_release_request(lambda p: None) is False


def test_callback_exception_does_not_stop_stream(clients):
    make, _, _ = clients
    g = make(name="G", kind="gui")
    seen: queue.Queue = queue.Queue()

    def fn(ev):
        seen.put(ev)
        raise RuntimeError("boom")

    unsub = g.subscribe(fn)
    seen.get(timeout=2)
    make(name="A")
    _until(seen, lambda e: _holder_name(e) == "A")
    unsub()


def test_override_preempts_permanently(clients):
    make, _, _ = clients
    a = make(name="A")
    g = make(name="G", kind="gui")
    q, fn = _events()
    g.subscribe(fn)
    assert a.query("*IDN?")
    revoked = g.override()
    assert revoked["name"] == "A" and revoked["id"] == a.client_id
    for _ in range(2):
        with pytest.raises(Preempted, match=r"pre-empted by G \(PID \d+\)"):
            a.query(":ACQuire:POINts?")
    assert g.query(":ACQuire:POINts?") == "4000"
    ev = _until(q, lambda e: e.get("event") == "preempted")
    assert ev["target"] == a.client_id and ev["by"]["name"] == "G"


def test_preempted_event_reaches_the_revoked_clients_subscription(clients):
    make, _, _ = clients
    a = make(name="A")
    got: queue.Queue = queue.Queue()
    a.subscribe(got.put)
    g = make(name="G", kind="gui")
    g.override()
    ev = _until(got, lambda e: e.get("event") == "preempted")
    assert ev["target"] == a.client_id


def test_override_with_no_holder(clients):
    make, _, _ = clients
    g = make(name="G", kind="gui")
    assert g.override() is None


def test_override_during_deep_transfer_drains_first(fake_service):
    service, fake, ep = fake_service
    a = raw_client(ep, name="A")
    assert call(a, {"op": "write", "cmd": ":ACQuire:POINts 400000"})[0]["ok"]
    for _ in range(3):
        _packet(a)
    g = RemoteTransport.connect(ep, name="G", kind="gui")
    try:
        assert g.override()["name"] == "A"
        assert g.query(":ACQuire:POINts?") == "4000"
        assert fake.jammed is False
    finally:
        g.close()
        a.close()


def test_only_gui_may_override(clients):
    make, _, _ = clients
    a = make(name="A")
    b = make(name="B", share=True)
    with pytest.raises(DsoError, match="only FreeScope can override"):
        b.override()
    assert a.query("*IDN?")                          # A is untouched


def test_override_hands_the_scope_to_the_overrider(fake_service):
    import threading
    service, _, ep = fake_service
    a = RemoteTransport.connect(ep, name="A")
    g = RemoteTransport.connect(ep, name="G", kind="gui")
    got = {}
    done = threading.Event()

    def queued_b():
        b = RemoteTransport.connect(ep, name="B")        # lifetime: queues for the scope
        got["b"] = b
        done.set()

    t = threading.Thread(target=queued_b, daemon=True)
    try:
        t.start()
        from .conftest import wait_until
        wait_until(lambda: [w["name"] for w in service.status()["waiting"]] == ["B"])
        assert g.override()["name"] == "A"
        assert service.status()["holder"]["name"] == "G"      # held when the reply arrives
        assert not done.is_set()
        g.release()
        assert done.wait(2)
        assert service.status()["holder"]["name"] == "B"
    finally:
        t.join(2)
        g.close()
        a.close()
        if "b" in got:
            got["b"].close()


def test_late_subscriber_after_stop_is_closed(fake_service):
    import socket
    import threading
    from freescope.service.protocol import recv_msg
    from freescope.service.server import _Conn
    service, _, ep = fake_service
    service.stop()
    a, b = socket.socketpair()
    b.settimeout(2)
    t = threading.Thread(target=service._serve_subscriber,
                         args=(_Conn(a), {"op": "subscribe", "token": ep.token, "client_id": None}),
                         daemon=True)
    t.start()
    t.join(2)
    assert not t.is_alive()
    with pytest.raises((ConnectionError, OSError)):          # the service closed its end: no OK for a stopped hub
        while True:
            recv_msg(b)
    b.close()


def test_garbage_after_subscribe_ends_quietly(fake_service, monkeypatch):
    import struct
    import threading
    from .conftest import wait_until
    service, _, ep = fake_service
    errors = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))
    s = connect(ep)
    reply, _ = call(s, {"op": "subscribe", "token": ep.token, "client_id": None})
    assert reply["ok"]
    s.sendall(struct.pack(">II", 5, 0) + b"\xff\xfe\xff\xfe\xff")
    wait_until(lambda: not any(t.is_alive() and t.name == "scope-service-conn" for t in service._threads))
    assert errors == []
    s.close()


def test_closed_event_when_service_stops_not_on_unsubscribe(fake_service):
    service, _, ep = fake_service
    g = RemoteTransport.connect(ep, name="G", kind="gui")
    q, fn = _events()
    g.subscribe(fn)
    q2, fn2 = _events()
    g.subscribe(fn2)()                                       # unsubscribed at once
    assert q.get(timeout=2)["event"] == "status"
    service.stop()
    assert _until(q, lambda e: e.get("event") == "closed") == {"event": "closed"}
    g.close()
    assert [e for e in list(q2.queue) if e.get("event") == "closed"] == []
    assert q.empty()
