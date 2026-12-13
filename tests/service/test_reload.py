"""`reload_instruments`: the running service takes the registry as it is now.

A removed or re-pointed meter's slot is retired: its holder finishes, nobody else is served, and only once its
port has been closed is anything created with the same id or on the same port. The registry is a real file; the
meters are those of test_slots.py, one on each COM port. Concurrency is staged with `threading.Event` gates,
and every wait is bounded."""
from __future__ import annotations

import dataclasses
import functools
import json
import logging
import threading

import pytest

from metrideck.errors import DsoError
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import add_instrument, load_instruments, remove_instrument
from metrideck.service import server
from metrideck.service.broker import Broker, ClientInfo
from metrideck.service.protocol import send_msg

from . import test_slots
from .conftest import call, connect, hello_header, raw_client, wait_until
from .test_slots import Bench, Bg, err, exchange, fcall, frames, holder_name, names, ok

no_link_pauses = test_slots.no_link_pauses          # autouse here too

REMOVED = "instrument 'fluke123' was removed"
NOTHING = {"ok": True, "added": [], "removed": [], "replaced": []}
STOPPING = "the MetriDeck service is stopping"


class PortBench(Bench):
    """One meter on each COM port (a replacement slot finds the meter on its own port)."""

    def __init__(self, *com_ports):
        super().__init__()
        self.ports = {name: test_slots.MeterPort() for name in com_ports}
        self.asked: list[tuple[str, str]] = []          # (id, port) of every open

    def open(self, config):
        self.asked.append((config.id, config.port))
        return super().open(dataclasses.replace(config, id=config.port))


class Rig:
    def __init__(self, make_service, path):
        self.path = path
        self.bench = PortBench("COM6", "COM7", "COM8")
        self.com6, self.com7, self.com8 = (self.bench.ports[p] for p in ("COM6", "COM7", "COM8"))
        self.sockets = []
        self.make_service = make_service

    def start(self):
        self.load = functools.partial(load_instruments, self.path, strict=True)
        self.service, self.ep = self.make_service(
            lambda resource, ms: FakeTransport(), instruments=self.load(), open_fluke_link=self.bench.open,
            load_registry=lambda: self.load(),          # looked up each time: a test may gate it
            registry_path=self.path)
        return self

    def add(self, port, ident="fluke123"):
        add_instrument("fluke123", port, id=ident, path=self.path)

    def remove(self, ident="fluke123"):
        remove_instrument(ident, path=self.path)

    def repoint(self, port, ident="fluke123"):
        self.remove(ident)
        self.add(port, ident)

    def client(self, name="F", *, kind="client", share=True, instrument="fluke123", **kw):
        s = raw_client(self.ep, name=name, kind=kind, share=share, protocol=2, instrument=instrument, **kw)
        s.settimeout(20)
        self.sockets.append(s)
        return s

    def hello(self, name="N", *, instrument="fluke123", share=True, waits=None):
        """A hello that may be refused or queued: its reply."""
        s = connect(self.ep)
        s.settimeout(20)
        self.sockets.append(s)
        header = hello_header(self.ep, name=name, share=share, protocol=2, instrument=instrument)
        return call(s, header, waits=waits)[0]

    def reload(self) -> dict:
        """`reload_instruments`, from a protocol-2 client of the Hantek. It must answer promptly."""
        s = raw_client(self.ep, name="reloader", share=True, protocol=2)
        try:
            return ok(Bg(lambda: call(s, {"op": "reload_instruments"})).get(5))[0]
        finally:
            ok(call(s, {"op": "bye"}))
            s.close()

    def status(self) -> dict:
        return self.service.status_v2()

    def instruments(self) -> dict:
        """{id: port} of the meters the service shows."""
        return {ident: entry["port"] for ident, entry in self.status()["instruments"].items()
                if ident != "hantek"}

    def meter(self, ident="fluke123") -> dict:
        return self.status()["instruments"][ident]


@pytest.fixture
def make_rig(make_service, tmp_path):
    made = []

    def make(*instruments):
        rig = Rig(make_service, tmp_path / "instruments.json")
        for ident, port in instruments or (("fluke123", "COM6"),):
            rig.add(port, ident)
        made.append(rig)
        return rig.start()

    yield make
    for rig in made:
        for port in rig.bench.ports.values():          # never leave a gate shut under the service's stop()
            port.gated = None
            port.gate.set()
        for s in rig.sockets:
            s.close()


def assert_closed_at_1200(port):
    assert port.is_open is False and port.meter_baud == 1200 and not port.busy and not port._output


def record_new_slots(rig, monkeypatch, watched):
    """Each slot the service creates from now on, with what the `watched` port was like at that moment."""
    made = []
    real = rig.service._new_slot

    def new_slot(config, *args):
        made.append((config.id, config.port, watched.is_open, watched.meter_baud))
        return real(config, *args)

    monkeypatch.setattr(rig.service, "_new_slot", new_slot)
    return made


# ---- the plain changes ----------------------------------------------------------------------------

def test_reload_adds_slot(make_rig):
    rig = make_rig()
    a = rig.client("A")
    ok(exchange(a, "IS"))
    slot = rig.service._slots["fluke123"]
    assert rig.reload() == NOTHING
    rig.add("COM7", "fluke123-2")
    assert rig.reload() == {**NOTHING, "added": ["fluke123-2"]}
    assert rig.instruments() == {"fluke123": "COM6", "fluke123-2": "COM7"}
    assert rig.com7.opens == 0                               # no port is opened before the first op
    b = rig.client("B", instrument="fluke123-2")
    ok(exchange(b, "IS"))
    assert rig.com7.opens == 1
    assert rig.service._slots["fluke123"] is slot            # the unchanged one was left alone
    ok(exchange(a, "IS"))
    assert rig.com6.opens == 1 and rig.com6.is_open
    assert rig.reload() == NOTHING


def test_reload_op_needs_protocol_2(make_rig):
    rig = make_rig()
    rig.add("COM7", "fluke123-2")
    s = raw_client(rig.ep, name="old", share=True)
    rig.sockets.append(s)
    assert "protocol 2" in err(call(s, {"op": "reload_instruments"}))
    assert rig.instruments() == {"fluke123": "COM6"}


def test_reload_from_a_meter_connection(make_rig):
    rig = make_rig()
    a = rig.client("A")
    rig.add("COM7", "fluke123-2")
    assert ok(call(a, {"op": "reload_instruments"}))[0] == {**NOTHING, "added": ["fluke123-2"]}


def test_reload_without_a_registry_changes_nothing(make_service):
    """The simulated (`--fake`) service's instruments never change."""
    bench = PortBench("COM6")
    from metrideck.instruments.registry import InstrumentConfig
    meter = InstrumentConfig("fluke123", "fluke123", "COM6")
    service, ep = make_service(lambda r, ms: FakeTransport(), instruments=[meter], open_fluke_link=bench.open)
    s = raw_client(ep, share=True, protocol=2)
    assert ok(call(s, {"op": "reload_instruments"}))[0] == NOTHING
    assert list(service.status_v2()["instruments"]) == ["hantek", "fluke123"]
    assert not service._slots["fluke123"].retiring
    s.close()


@pytest.mark.parametrize("content", [b"{garbage", b'{"format": 1, "instruments": [{"id": "x"}]}'])
def test_reload_of_a_bad_registry_changes_nothing(make_rig, content):
    """A file that cannot be read in full says nothing about what was removed."""
    rig = make_rig()
    a = rig.client("A")
    ok(exchange(a, "IS"))
    rig.path.write_bytes(content)
    s = raw_client(rig.ep, share=True, protocol=2)
    rig.sockets.append(s)
    message = err(call(s, {"op": "reload_instruments"}))
    assert "not reloaded" in message and "instruments.json" in message
    assert rig.instruments() == {"fluke123": "COM6"} and rig.meter()["retiring"] is False
    ok(exchange(a, "IS"))


def test_reload_removes_a_free_open_slot_at_once(make_rig):
    rig = make_rig()
    a = rig.client("A")
    ok(exchange(a, "IS"))
    assert rig.com6.is_open and rig.com6.meter_baud == 19200
    rig.remove()
    assert rig.reload() == {**NOTHING, "removed": ["fluke123"]}
    assert rig.instruments() == {}                           # by the reply, not after the 30 s idle close
    assert_closed_at_1200(rig.com6)
    assert err(exchange(a, "IS")) == REMOVED                 # a client connected before is told
    assert err(call(a, {"op": "acquire"})) == REMOVED
    assert rig.com6.opens == 1
    assert rig.hello()["message"] == "no instrument named 'fluke123' (configured: hantek)"


# ---- free slots: settled by the time of the reply ------------------------------------------------

def test_reload_answers_once_a_never_opened_slot_is_replaced(make_rig, monkeypatch):
    rig = make_rig()
    go = threading.Event()
    real = rig.service._finish_retiring

    def held_back(slot):                                     # a never-opened slot has no port to stall
        assert go.wait(20)
        real(slot)

    monkeypatch.setattr(rig.service, "_finish_retiring", held_back)
    rig.repoint("COM7")
    try:
        reply = Bg(rig.reload)
        assert reply.still_running()
    finally:
        go.set()
    assert reply.get(5) == {**NOTHING, "replaced": ["fluke123"]}
    assert rig.instruments() == {"fluke123": "COM7"} and rig.meter()["retiring"] is False
    assert rig.com6.opens == 0 and rig.com7.opens == 0
    assert rig.hello()["ok"] is True


def test_hello_for_a_replaced_id_works_right_after_the_reply(make_rig):
    rig = make_rig()
    a = rig.client("A")
    ok(exchange(a, "IS"))                                    # open, and nobody holds it
    rig.repoint("COM7")
    rig.com6.arm("PC 1200")                                  # closing the old port stops half way
    reply = Bg(rig.reload)
    assert rig.com6.entered.wait(10)
    assert reply.still_running()
    # neither the reload lock nor `_state` is held while the port closes
    assert Bg(rig.status).get(2)["instruments"]["fluke123"]["retiring"] is True
    assert Bg(rig.service.reload_instruments).get(2) == {"added": [], "removed": [], "replaced": []}
    rig.com6.gate.set()
    assert reply.get(5) == {**NOTHING, "replaced": ["fluke123"]}

    answer = rig.hello()                                     # at once: no polling
    assert answer["ok"] is True, answer
    assert_closed_at_1200(rig.com6)
    assert rig.instruments() == {"fluke123": "COM7"} and rig.meter()["retiring"] is False
    b = rig.client("B")
    ok(exchange(b, "IS"))
    assert rig.bench.asked == [("fluke123", "COM6"), ("fluke123", "COM7")]


def test_reload_waits_for_an_idle_close_in_progress(make_rig):
    """The service's own reservation, held while it closes an idle port, is no client's hold."""
    rig = make_rig()
    a = rig.client("A")
    ok(exchange(a, "IS"))
    rig.com6.arm("PC 1200")
    closing = Bg(rig.service._slots["fluke123"].idle_close)
    assert rig.com6.entered.wait(10)
    rig.remove()
    reply = Bg(rig.reload)
    assert reply.still_running()
    rig.com6.gate.set()
    assert reply.get(5) == {**NOTHING, "removed": ["fluke123"]}
    assert rig.instruments() == {}
    assert_closed_at_1200(rig.com6)
    assert closing.get(5) is True


def test_reload_answers_although_a_close_is_stuck(make_rig, monkeypatch, caplog):
    rig = make_rig()
    a = rig.client("A")
    ok(exchange(a, "IS"))
    monkeypatch.setattr(server, "_CLOSE_WAIT_S", 0.2)
    rig.repoint("COM7")
    rig.com6.arm("PC 1200")                                  # never gets further while the reload waits
    with caplog.at_level(logging.WARNING, logger="metrideck.service"):
        assert rig.reload() == {**NOTHING, "replaced": ["fluke123"]}
    assert "fluke123 on COM6 has not closed" in caplog.text
    assert rig.meter()["port"] == "COM6" and rig.meter()["retiring"] is True
    rig.com6.gate.set()                                      # the replacement still follows the close
    wait_until(lambda: rig.instruments() == {"fluke123": "COM7"}, timeout=5)
    assert_closed_at_1200(rig.com6)


@pytest.mark.parametrize("state, free", [
    ("never held", True), ("held", False), ("handing over", False),
    ("reserved", True), ("handing the reservation over", True)])
def test_retire_says_whether_a_client_held_the_broker(state, free):
    in_cleanup, proceed = threading.Event(), threading.Event()

    def cleanup(client, abnormal):
        in_cleanup.set()
        assert proceed.wait(20)

    broker = Broker(cleanup)
    c = ClientInfo(id=1, name="A", pid=1, kind="client")
    releasing = None
    if state in ("held", "handing over"):
        broker.acquire(c, 0)
    elif state.endswith(("reserved", "reservation over")):
        assert broker.try_reserve(c)
    if state.startswith("handing"):
        releasing = Bg(lambda: broker.release(c))
        assert in_cleanup.wait(5)
    try:
        assert broker.retire(REMOVED) is free
    finally:
        proceed.set()
    if releasing is not None:
        releasing.get(5)


# ---- in use ---------------------------------------------------------------------------------------

def test_reload_retires_held_slot(make_rig):
    rig = make_rig()
    holder = rig.client("A", share=False)                    # holds for as long as it is connected
    ok(exchange(holder, "IS"))
    waits = []
    queued = Bg(lambda: rig.hello("B", share=False, waits=waits))        # queued at hello
    share = rig.client("S")                                  # connected before the removal
    gui = rig.client("G", kind="gui")
    wait_until(lambda: names(rig.meter()["waiting"]) == ["B"])
    for_one_op = rig.client("O")
    send_msg(for_one_op, {"op": "fluke_exchange", "command": "IS", "reply": "LINE"})
    wait_until(lambda: names(rig.meter()["waiting"]) == ["B", "O"])

    rig.remove()
    assert rig.reload() == {**NOTHING, "removed": ["fluke123"]}

    assert queued.get()["message"] == REMOVED
    assert err(frames(for_one_op)) == REMOVED
    meter = rig.meter()
    assert meter["retiring"] is True and meter["waiting"] == [] and holder_name(meter) == "A"
    assert rig.hello()["message"] == "no instrument named 'fluke123' (configured: hantek)"
    assert err(call(share, {"op": "acquire"})) == REMOVED
    assert err(exchange(share, "IS")) == REMOVED
    assert err(call(gui, {"op": "override"})) == REMOVED
    ok(exchange(holder, "IS"))                               # the holder goes on
    ok(call(holder, {"op": "acquire"}))
    ok(call(holder, {"op": "release"}))
    assert rig.com6.is_open and rig.com6.opens == 1 and "fluke123" in rig.instruments()

    ok(call(holder, {"op": "bye"}))
    wait_until(lambda: rig.instruments() == {}, timeout=5)
    assert_closed_at_1200(rig.com6)
    assert err(exchange(share, "IS")) == REMOVED
    assert rig.com6.opens == 1


def test_reload_lets_the_holder_open_the_old_port(make_rig):
    """A holder that has not used the meter yet still finishes, on the port it was given."""
    rig = make_rig()
    a = rig.client("A")
    ok(call(a, {"op": "acquire"}))
    rig.repoint("COM7")
    rig.reload()
    ok(exchange(a, "IS"))
    assert rig.bench.asked == [("fluke123", "COM6")]
    ok(call(a, {"op": "release"}))
    wait_until(lambda: rig.instruments() == {"fluke123": "COM7"}, timeout=5)
    assert_closed_at_1200(rig.com6)


def test_reload_replaces_same_id(make_rig, monkeypatch):
    rig = make_rig()
    a = rig.client("A")
    ok(call(a, {"op": "acquire"}))
    ok(exchange(a, "IS"))
    old = rig.service._slots["fluke123"]
    created = record_new_slots(rig, monkeypatch, rig.com6)

    rig.repoint("COM7")
    assert rig.reload() == {**NOTHING, "replaced": ["fluke123"]}

    def only_the_old_slot():
        assert created == [] and rig.service._slots["fluke123"] is old
        meter = rig.meter()
        assert (meter["port"], meter["retiring"]) == ("COM6", True)
        assert rig.hello()["message"] == "no instrument named 'fluke123' (configured: hantek)"
        assert rig.com7.opens == 0

    only_the_old_slot()
    ok(exchange(a, "IS"))
    rig.com6.arm("PC 1200")                                  # closing the old port stops half way
    ok(Bg(lambda: call(a, {"op": "release"})).get(5))        # the holder does not wait for the close
    assert rig.com6.entered.wait(10)
    assert rig.com6.is_open
    only_the_old_slot()
    assert rig.reload() == NOTHING                           # nor does another reload get ahead of it
    only_the_old_slot()

    rig.com6.gate.set()
    wait_until(lambda: rig.instruments() == {"fluke123": "COM7"} and not rig.meter()["retiring"], timeout=5)
    assert created == [("fluke123", "COM7", False, 1200)]    # only once COM6 was shut, at 1200 baud
    assert rig.com7.opens == 0
    b = rig.client("B")
    ok(exchange(b, "IS"))
    assert rig.com7.opens == 1 and rig.bench.asked[-1] == ("fluke123", "COM7")
    assert holder_name(rig.meter()) is None
    assert err(exchange(a, "IS")) == REMOVED                 # A stays bound to the old slot
    assert rig.com6.opens == 1 and not rig.com6.is_open


def test_reload_new_id_waits_for_a_port_still_in_use(make_rig, monkeypatch):
    rig = make_rig()
    a = rig.client("A")
    ok(call(a, {"op": "acquire"}))
    ok(exchange(a, "IS"))
    created = record_new_slots(rig, monkeypatch, rig.com6)
    rig.remove()
    rig.add("COM6", "bench")
    rig.add("COM7", "other")                                 # a free port waits for nothing
    assert rig.reload() == {**NOTHING, "added": ["bench", "other"], "removed": ["fluke123"]}
    assert [c[:2] for c in created] == [("other", "COM7")]
    assert rig.instruments() == {"fluke123": "COM6", "other": "COM7"}
    assert "no instrument named 'bench'" in rig.hello(instrument="bench")["message"]
    ok(call(a, {"op": "release"}))
    wait_until(lambda: rig.instruments() == {"other": "COM7", "bench": "COM6"}, timeout=5)
    assert created[1] == ("bench", "COM6", False, 1200)
    b = rig.client("B", instrument="bench")
    ok(exchange(b, "IS"))
    assert rig.com6.opens == 2


def test_reload_swapped_ports_wait_for_both(make_rig):
    rig = make_rig(("one", "COM6"), ("two", "COM7"))
    a = rig.client("A", instrument="one")
    b = rig.client("B", instrument="two")
    for s in (a, b):
        ok(call(s, {"op": "acquire"}))
        ok(exchange(s, "IS"))
    rig.remove("one")
    rig.remove("two")
    rig.add("COM7", "one")
    rig.add("COM6", "two")
    assert rig.reload() == {**NOTHING, "replaced": ["one", "two"]}
    ok(call(a, {"op": "release"}))
    wait_until(lambda: "one" not in rig.instruments(), timeout=5)
    assert_closed_at_1200(rig.com6)
    # COM6 is free now, but "two" is still the slot on COM7, which "one" is waiting for
    assert rig.instruments() == {"two": "COM7"} and rig.meter("two")["retiring"] is True
    assert rig.com7.is_open
    ok(call(b, {"op": "release"}))
    wait_until(lambda: rig.instruments() == {"one": "COM7", "two": "COM6"}, timeout=5)
    assert_closed_at_1200(rig.com7)


@pytest.mark.parametrize("then", ["moved again", "removed", "put back"])
def test_reload_again_while_retiring(make_rig, monkeypatch, then):
    """The newest registry wins: what an earlier reload was still waiting to create is never created."""
    rig = make_rig()
    a = rig.client("A")
    ok(call(a, {"op": "acquire"}))
    ok(exchange(a, "IS"))
    created = record_new_slots(rig, monkeypatch, rig.com6)
    rig.repoint("COM7")
    rig.reload()
    if then == "moved again":
        rig.repoint("COM8")
        assert rig.reload() == {**NOTHING, "replaced": ["fluke123"]}
        wanted = {"fluke123": "COM8"}
    elif then == "removed":
        rig.remove()
        assert rig.reload() == {**NOTHING, "removed": ["fluke123"]}
        wanted = {}
    else:
        rig.repoint("COM6")                                  # a retired slot stays retired
        assert rig.reload() == {**NOTHING, "replaced": ["fluke123"]}
        wanted = {"fluke123": "COM6"}
    assert created == [] and rig.meter()["retiring"] is True
    ok(call(a, {"op": "release"}))
    wait_until(lambda: rig.instruments() == wanted
               and not any(m.get("retiring") for m in rig.status()["instruments"].values()), timeout=5)
    assert [c[:2] for c in created] == list(wanted.items())
    assert all(c[2:] == (False, 1200) for c in created)


def test_reload_during_a_transaction_waits_for_neither_io_nor_the_close(make_rig):
    """The reload answers, and status with it, while the old slot's I/O mutex is busy; the port is closed
    after the transaction, even though its client has died."""
    rig = make_rig()
    a = rig.client("A")
    ok(exchange(a, "IS"))
    rig.com6.arm("QP 0")
    send_msg(a, {"op": "fluke_exchange", "command": "QP 0", "reply": "SCREEN"})
    assert rig.com6.entered.wait(10)
    rig.repoint("COM7")
    rig.reload()                                             # bounded: see Rig.reload
    meter = Bg(rig.status).get(2)["instruments"]["fluke123"]
    assert meter["retiring"] is True and holder_name(meter) == "A"
    a.close()                                                # noticed once the transaction is over
    assert rig.instruments() == {"fluke123": "COM6"} and rig.com6.is_open
    rig.com6.gate.set()
    wait_until(lambda: rig.instruments() == {"fluke123": "COM7"}, timeout=10)
    assert_closed_at_1200(rig.com6)


def test_reload_publishes_status_events(make_rig):
    rig = make_rig()
    sub = connect(rig.ep)
    sub.settimeout(10)
    rig.sockets.append(sub)
    assert call(sub, {"op": "subscribe", "token": rig.ep.token, "client_id": None, "protocol": 2})[0]["ok"]
    rig.repoint("COM7")
    rig.reload()
    from metrideck.service.protocol import recv_msg
    while True:                                              # times out if the replacement is never announced
        event, _ = recv_msg(sub)
        if event["event"] != "status":
            continue
        meter = event["status"]["instruments"].get("fluke123")
        if meter is not None and meter["port"] == "COM7":
            break


# ---- reloads and stop -----------------------------------------------------------------------------

def test_reloads_publish_in_the_order_they_read(make_rig):
    rig = make_rig()
    reading, proceed = threading.Event(), threading.Event()
    real = rig.load
    calls = []

    def gated():
        calls.append(1)
        configs = real()
        if len(calls) == 1:
            reading.set()
            assert proceed.wait(20)
        return configs

    rig.load = gated
    try:
        rig.add("COM7", "fluke123-2")
        first = Bg(rig.service.reload_instruments)           # has read both meters, not yet published
        assert reading.wait(5)
        assert list(Bg(rig.status).get(2)["instruments"]) == ["hantek", "fluke123"]      # no lock status needs
        # edited by hand: `remove_instrument` would wait for the first reload, which has the registry's lock
        rig.path.write_text(json.dumps({"format": 1, "instruments": [
            {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")
        second = Bg(rig.service.reload_instruments)
        assert second.still_running()
    finally:
        proceed.set()
    assert first.get(5)["added"] == ["fluke123-2"]
    assert second.get(5)["removed"] == ["fluke123-2"]
    assert rig.instruments() == {"fluke123": "COM6"}


def test_reload_after_stop_is_refused(make_rig):
    rig = make_rig()
    rig.service.stop()
    rig.add("COM7", "fluke123-2")
    with pytest.raises(DsoError, match=STOPPING):
        rig.service.reload_instruments()
    assert list(rig.service._slots) == ["fluke123"]


def test_stop_closes_a_retiring_slot_and_creates_no_replacement(make_rig, monkeypatch):
    rig = make_rig()
    a = rig.client("A")
    ok(call(a, {"op": "acquire"}))
    ok(exchange(a, "IS"))
    created = record_new_slots(rig, monkeypatch, rig.com6)
    rig.repoint("COM7")
    rig.reload()
    Bg(rig.service.stop).get(10)
    assert_closed_at_1200(rig.com6)
    assert created == []
    wait_until(lambda: not [t for t in threading.enumerate() if t.name == "scope-service-retire"], timeout=5)


def test_reload_over_the_wire_reports_a_stopping_service(make_rig, monkeypatch):
    """`stop()` and a reload are serialized: once stopping, nothing is retired or created."""
    rig = make_rig()
    s = rig.client("R", instrument="hantek")
    # only this attribute goes back afterwards: `monkeypatch.undo()` would also take back the fixtures'
    # private service folder, and the service's own stop at teardown would then write to the real one
    with monkeypatch.context() as patch:
        with rig.service._state:
            patch.setattr(rig.service, "_stopping", True)
        rig.add("COM7", "fluke123-2")
        assert err(fcall(s, {"op": "reload_instruments"})) == STOPPING
        assert list(rig.service._slots) == ["fluke123"]


def test_a_service_keeps_the_folder_it_started_in(make_rig, monkeypatch, tmp_path):
    """The folder a service publishes into is fixed when it starts. Its stopping report goes there even when
    the environment names another folder by the time it stops, so it never lands in a folder it never used
    (on a developer's machine, the real service's)."""
    rig = make_rig()
    started_in = server.service_dir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(elsewhere))
    rig.service.stop()
    assert (started_in / server.STOPPING_FILE).exists()
    assert list(elsewhere.iterdir()) == []
