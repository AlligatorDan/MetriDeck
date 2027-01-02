"""Fluke instrument slots: each meter has its own lock, port and serial link; protocol 2 sees them.

The Hantek is a FakeTransport; each meter is a simulated Fluke 123 behind a real `SerialLink`, on a "COM
port" that can be reopened. Concurrency is staged with gates (`threading.Event`) in front of a reply or
inside the service, and every wait is bounded."""
from __future__ import annotations

import io
import json
import logging
import math
import subprocess
import sys
import threading
import time

import pytest

from metrideck.errors import DsoError, FlukeRejected
from metrideck.fake import FakeTransport
from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.fluke.codec import edit_setup, parse_setup
from metrideck.instruments.fluke.link import Reply, SerialLink
from metrideck.instruments.fluke.sim123 import FakeFluke123Port, _Rejected, fake_link
from metrideck.instruments.registry import HANTEK, InstrumentConfig
from metrideck.service import app, slots
from metrideck.service import client as client_module
from metrideck.service.broker import Broker, ClientInfo
from metrideck.service.client import RemoteTransport
from metrideck.service.launch import fetch_status
from metrideck.service.protocol import raise_for, recv_msg, send_msg

from .conftest import call, connect, hello_header, raw_client, wait_until

FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")
FLUKE2 = InstrumentConfig("fluke123-2", "fluke123", "COM7")
CLOSER = "MetriDeck service (closing port)"
REMOVED = "instrument 'fluke123' was removed"
V1_KEYS = {"usb", "resource", "holder", "waiting", "clients"}
PUBLIC_KEYS = {"id", "name", "pid", "kind", "share"}
SLOT_KEYS = ["id", "model", "port", "state", "error", "identity", "holder", "since", "waiting",
             "retiring"]
SETTLE_S = 0.2          # for the tests that need a settle time: far above what the rest of an op takes


@pytest.fixture(autouse=True)
def no_link_pauses(monkeypatch):
    """The pauses a real meter needs; the simulated one needs none. Set up before every other fixture, so
    they stay off while the service stops."""
    for name in ("_PAUSE_S", "_CHAR_GAP_S", "_SETTLE_S", "_STATUS_PAUSE_S"):
        monkeypatch.setattr(link_module, name, 0.0)


# ---- the bench ------------------------------------------------------------------------------------

class MeterPort(FakeFluke123Port):
    """One meter on one COM port, which can be opened again; a gate can stop the host in front of a reply."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.opens = 0
        self.gated: str | None = None           # the command whose reply is held back
        self.entered = threading.Event()        # the host is reading that reply
        self.gate = threading.Event()

    def arm(self, command: str) -> None:
        self.entered.clear()
        self.gate.clear()
        self.gated = command

    def read(self, size=1):
        self._maybe_block()
        return super().read(size)

    def read_until(self, expected=b"\r", size=None):
        self._maybe_block()
        return super().read_until(expected, size)

    def _maybe_block(self):
        if self.gated is None or not self.log or self.log[-1] != self.gated:
            return
        if self._unpaced and not self.gated.startswith("PC"):
            return                              # let the acknowledge through: the gate is in front of the data
        self.gated = None
        self.entered.set()
        assert self.gate.wait(20), "the test never opened the gate"


class Bench:
    """The meters' ports, and the `open_link` the service uses."""

    def __init__(self, *configs):
        self.ports = {c.id: MeterPort() for c in configs}
        self.failures: list[Exception] = []     # raised by the next opens, one each

    def open(self, config) -> SerialLink:
        if self.failures:
            raise self.failures.pop(0)
        port = self.ports[config.id]

        def open_port(*args, **kwargs):
            port.is_open = True
            port.opens += 1
            port.baudrate = 1200
            return port

        link = SerialLink(config.port, open_port=open_port)
        link.open()
        return link         # not kept: a port is shut only if the service closes its link


class Rig:
    def __init__(self, service, endpoint, bench, hantek):
        self.service, self.ep, self.bench, self.hantek = service, endpoint, bench, hantek
        self.port = bench.ports[FLUKE.id]
        self.port2 = bench.ports[FLUKE2.id]
        self.sockets = []

    @property
    def slot(self):
        return self.service._slots[FLUKE.id]

    def status(self) -> dict:
        return self.service.status_v2()

    def meter_status(self, ident=FLUKE.id) -> dict:
        return self.status()["instruments"][ident]

    def fluke(self, name="F", *, kind="client", share=True, instrument=FLUKE.id, **kw):
        """A protocol-2 raw client of a meter."""
        s = raw_client(self.ep, name=name, kind=kind, share=share, protocol=2, instrument=instrument, **kw)
        s.settimeout(20)
        self.sockets.append(s)
        return s

    def scope(self, name="H", **kw):
        """A protocol-1 raw client of the Hantek."""
        s = raw_client(self.ep, name=name, **kw)
        s.settimeout(20)
        self.sockets.append(s)
        return s

    def subscribe(self, *, protocol=None, client_id=None):
        s = connect(self.ep)
        header = {"op": "subscribe", "token": self.ep.token, "client_id": client_id}
        if protocol is not None:
            header["protocol"] = protocol
        reply, _ = call(s, header)
        assert reply == {"ok": True}
        s.settimeout(10)
        self.sockets.append(s)
        first, _ = recv_msg(s)
        assert first["event"] == "status"
        return s, first


@pytest.fixture
def rig(make_service):
    bench = Bench(FLUKE, FLUKE2)
    hantek = FakeTransport()

    def factory(resource, ms):
        hantek.closed = False
        return hantek

    service, ep = make_service(factory, instruments=[HANTEK, FLUKE, FLUKE2], open_fluke_link=bench.open)
    r = Rig(service, ep, bench, hantek)
    yield r
    for port in bench.ports.values():          # never leave a gate shut under the service's stop()
        port.gated = None
        port.gate.set()
    for s in r.sockets:
        s.close()


# ---- helpers --------------------------------------------------------------------------------------

def frames(sock, interim=None):
    """The final reply of the request in progress; earlier frames go to `interim`."""
    while True:
        reply, data = recv_msg(sock)
        if "ok" in reply:
            return reply, data
        if interim is not None:
            interim.append(reply)


def fcall(sock, header, payload=b"", interim=None):
    send_msg(sock, header, payload)
    return frames(sock, interim)


def exchange(sock, command, reply="LINE", interim=None, **extra):
    return fcall(sock, {"op": "fluke_exchange", "command": command, "reply": reply, **extra}, interim=interim)


def ok(result):
    reply, data = result
    assert reply.get("ok"), reply
    return reply, data


def err(result) -> str:
    reply, _ = result
    assert reply.get("ok") is False, reply
    return reply["message"]


class Bg:
    """`fn` on a thread; `get` waits (bounded) for its result."""

    def __init__(self, fn):
        self.value = None
        self.error = None
        self.done = threading.Event()

        def run():
            try:
                self.value = fn()
            except BaseException as e:  # noqa: BLE001
                self.error = e
            finally:
                self.done.set()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def get(self, timeout=20):
        assert self.done.wait(timeout), "still running"
        if self.error is not None:
            raise self.error
        return self.value

    def still_running(self, for_s=0.3) -> bool:
        return not self.done.wait(for_s)


def names(clients):
    return [c["name"] for c in clients]


def holder_name(public):
    return None if public["holder"] is None else public["holder"]["name"]


def io_free(slot) -> bool:
    """True when no thread (other than this one) holds the slot's I/O mutex."""
    def probe():
        if not slot.io.acquire(blocking=False):
            return False
        slot.io.release()
        return True
    return Bg(probe).get(2)


def remote(rig, monkeypatch, *, instrument, **kw) -> RemoteTransport:
    """`RemoteTransport.connect` with a protocol-2 hello for an instrument (Task 3 gives it the parameters)."""
    real = client_module.send_msg

    def send(sock, header, payload=b""):
        if header.get("op") == "hello":
            header = {**header, "protocol": 2, "instrument": instrument}
        real(sock, header, payload)

    with monkeypatch.context() as m:
        m.setattr(client_module, "send_msg", send)
        return RemoteTransport.connect(rig.ep, **kw)


# ---- protocol 1 is frozen; protocol 2 -------------------------------------------------------------

def test_v1_hello_status_and_events_unchanged(rig):
    f = rig.fluke("Meter", share=False)                      # a lifetime Fluke holder
    s = connect(rig.ep)
    reply, _ = call(s, hello_header(rig.ep, name="H", pid=7))
    assert set(reply) == {"ok", "client_id"}
    st = ok(call(s, {"op": "status"}))[0]["status"]
    assert set(st) == V1_KEYS
    assert st["clients"] == [{"id": reply["client_id"], "name": "H", "pid": 7, "kind": "client",
                              "share": False}]
    assert set(st["holder"]) == PUBLIC_KEYS | {"since", "activity"} and st["holder"]["name"] == "H"
    assert st["waiting"] == [] and st["usb"] == "closed" and st["resource"] is None
    sub, first = rig.subscribe()
    assert set(first) == {"event", "status"} and first["status"] == st
    assert fetch_status(rig.ep) == st
    assert rig.service.status() == st
    s.close()
    f.close()


def test_v2_status_lists_instruments(rig):
    f = rig.fluke("Meter", share=False)
    h = rig.scope("H")
    g = raw_client(rig.ep, name="G", kind="gui", protocol=2)
    st = ok(call(g, {"op": "status"}))[0]["status"]
    assert set(st) == V1_KEYS | {"protocol", "instruments", "reserved_ports", "io_left", "unusable", "stopped",
                                 "terminals"}
    assert st["protocol"] == 2 and st["stopped"] == [] and st["terminals"] == []
    assert sorted((c["name"], c["instrument"]) for c in st["clients"]) == [
        ("G", "hantek"), ("H", "hantek"), ("Meter", "fluke123")]
    assert st["holder"]["name"] == "H"                       # the v1 fields stay the Hantek's
    assert list(st["instruments"]) == ["hantek", "fluke123", "fluke123-2"]
    assert st["instruments"]["hantek"] == {k: st[k] for k in ("usb", "resource", "holder", "waiting")}
    meter = st["instruments"]["fluke123"]
    assert list(meter) == SLOT_KEYS
    assert (meter["id"], meter["model"], meter["port"], meter["state"]) == (
        "fluke123", "fluke123", "COM6", "closed")
    assert meter["error"] is None and meter["identity"] is None and meter["retiring"] is False
    assert meter["holder"]["name"] == "Meter" and set(meter["holder"]) == PUBLIC_KEYS
    assert isinstance(meter["since"], float) and meter["waiting"] == []
    assert st["instruments"]["fluke123-2"]["holder"] is None
    assert rig.port.opens == 0                               # holding a meter does not open its port
    _, first = rig.subscribe(protocol=2)
    assert first["status"] == rig.service.status_v2()
    for sock in (f, h, g):
        sock.close()


def test_v2_hello_reply(rig):
    s = connect(rig.ep)
    reply, _ = call(s, hello_header(rig.ep, protocol=2, instrument="fluke123-2", share=True))
    assert reply == {"ok": True, "client_id": reply["client_id"], "protocol": 2,
                     "instruments": ["hantek", "fluke123", "fluke123-2"], "instrument": "fluke123-2",
                     "model": "fluke123", "features": ["single_resend", "scpi_on_release", "scpi_on_leave", "bench_safe", "stop_program",
                                                          "bare_port"],
                     "bench_safe_within_s": 40.0}
    s.close()
    s = connect(rig.ep)
    reply, _ = call(s, hello_header(rig.ep, protocol=2, share=True))
    assert reply["instrument"] == "hantek" and reply["model"] == "dso2d15"
    s.close()


def test_service_without_instruments_still_speaks_protocol_2(fake_service):
    service, fake, ep = fake_service
    s = connect(ep)
    reply, _ = call(s, hello_header(ep, protocol=2, share=True))
    assert reply["instruments"] == ["hantek"] and reply["protocol"] == 2
    st = ok(call(s, {"op": "status"}))[0]["status"]
    assert st["protocol"] == 2 and list(st["instruments"]) == ["hantek"]
    s.close()


@pytest.mark.parametrize("instrument", ["x", "", None, ["fluke123"]])
def test_hello_unknown_instrument(rig, instrument):
    h = rig.scope("H")                                       # the Hantek is held: no lock may be waited for
    s = connect(rig.ep)
    s.settimeout(3)
    waits = []
    reply, _ = call(s, hello_header(rig.ep, protocol=2, instrument=instrument), waits=waits)
    assert reply["ok"] is False and reply["error"] == "DsoError" and waits == []
    assert reply["message"] == (f"no instrument named {instrument!r} "
                                "(configured: hantek, fluke123, fluke123-2)")
    wait_until(lambda: names(rig.status()["clients"]) == ["H"])
    assert rig.status()["waiting"] == []
    s.close()
    h.close()


def test_hello_retiring_instrument_is_unknown(rig):
    with rig.slot.state_lock:
        rig.slot.retiring = True
    s = connect(rig.ep)
    reply, _ = call(s, hello_header(rig.ep, protocol=2, instrument="fluke123", share=True))
    assert reply["message"] == "no instrument named 'fluke123' (configured: hantek, fluke123-2)"
    s.close()


@pytest.mark.parametrize("protocol", [None, 1])
def test_non_hantek_requires_protocol_2(rig, protocol):
    s = connect(rig.ep)
    extra = {} if protocol is None else {"protocol": protocol}
    reply, _ = call(s, hello_header(rig.ep, instrument="fluke123", **extra))
    assert reply["ok"] is False and "protocol 2" in reply["message"]
    assert rig.meter_status()["holder"] is None and rig.status()["holder"] is None
    s.close()


# ---- Fluke ops ------------------------------------------------------------------------------------

def hello_for(rig, **fields):
    """The reply to a protocol-2 hello for the meter on COM6, lifetime unless said otherwise."""
    sock = connect(rig.ep)
    sock.settimeout(10)
    rig.sockets.append(sock)
    header = hello_header(rig.ep, **{"name": "N", "protocol": 2, "instrument": "fluke123", **fields})
    return call(sock, header)[0]


@pytest.mark.parametrize("port, shown", [("COM7", "COM7"), ("com9", "COM9"), ("\\\\.\\COM7", "COM7")])
def test_hello_for_another_port_than_the_slots_is_refused_before_anything(rig, port, shown):
    holder = rig.fluke("A")
    ok(call(holder, {"op": "acquire"}))                       # a lifetime hello would queue behind this
    reply = hello_for(rig, port=port)
    assert reply == {"ok": False, "error": "DsoError", "message":
                     f"instrument 'fluke123' is on COM6 in the running service, not {shown} (the registry "
                     "changed; run metrideck instruments list)"}
    assert names(rig.status()["clients"]) == ["A"] and rig.meter_status()["waiting"] == []
    assert rig.port.opens == 0 and holder_name(rig.meter_status()) == "A"


@pytest.mark.parametrize("port", ["COM6", "com6", "\\\\.\\COM6", None])
def test_hello_for_the_slots_port_is_accepted(rig, port):
    assert hello_for(rig, port=port)["ok"] is True
    assert holder_name(rig.meter_status()) == "N"


@pytest.mark.parametrize("fields, shown", [
    ({"port": 6}, "bad port"),
    ({"instrument": "hantek", "port": "COM6"}, "'hantek' is on no serial port"),
])
def test_hello_with_a_port_that_cannot_be_checked_is_refused(rig, fields, shown):
    reply = hello_for(rig, **fields)
    assert reply["ok"] is False and shown in reply["message"]
    assert rig.status()["clients"] == []


def test_protocol_1_hello_ignores_a_port(rig):
    sock = rig.scope("old", port="COM7")
    assert names(rig.service.status_v1()["clients"]) == ["old"]
    ok(call(sock, {"op": "bye"}))


def test_fluke_exchange_is(rig):
    f = rig.fluke()
    reply, data = ok(exchange(f, "IS"))
    assert data == b"13416"
    assert rig.port.opens == 1 and rig.port.log[0] == "ID" and rig.port.log[-1] == "IS"
    meter = rig.meter_status()
    assert meter["state"] == "open" and meter["identity"].startswith("FLUKE 123") and meter["error"] is None
    assert meter["holder"] is None                           # the per-op lock is gone
    ok(exchange(f, "IS"))
    assert rig.port.opens == 1                               # the port stays open between ops


def test_fluke_exchange_binary_reply_and_optional_fields(rig):
    f = rig.fluke()
    _, data = ok(exchange(f, "QW 11", reply="BLOCKS", timeout_s=120, retry_rejected=True))
    assert data.startswith(b"#0")
    _, data = ok(exchange(f, "AT", reply="ACK"))
    assert data == b""


def test_fluke_exchange_forwards_single_resend_to_the_link(rig):
    """The service route carries the stop download's own retry policy to the serial link: one resend after ESC."""
    f = rig.fluke()
    ok(exchange(f, "IS"))
    rig.port.reject_next = [1]
    escapes = rig.port.escapes
    _, data = ok(exchange(f, "QW 11", reply="BLOCKS", single_resend=True))
    assert data.startswith(b"#0")
    assert rig.port.escapes == escapes + 1


@pytest.mark.parametrize("command", ["AT", "HO", "WT 1,2,3", "SS 1", "RS 1", "LK", "ST", "PW",
                                     "QM 11", "QS", "QP 0,0", "IS", "ID", "RT", "RD"])
def test_single_resend_is_refused_for_anything_but_the_qw_download(rig, command):
    """The ESC-and-resend policy is the authorised stop download's alone (QW): a state-changing command would run
    twice if its acknowledge were lost, and any other query is the guard's business, not the retry's."""
    f = rig.fluke()
    rig.port.reject_next = [1]
    escapes, mark = rig.port.escapes, len(rig.port.log)
    header = {"op": "fluke_exchange", "command": command, "reply": "ACK", "single_resend": True}
    assert "single_resend" in err(fcall(f, header))
    assert rig.port.escapes == escapes and rig.port.log[mark:] == []      # nothing was sent, so nothing replayed


def test_fluke_identity(rig):
    f = rig.fluke()
    reply, _ = ok(fcall(f, {"op": "fluke_identity"}))
    assert reply == {"ok": True, "identity": rig.port.identity}


@pytest.mark.parametrize("header, payload", [
    *[({"command": c}, b"") for c in (
        "PS", "PC 19200", "RI", "DS", "GD", "SO", "RI 1", "GD ",
        "IS\rPC 9600", "IS\r", "IS\n", "IS\nGD", "is", "Is", "", "I", "ISX", "IS\x00", "IS \t", "IS \xb5",
        " IS", 5, None, ["IS"])],
    ({"command_hex": "49530d"}, b""),
    ({"command": "IS", "command_hex": "47440d"}, b""),
    ({"command": "IS"}, b"GD\r"),
])
def test_exchange_refuses_ps_pc_ri_ds_and_malformed(rig, header, payload):
    f = rig.fluke()
    interim = []
    message = err(fcall(f, {"op": "fluke_exchange", "reply": "ACK", **header}, payload, interim=interim))
    assert "fluke_exchange" in message
    assert interim == [] and rig.port.opens == 0 and rig.port.log == []     # refused before anything happens
    assert rig.meter_status()["holder"] is None


def test_connection_is_still_usable_after_refused_exchanges(rig):
    f = rig.fluke()
    for header, payload in (({"command": "PS"}, b""), ({"command_hex": "49530d"}, b""),
                            ({"command": "IS"}, b"GD\r")):    # one of each kind of refusal
        err(fcall(f, {"op": "fluke_exchange", "reply": "ACK", **header}, payload))
    assert ok(exchange(f, "IS"))[1] == b"13416"


@pytest.mark.parametrize("bad", [
    {"reply": "line"}, {"reply": "HEX"}, {"reply": None},
    {"timeout_s": 0}, {"timeout_s": -1}, {"timeout_s": 120.001}, {"timeout_s": True}, {"timeout_s": "5"},
    {"timeout_s": math.nan}, {"timeout_s": math.inf},
    {"retry_rejected": "yes"}, {"single_resend": "yes"}, {"single_resend": 1},
])
def test_exchange_refuses_bad_arguments(rig, bad):
    f = rig.fluke()
    header = {"op": "fluke_exchange", "command": "IS", "reply": "LINE", **bad}
    assert "fluke_exchange" in err(fcall(f, header))
    assert rig.port.opens == 0


def expected_setup_after_123_ps(block: bytes) -> bytes:
    """The block a 123 stores after a `PS` of `block`: the uploaded block with the second byte of nodes 17
    and 27 bumped (or the fixed value when the node was all zeros) - F5a, the transformation the 123
    simulator applies as the meter does (sim123), and the nodes common.md exempts on the 123 in every
    "other nodes unchanged" check. Built with `edit_setup` so checksums stay sound, and compared byte for
    byte, so node order and duplicate ids are preserved (N3)."""
    changes = {
        node.id: (
            b"\x00\x01\x00\x99\x99\xb1"
            if node.data == b"\x00\x00\x00\x00\x00\x00"
            else node.data[:1] + bytes([(node.data[1] + 1) & 0xFF]) + node.data[2:]
        )
        for node in parse_setup(block)
        if node.id in (17, 27) and len(node.data) >= 2
    }
    return edit_setup(block, changes) if changes else block


def test_fluke_program_setup(rig, monkeypatch):
    monkeypatch.setattr(link_module, "_SETTLE_S", SETTLE_S)
    block = rig.port.setup                                   # the recorded block, unmodified
    rig.port.setup = b""
    f = rig.fluke()
    started = time.perf_counter()                            # `monotonic` ticks only every 16 ms on Windows
    ok(fcall(f, {"op": "fluke_program_setup"}, block))
    assert time.perf_counter() - started >= 0.9 * SETTLE_S   # the settle is inside the service's call
    assert rig.port.setup == expected_setup_after_123_ps(block) and "PS" in rig.port.log


@pytest.mark.parametrize("payload", [b"", b"GD\r", b"#0garbage"])
def test_program_setup_refuses_a_block_that_does_not_parse(rig, payload):
    f = rig.fluke()
    reply, _ = fcall(f, {"op": "fluke_program_setup"}, payload)
    assert reply["ok"] is False and reply["error"] == "ProtocolError"
    assert rig.port.opens == 0 and rig.port.log == []


@pytest.mark.parametrize("command", ["RI", "DS"])
def test_fluke_settle_command(rig, monkeypatch, command):
    monkeypatch.setattr(link_module, "_SETTLE_S", SETTLE_S)
    rig.port.reset_resets_baud = True
    f = rig.fluke()
    ok(exchange(f, "IS"))
    mark = len(rig.port.log)
    started = time.perf_counter()
    ok(fcall(f, {"op": "fluke_settle_command", "command": command}))
    assert time.perf_counter() - started >= 0.9 * SETTLE_S
    sent = rig.port.log[mark:]
    assert sent[0] == command and "ID" in sent[1:]           # the resync is part of the same call
    assert ok(exchange(f, "IS"))[1] == b"13416"
    assert rig.port.meter_baud == 19200


def test_settle_command_is_the_ack_exchange_then_the_resync():
    link = fake_link()
    try:
        calls = []
        link.exchange = lambda command, reply, **kw: calls.append((command, reply, kw)) or b""
        link.resync = lambda: calls.append("resync")
        link.settle_command("DS")
        assert calls == [("DS", Reply.ACK, {}), "resync"]
    finally:
        del link.exchange, link.resync
        link.close()


@pytest.mark.parametrize("command", ["AS", "GD", "ri", "RI\rGD", None, ["RI"]])
def test_settle_command_refuses_other_commands(rig, command):
    f = rig.fluke()
    assert "fluke_settle_command" in err(fcall(f, {"op": "fluke_settle_command", "command": command}))
    assert rig.port.opens == 0


def test_fluke_resync(rig):
    f = rig.fluke()
    ok(exchange(f, "IS"))
    rig.port.meter_baud = 1200                               # the meter was switched off and on
    ok(fcall(f, {"op": "fluke_resync"}))
    assert ok(exchange(f, "IS"))[1] == b"13416"


def test_hantek_and_fluke_ops_are_kept_apart(rig):
    f = rig.fluke()
    for header, payload in (({"op": "write", "cmd": "*IDN?"}, b""), ({"op": "write_raw"}, b"x"),
                            ({"op": "read_raw"}, b""), ({"op": "query", "cmd": "*IDN?"}, b"")):
        assert err(fcall(f, header, payload)) == "not a Hantek connection"
    h = rig.scope("H", share=True)
    v2 = rig.scope("H2", share=True, protocol=2)
    for sock in (h, v2):
        for op in ("fluke_identity", "fluke_exchange", "fluke_program_setup", "fluke_settle_command",
                   "fluke_resync", "fluke_power_off"):
            assert err(fcall(sock, {"op": op, "command": "IS", "reply": "LINE"})) == "not a Fluke connection"
    assert rig.hantek.log == [] and rig.port.opens == 0
    assert rig.status()["usb"] == "closed"


def test_started_frame_sent_for_fluke_ops(rig):
    a = rig.fluke("A", share=False)                          # holds the meter
    b = rig.fluke("B")
    mine = []
    ok(exchange(a, "IS", interim=mine))
    assert mine == [{"started": True}]
    seen = []
    queued = Bg(lambda: exchange(b, "IS", interim=seen))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["B"])
    wait_until(lambda: len(seen) == 1)
    assert seen[0]["waiting"]["name"] == "A" and queued.still_running()      # no `started` while queued
    a.close()
    ok(queued.get())
    assert [list(f) for f in seen] == [["waiting"], ["started"]]
    for op, payload in (("fluke_identity", b""), ("fluke_resync", b"")):
        interim = []
        ok(fcall(b, {"op": op}, payload, interim=interim))
        assert interim == [{"started": True}]
    for extra in ({}, {"protocol": 2}):                       # Hantek replies are one frame, as before
        h = rig.scope("H", share=True, **extra)
        send_msg(h, {"op": "query", "cmd": "*IDN?"})
        reply, _ = recv_msg(h)
        assert set(reply) == {"ok", "reply"}
        h.close()


def test_rejection_crosses_the_wire(rig):
    f = rig.fluke()
    reply, _ = exchange(f, "QS 3", reply="SETUP")             # an empty register: acknowledge 2, no reason
    assert reply == {"ok": False, "error": "FlukeRejected", "message": reply["message"], "command": "QS 3",
                     "ack": 2, "error_word": 0, "explanation": reply["explanation"]}
    with pytest.raises(FlukeRejected) as info:
        raise_for(reply)
    e = info.value
    assert (e.command, e.ack, e.error_word, e.explanation) == ("QS 3", 2, 0, reply["explanation"])
    assert str(e) == reply["message"] and "present state" in e.explanation
    assert ok(exchange(f, "IS"))[1] == b"13416"
    assert rig.meter_status()["state"] == "open"              # a rejection says nothing about the port


# ---- locks ----------------------------------------------------------------------------------------

def test_independent_locks(rig):
    h = rig.scope("pytest", share=False)
    f = rig.fluke("cli", share=False)                         # neither waits for the other at hello
    assert holder_name(rig.status()) == "pytest" and holder_name(rig.meter_status()) == "cli"
    ok(exchange(f, "IS"))
    rig.port.arm("QP 0")
    screen = Bg(lambda: exchange(f, "QP 0", reply="SCREEN"))
    assert rig.port.entered.wait(10)
    assert "DSO2D15" in ok(call(h, {"op": "query", "cmd": "*IDN?"}))[0]["reply"]
    rig.port.gate.set()
    ok(screen.get())
    rig.service._usb_mutex.acquire()                          # the Hantek's USB is stuck
    try:
        assert ok(Bg(lambda: exchange(f, "IS")).get(5))[1] == b"13416"
    finally:
        rig.service._usb_mutex.release()


def test_two_meters_do_not_wait_for_each_other(rig):
    a = rig.fluke("A", share=False)
    b = rig.fluke("B", share=False, instrument="fluke123-2")
    rig.port.arm("QP 0")
    screen = Bg(lambda: exchange(a, "QP 0", reply="SCREEN"))
    assert rig.port.entered.wait(10)
    ok(Bg(lambda: exchange(b, "IS")).get(10))
    rig.port.gate.set()
    ok(screen.get())


def test_fluke_lock_queues_second_client(rig):
    a = rig.fluke("A", share=False)
    b = connect(rig.ep)
    b.settimeout(10)
    waits = []
    got = Bg(lambda: call(b, hello_header(rig.ep, name="B", protocol=2, instrument="fluke123"), waits=waits))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["B"])
    assert got.still_running() and waits[0]["name"] == "A"
    assert rig.status()["waiting"] == [] and rig.status()["holder"] is None   # the Hantek is not involved
    a.close()
    assert got.get()[0]["ok"] and holder_name(rig.meter_status()) == "B"
    b.close()


def test_explicit_acquire_release_and_bye(rig):
    a = rig.fluke("A")
    b = rig.fluke("B")
    ok(call(a, {"op": "acquire"}))
    ok(exchange(a, "IS"))
    assert holder_name(rig.meter_status()) == "A"             # an explicit hold outlives the op
    ok(call(a, {"op": "release"}))
    assert rig.meter_status()["holder"] is None
    ok(call(a, {"op": "acquire"}))
    assert "scope busy" in err(call(b, {"op": "acquire", "wait_s": 0.1}))
    ok(call(a, {"op": "bye"}))
    ok(call(b, {"op": "acquire", "wait_s": 5}))
    assert holder_name(rig.meter_status()) == "B"


def test_dead_queued_fluke_client_removed(rig):
    a = rig.fluke("A", share=False)
    b = connect(rig.ep)
    waits = []

    def hello():
        try:
            call(b, hello_header(rig.ep, name="B", protocol=2, instrument="fluke123"), waits=waits)
        except OSError:                                       # the test closes b's socket under it
            pass

    got = Bg(hello)
    wait_until(lambda: len(waits) == 1)
    b.shutdown(2)
    b.close()
    wait_until(lambda: rig.meter_status()["waiting"] == [])
    got.get()
    ok(call(a, {"op": "bye"}))
    wait_until(lambda: names(rig.status()["clients"]) == [])
    assert rig.meter_status()["holder"] is None               # the release granted nobody


def test_dead_client_queued_for_one_op_is_removed(rig):
    a = rig.fluke("A", share=False)
    b = rig.fluke("B")
    seen = []

    def run():
        try:
            exchange(b, "IS", interim=seen)
        except OSError:
            pass

    Bg(run)
    wait_until(lambda: len(seen) == 1)
    b.shutdown(2)
    b.close()
    wait_until(lambda: rig.meter_status()["waiting"] == [])
    a.close()
    wait_until(lambda: names(rig.status()["clients"]) == [])
    assert rig.meter_status()["holder"] is None and rig.port.opens == 0


def test_override_waits_for_running_io(rig):
    a = rig.fluke("A")
    g = rig.fluke("G", kind="gui")
    ok(exchange(a, "IS"))
    rig.port.arm("QW 11")
    transfer = Bg(lambda: exchange(a, "QW 11", reply="BLOCKS"))
    assert rig.port.entered.wait(10)
    take = Bg(lambda: call(g, {"op": "override"}))
    wait_until(lambda: rig.slot.broker.holder is None)        # A's lock has ended; the hand-over waits for io
    assert take.still_running() and not transfer.done.is_set()
    rig.port.gate.set()
    assert ok(transfer.get())[1].startswith(b"#0")            # the operation in progress completed
    reply, _ = ok(take.get())
    assert reply == {"ok": True, "revoked": reply["revoked"]} and reply["revoked"]["name"] == "A"
    assert holder_name(rig.meter_status()) == "G"
    reply, _ = exchange(a, "IS")
    assert reply["error"] == "Preempted" and reply["by"]["name"] == "G"
    ok(exchange(g, "IS"))                                     # G holds explicitly: the op does not queue
    ok(call(g, {"op": "release"}))
    assert rig.meter_status()["holder"] is None


def test_override_while_the_port_is_opening_waits_for_the_op(rig):
    """The op is in progress from its first byte, and opening the port is part of it."""
    a = rig.fluke("A")
    g = rig.fluke("G", kind="gui")
    rig.port.arm("ID")                                        # A's first op stops while the port is opened
    first = Bg(lambda: exchange(a, "IS"))
    assert rig.port.entered.wait(10)
    take = Bg(lambda: call(g, {"op": "override"}))
    wait_until(lambda: rig.slot.broker.holder is None)
    assert take.still_running()
    rig.port.gate.set()
    assert ok(first.get())[1] == b"13416"                     # not interrupted
    assert ok(take.get())[0]["revoked"]["name"] == "A"
    assert holder_name(rig.meter_status()) == "G"


def test_status_shows_the_port_open_during_its_first_transaction(rig):
    f = rig.fluke()
    rig.port.arm("QP 0")
    screen = Bg(lambda: exchange(f, "QP 0", reply="SCREEN"))
    assert rig.port.entered.wait(10)
    assert rig.meter_status()["state"] == "open" and rig.meter_status()["identity"]
    rig.port.gate.set()
    ok(screen.get())


def test_override_only_for_gui_and_per_instrument(rig):
    a = rig.fluke("A", share=False)
    c = rig.fluke("C")
    assert err(call(c, {"op": "override"})) == "only MetriDeck can override"
    other = rig.scope("HG", kind="gui")
    reply, _ = ok(call(other, {"op": "override"}))            # nobody holds the Hantek
    assert reply == {"ok": True, "revoked": None}
    assert holder_name(rig.meter_status()) == "A"
    a.close()


def test_client_dies_during_exchange(rig):
    a = rig.fluke("A")
    ok(exchange(a, "IS"))
    rig.port.arm("QP 0")

    def screen():
        try:
            exchange(a, "QP 0", reply="SCREEN")
        except OSError:
            pass

    dying = Bg(screen)
    assert rig.port.entered.wait(10)
    assert rig.port.busy and rig.port._sending_binary and rig.port._output     # mid-reply
    b = rig.fluke("B")
    next_op = Bg(lambda: exchange(b, "IS"))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["B"])
    a.shutdown(2)
    a.close()
    dying.get()
    assert next_op.still_running()                            # not granted while the transaction runs
    rig.port.gate.set()
    assert ok(next_op.get())[1] == b"13416"
    assert not rig.port.busy and not rig.port._sending_binary and not rig.port._output
    assert io_free(rig.slot)
    wait_until(lambda: names(rig.status()["clients"]) == ["B"])
    assert rig.meter_status()["holder"] is None


def test_client_dies_during_settle_command(rig, monkeypatch):
    monkeypatch.setattr(link_module, "_SETTLE_S", SETTLE_S)  # long enough for the client to die inside it
    rig.port.reset_resets_baud = True
    a = rig.fluke("A")
    ok(exchange(a, "IS"))
    send_msg(a, {"op": "fluke_settle_command", "command": "RI"})
    assert recv_msg(a)[0] == {"started": True}
    a.close()
    assert rig.slot.active_ops == 1                           # it died with the command still running
    b = rig.fluke("B")
    assert ok(exchange(b, "IS"))[1] == b"13416"


# ---- a link that lost the meter, and a meter left at 19200 ----------------------------------------

NO_ANSWER = "Fluke 123 on COM6 does not answer at any baud rate"
UNRESTORED = "closed, but could not confirm the meter is back at 1200 baud: "


@pytest.fixture
def no_retry_pauses(monkeypatch):
    monkeypatch.setattr(link_module, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))


def refuse_pc_1200(port):
    """The meter answers, and refuses every `PC 1200` with acknowledge 2."""
    execute = port._execute

    def refusing(name, argument):
        if (name, argument) == ("PC", "1200"):
            raise _Rejected(2, 0)
        return execute(name, argument)

    port._execute = refusing
    return lambda: setattr(port, "_execute", execute)


@pytest.mark.parametrize("request_, command", [
    ({"op": "fluke_settle_command", "command": "RI"}, "RI"),
    ({"op": "fluke_settle_command", "command": "DS"}, "DS"),
    ({"op": "fluke_resync"}, None),
])
def test_a_failed_resync_does_not_leave_the_next_client_a_dead_link(rig, no_retry_pauses, request_, command):
    a = rig.fluke("A")
    ok(exchange(a, "IS"))
    rig.port.lose_cr_of_next = "ID"                           # the one ID at the meter's own speed is not heard
    reply, _ = fcall(a, request_)
    assert reply["ok"] is False and reply["error"] == "ScopeTimeout"        # the original error
    assert reply["message"].startswith(NO_ANSWER)
    if command is not None:
        assert command in rig.port.log
    assert rig.port.is_open is False and rig.port.meter_baud == 1200        # closed, and found again to do it
    meter = rig.meter_status()
    assert meter["state"] == "error" and NO_ANSWER in meter["error"] and "opened again" in meter["error"]
    assert "could not confirm" not in meter["error"]
    b = rig.fluke("B")
    assert ok(exchange(b, "IS"))[1] == b"13416"
    assert rig.port.opens == 2
    meter = rig.meter_status()
    assert meter["state"] == "open" and meter["error"] is None


def test_a_lost_meter_that_cannot_be_put_back_says_both(rig, no_retry_pauses):
    a = rig.fluke("A")
    ok(exchange(a, "IS"))
    rig.port.lose_cr_of_next = ["ID"] * 20                    # deaf to ID: the resync and the close both fail
    reply, _ = fcall(a, {"op": "fluke_resync"})
    assert reply["message"].startswith(NO_ANSWER)
    assert rig.port.is_open is False
    meter = rig.meter_status()
    assert meter["state"] == "error" and NO_ANSWER in meter["error"] and UNRESTORED in meter["error"]
    rig.port.lose_cr_of_next = None
    assert ok(exchange(a, "IS"))[1] == b"13416"
    assert rig.meter_status()["error"] is None


def test_one_refused_pc_1200_at_close_is_retried(rig, no_retry_pauses):
    f = rig.fluke()
    ok(exchange(f, "IS"))
    rig.port.reject_next = [2]
    assert rig.slot.idle_close() is True
    assert rig.port.meter_baud == 1200 and not rig.port.is_open
    meter = rig.meter_status()
    assert meter["state"] == "closed" and meter["error"] is None


def test_a_close_that_cannot_confirm_1200_shows_in_the_status(rig, no_retry_pauses):
    f = rig.fluke()
    ok(exchange(f, "IS"))
    mend = refuse_pc_1200(rig.port)
    assert rig.slot.idle_close() is True
    assert rig.port.meter_baud == 19200 and not rig.port.is_open
    meter = rig.meter_status()
    assert meter["state"] == "closed" and meter["error"].startswith(UNRESTORED + "Fluke PC 1200 rejected")
    assert rig.service.status_v2()["instruments"]["fluke123"]["error"] == meter["error"]
    mend()
    assert ok(exchange(f, "IS"))[1] == b"13416"               # the next op opens the port: found at 19200
    assert rig.meter_status()["error"] is None
    assert rig.slot.idle_close() is True
    assert rig.meter_status()["error"] is None and rig.port.meter_baud == 1200


@pytest.mark.parametrize("closed_before_the_stop", [False, True])
def test_stop_reports_a_meter_it_could_not_put_back(rig, no_retry_pauses, tmp_path, caplog,
                                                    closed_before_the_stop):
    f = rig.fluke()
    ok(exchange(f, "IS"))
    refuse_pc_1200(rig.port)
    if closed_before_the_stop:
        assert rig.slot.idle_close() is True
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="metrideck.service"):
        rig.service.stop()
    said = [r.getMessage() for r in caplog.records if r.name == "metrideck.service" and "COM6" in r.getMessage()]
    assert any("stopping" in line and UNRESTORED in line for line in said), said
    report = json.loads((tmp_path / "stopping.json").read_text(encoding="utf-8"))
    assert report["ports"] == [] and list(report["unrestored"]) == ["COM6"]
    assert report["unrestored"]["COM6"].startswith(UNRESTORED)


def test_stop_command_says_which_meter_was_not_put_back(tmp_path, capsys):
    (tmp_path / "stopping.json").write_text(
        json.dumps({"ports": [], "unrestored": {"COM6": UNRESTORED + "no reason"}}), encoding="utf-8")
    app._wait_for_exit(lambda timeout_s: True, tmp_path)      # the service has gone
    assert capsys.readouterr().err.splitlines() == [f"warning: the Fluke on COM6: {UNRESTORED}no reason"]


# ---- ports ----------------------------------------------------------------------------------------

def test_port_busy_is_reported_and_retried(rig):
    rig.bench.failures.append(PermissionError(13, "Access is denied", "COM6"))
    f = rig.fluke()
    message = err(exchange(f, "IS"))
    assert "Access is denied" in message and "COM6" in message
    meter = rig.meter_status()
    assert meter["state"] == "error" and "Access is denied" in meter["error"] and meter["holder"] is None
    h = rig.scope("H")                                        # the service keeps serving
    ok(call(h, {"op": "query", "cmd": "*IDN?"}))
    assert ok(exchange(f, "IS"))[1] == b"13416"
    meter = rig.meter_status()
    assert meter["state"] == "open" and meter["error"] is None


def test_lost_port_during_op_is_reported_and_reopened(rig):
    f = rig.fluke()
    ok(exchange(f, "IS"))
    rig.port.fail_next_write_of = "IS"                        # the adapter is gone: an OSError, not a reply
    message = err(exchange(f, "IS"))
    assert "Write timeout" in message and "COM6" in message
    meter = rig.meter_status()
    assert meter["state"] == "error" and "Write timeout" in meter["error"]
    assert rig.port.is_open is False
    assert ok(exchange(f, "IS"))[1] == b"13416"
    assert rig.port.opens == 2 and rig.meter_status()["state"] == "open"


def test_power_off_closes_the_port_and_says_nothing_after_gd(rig):
    f = rig.fluke()
    ok(exchange(f, "IS"))
    interim = []
    ok(fcall(f, {"op": "fluke_power_off"}, interim=interim))
    assert interim == [{"started": True}]
    assert rig.port.is_open is False                          # the handle is released by the time of the reply

    def nothing_after_gd():
        assert rig.port.log[-1] == "GD" and rig.port.ignored == []
        assert b"".join(rig.port.writes).endswith(b"GD\r")    # not a byte, not even ESC or XON
        assert rig.port.meter_baud == 1200

    nothing_after_gd()
    meter = rig.meter_status()
    assert meter["state"] == "closed" and meter["error"] is None and meter["holder"] is None
    assert rig.slot.idle_close() is True                      # nothing left to close
    nothing_after_gd()
    f.settimeout(60)
    reply, _ = exchange(f, "IS")                              # the meter is still off: an ordinary open failure
    assert reply["ok"] is False and "does not answer" in reply["message"]
    assert rig.meter_status()["state"] == "error" and rig.port.opens == 2
    assert rig.port.is_open is False
    rig.port.powered = True                                   # switched on at the meter
    assert ok(exchange(f, "IS"))[1] == b"13416"               # the next op reopens the port
    assert rig.port.opens == 3 and rig.port.is_open and rig.meter_status()["state"] == "open"


def test_idle_close_default():
    assert slots.FLUKE_IDLE_CLOSE_S == 30.0


def test_idle_close_restores_1200(rig, monkeypatch):
    monkeypatch.setattr(slots, "FLUKE_IDLE_CLOSE_S", 0.2)
    f = rig.fluke()
    ok(exchange(f, "IS"))
    assert rig.port.meter_baud == 19200
    wait_until(lambda: rig.meter_status()["state"] == "closed", timeout=10)
    assert rig.port.meter_baud == 1200 and rig.port.is_open is False
    wait_until(lambda: rig.meter_status()["holder"] is None)
    assert ok(exchange(f, "IS"))[1] == b"13416"               # the next op opens it again
    assert rig.port.opens == 2


def test_idle_timer_gives_up_when_slot_in_use(rig, monkeypatch):
    monkeypatch.setattr(slots, "FLUKE_IDLE_CLOSE_S", 0.2)
    a = rig.fluke("A")
    ok(call(a, {"op": "acquire"}))
    ok(exchange(a, "IS"))
    assert rig.slot.idle_close() is False                     # held
    time.sleep(0.5)                                           # several timer periods
    assert rig.port.is_open and rig.meter_status()["state"] == "open"
    b = rig.fluke("B")
    got = Bg(lambda: call(b, {"op": "acquire"}))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["B"])
    assert rig.slot.idle_close() is False                     # held, with a waiter
    ok(call(a, {"op": "release"}))
    ok(got.get())
    assert rig.slot.idle_close() is False and rig.port.is_open
    ok(call(b, {"op": "release"}))
    wait_until(lambda: rig.meter_status()["state"] == "closed", timeout=10)
    assert rig.port.opens == 1


def test_idle_close_yields_to_arriving_client(rig):
    a = rig.fluke("A")
    ok(exchange(a, "IS"))
    rig.port.arm("PC 1200")                                   # the close stops half way
    closing = Bg(rig.slot.idle_close)
    assert rig.port.entered.wait(10)
    assert holder_name(rig.meter_status()) == CLOSER
    seen = []
    arriving = Bg(lambda: exchange(a, "IS", interim=seen))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["A"])
    assert arriving.still_running()
    rig.port.gate.set()
    assert closing.get() is True
    assert ok(arriving.get())[1] == b"13416"
    assert seen[0]["waiting"]["name"] == CLOSER
    assert rig.port.opens == 2 and rig.meter_status()["state"] == "open"


def test_status_not_blocked_by_long_io(rig):
    f = rig.fluke()
    h = rig.scope("G", kind="gui", protocol=2)
    ok(exchange(f, "IS"))
    rig.port.arm("QP 0")
    screen = Bg(lambda: exchange(f, "QP 0", reply="SCREEN"))
    assert rig.port.entered.wait(10)
    started = time.monotonic()
    st = ok(Bg(lambda: call(h, {"op": "status"})).get(2))[0]["status"]
    assert time.monotonic() - started < 2
    assert st["instruments"]["fluke123"]["state"] == "open" and holder_name(st["instruments"]["fluke123"]) == "F"
    assert Bg(lambda: fetch_status(rig.ep)).get(2) is not None
    rig.subscribe(protocol=2)                                 # discovery and events go on as well
    other = rig.fluke("O")                                    # so does a hello for the busy meter
    ok(call(other, {"op": "activity", "text": "waiting"}))
    rig.port.gate.set()
    ok(screen.get())


def test_hantek_usb_closes_when_last_hantek_client_leaves_even_with_fluke_client(rig):
    f = rig.fluke("F", share=False)
    h = rig.scope("H")
    ok(call(h, {"op": "query", "cmd": "*IDN?"}))
    assert rig.status()["usb"] == "open"
    h.close()
    wait_until(lambda: rig.status()["usb"] == "closed")
    assert rig.hantek.closed is True and rig.service._idle is None      # the Fluke client keeps the service up
    rig.service._usb_mutex.acquire()                          # a Fluke client leaving never waits for USB
    try:
        f.close()
        wait_until(lambda: rig.service._idle is not None)
        assert rig.status()["clients"] == [] and rig.meter_status()["holder"] is None
    finally:
        rig.service._usb_mutex.release()


def test_idle_stop_counts_fluke_connections(make_service):
    bench = Bench(FLUKE)
    service, ep = make_service(lambda r, ms: FakeTransport(), instruments=[FLUKE], open_fluke_link=bench.open,
                               idle_s=0.3)
    f = raw_client(ep, protocol=2, instrument="fluke123", share=True)
    ok(exchange(f, "IS"))
    h = raw_client(ep, name="H")
    h.close()
    assert not service.wait(0.8)                              # a Fluke connection is a connection
    f.close()
    assert service.wait(10)
    assert bench.ports["fluke123"].meter_baud == 1200 and not bench.ports["fluke123"].is_open


def test_default_link_is_a_serial_link_on_the_configured_port(make_service, monkeypatch):
    port = MeterPort()
    opened = []

    def open_serial(name, baud, **kwargs):
        opened.append((name, baud))
        return port

    monkeypatch.setattr(link_module, "_open_serial", open_serial)
    service, ep = make_service(lambda r, ms: FakeTransport(), instruments=[FLUKE])
    f = raw_client(ep, protocol=2, instrument="fluke123", share=True)
    ok(exchange(f, "IS"))
    assert opened == [("COM6", 1200)]
    f.close()


# ---- events ---------------------------------------------------------------------------------------

def test_v1_subscriber_gets_no_fluke_events(rig):
    old, _ = rig.subscribe()
    new, _ = rig.subscribe(protocol=2)
    a = rig.fluke("A", share=False)                           # connect, hold, queue, override, leave
    b = rig.fluke("B")
    queued = Bg(lambda: exchange(b, "IS"))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["B"])
    g = rig.fluke("G", kind="gui")
    assert ok(call(g, {"op": "override"}))[0]["revoked"]["name"] == "A"
    ok(call(g, {"op": "activity", "text": "busy"}))
    ok(call(g, {"op": "release"}))
    ok(queued.get())
    a.close()
    b.close()
    g.close()
    wait_until(lambda: rig.status()["clients"] == [])
    h = rig.scope("marker")
    event, _ = recv_msg(old)                                  # the first thing it hears is about the Hantek
    assert event["event"] == "status" and names(event["status"]["clients"]) == ["marker"]
    assert set(event["status"]) == V1_KEYS
    preempted = None
    while preempted is None:
        event, _ = recv_msg(new)
        if event["event"] == "preempted":
            preempted = event
    assert preempted["by"]["name"] == "G"
    h.close()


def test_v1_subscriber_gets_only_changed_status(rig):
    old, _ = rig.subscribe()
    rig.service._changed()
    rig.service._changed()
    h = rig.scope("H", share=True)
    event, _ = recv_msg(old)
    assert names(event["status"]["clients"]) == ["H"]
    h.close()
    event, _ = recv_msg(old)
    assert event["status"]["clients"] == []


def next_event(sock, kind):
    while True:
        event, _ = recv_msg(sock)
        if event["event"] == kind:
            return event


def test_targeted_fluke_events_need_v2_subscription(rig):
    a = connect(rig.ep)
    rig.sockets.append(a)
    reply, _ = call(a, hello_header(rig.ep, name="A", protocol=2, instrument="fluke123"))
    cid = reply["client_id"]
    old, _ = rig.subscribe(client_id=cid)                     # a v1 subscription naming the Fluke client
    g = rig.fluke("G", kind="gui")
    assert ok(call(g, {"op": "ask_release"}))[0]["delivered"] is False
    new, _ = rig.subscribe(protocol=2, client_id=cid)
    anyone, _ = rig.subscribe(protocol=2)
    assert ok(call(g, {"op": "ask_release"}))[0]["delivered"] is True
    assert next_event(new, "release_request")["from"]["name"] == "G"
    ok(call(g, {"op": "override"}))
    assert next_event(new, "preempted")["target"] == cid
    # the anonymous v2 stream hears of the pre-emption but never of another client's release request
    seen = []
    while not seen or seen[-1]["event"] != "preempted":
        seen.append(recv_msg(anyone)[0])
    assert {e["event"] for e in seen} == {"status", "preempted"}
    marker = rig.scope("marker")
    event, _ = recv_msg(old)
    assert event["event"] == "status" and names(event["status"]["clients"]) == ["marker"]
    marker.close()


def test_client_subscription_uses_the_negotiated_protocol(rig, monkeypatch):
    import queue

    for rt, expected in ((remote(rig, monkeypatch, instrument="fluke123", name="N", share=True), True),
                         (RemoteTransport.connect(rig.ep, name="O", share=True), False)):
        events: queue.Queue = queue.Queue()
        try:
            rt.subscribe(events.put)
            assert ("instruments" in events.get(timeout=5)["status"]) is expected
        finally:
            rt.close()


def test_fluke_client_hears_release_requests(rig, monkeypatch):
    holder = remote(rig, monkeypatch, instrument="fluke123", name="A", share=True)
    asker = remote(rig, monkeypatch, instrument="fluke123", name="G", kind="gui")
    got = threading.Event()
    try:
        holder.on_release_request(lambda who: got.set())
        with holder.hold():
            assert asker.ask_release() is True
            assert got.wait(5)
    finally:
        holder.close()
        asker.close()


# ---- the broker's new calls -----------------------------------------------------------------------

def _client(ident, name, kind="client", share=False):
    return ClientInfo(id=ident, name=name, pid=ident, kind=kind, share=share)


def test_try_reserve_never_queues():
    broker = Broker()
    a, closer, b = _client(1, "A"), _client(0, CLOSER), _client(2, "B")
    broker.acquire(a)
    started = time.monotonic()
    assert broker.try_reserve(closer) is False
    assert time.monotonic() - started < 2 and broker.waiting == [] and broker.holder is a
    waiter = Bg(lambda: broker.acquire(b))
    wait_until(lambda: broker.waiting == [b])
    assert broker.try_reserve(closer) is False and broker.waiting == [b]
    broker.release(a)
    waiter.get(5)
    broker.release(b)
    assert broker.try_reserve(closer) is True and broker.holder is closer
    assert broker.try_reserve(a) is False and broker.waiting == []
    broker.release(closer)
    assert broker.holder is None


def test_try_reserve_refused_during_handover_cleanup():
    cleaning, gate = threading.Event(), threading.Event()
    a, closer = _client(1, "A"), _client(0, CLOSER)

    def cleanup(c, abnormal):
        if c is a:
            cleaning.set()
            assert gate.wait(10)

    broker = Broker(cleanup)
    broker.acquire(a)
    releasing = Bg(lambda: broker.release(a))
    assert cleaning.wait(5)
    assert broker.holder is None and broker.try_reserve(closer) is False
    gate.set()
    releasing.get(5)
    assert broker.try_reserve(closer) is True


def test_try_reserve_refused_once_closed():
    broker = Broker()
    broker.close()
    assert broker.try_reserve(_client(0, CLOSER)) is False


def test_reserved_holder_cannot_be_revoked():
    broker = Broker()
    closer, early, g = _client(0, CLOSER), _client(1, "early", share=True), _client(2, "G", kind="gui")
    assert broker.try_reserve(closer)
    waiting = Bg(lambda: broker.acquire(early))
    wait_until(lambda: broker.waiting == [early])
    take = Bg(lambda: broker.revoke(g))
    wait_until(lambda: broker.waiting == [g, early])          # queued at the head
    assert take.still_running() and broker.holder is closer
    broker.check(closer)                                      # not pre-empted
    broker.release(closer)
    assert take.get(5) is None and broker.holder is g         # nobody was revoked, G holds
    assert waiting.still_running()
    broker.release(g)
    waiting.get(5)


def test_override_during_reservation_waits(rig):
    closer = _client(0, CLOSER)
    assert rig.slot.broker.try_reserve(closer)
    g = rig.fluke("G", kind="gui")
    take = Bg(lambda: call(g, {"op": "override"}))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["G"])
    assert take.still_running() and rig.slot.broker.holder is closer
    rig.slot.broker.release(closer)
    assert ok(take.get())[0] == {"ok": True, "revoked": None, "granted": True}
    assert holder_name(rig.meter_status()) == "G"
    ok(exchange(g, "IS"))
    assert holder_name(rig.meter_status()) == "G"             # counted as an explicit hold
    ok(call(g, {"op": "release"}))
    assert rig.meter_status()["holder"] is None


def test_gui_release_after_a_granted_override_frees_the_slot(rig, monkeypatch):
    closer = _client(0, CLOSER)
    gui = remote(rig, monkeypatch, instrument="fluke123", name="G", kind="gui")
    try:
        assert rig.slot.broker.try_reserve(closer)
        take = Bg(gui.override)
        wait_until(lambda: names(rig.meter_status()["waiting"]) == ["G"])
        rig.slot.broker.release(closer)
        assert take.get() is None
        assert holder_name(rig.meter_status()) == "G"
        gui.release()
        assert rig.meter_status()["holder"] is None
    finally:
        gui.close()


def test_retired_broker_drops_waiters_and_keeps_the_holder():
    broker = Broker()
    a, b, g = _client(1, "A"), _client(2, "B", share=True), _client(3, "G", kind="gui")
    broker.acquire(a)
    waiting = Bg(lambda: broker.acquire(b))
    wait_until(lambda: broker.waiting == [b])
    broker.retire(REMOVED)
    with pytest.raises(DsoError, match=REMOVED):
        waiting.get(5)
    assert broker.waiting == [] and broker.holder is a
    broker.acquire(a)                                         # re-entrant for the holder
    broker.release(a)
    for refused in (lambda: broker.acquire(b), lambda: broker.revoke(g)):
        with pytest.raises(DsoError, match=REMOVED):
            refused()
    assert broker.holder is a
    broker.release(a)
    assert broker.holder is None
    for refused in (lambda: broker.acquire(a), lambda: broker.revoke(g)):
        with pytest.raises(DsoError, match=REMOVED):
            refused()


def test_override_queued_behind_a_reservation_is_refused_by_retire():
    broker = Broker()
    closer, g = _client(0, CLOSER), _client(1, "G", kind="gui")
    assert broker.try_reserve(closer)
    take = Bg(lambda: broker.revoke(g))
    wait_until(lambda: broker.waiting == [g])
    broker.retire(REMOVED)
    with pytest.raises(DsoError, match=REMOVED):
        take.get(5)
    broker.release(closer)
    assert broker.holder is None


def test_retired_broker_refuses_share_client_and_override(rig):
    a = rig.fluke("A")
    b = rig.fluke("B")
    g = rig.fluke("G", kind="gui")
    ok(call(a, {"op": "acquire"}))
    queued = Bg(lambda: call(b, {"op": "acquire"}))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["B"])
    rig.slot.broker.retire(REMOVED)
    assert err(queued.get()) == REMOVED
    assert err(call(g, {"op": "override"})) == REMOVED         # while A still holds
    ok(exchange(a, "IS"))                                     # the holder finishes
    ok(call(a, {"op": "release"}))
    assert err(call(b, {"op": "acquire"})) == REMOVED
    assert err(call(g, {"op": "override"})) == REMOVED
    assert err(exchange(b, "IS")) == REMOVED
    assert err(exchange(a, "IS")) == REMOVED
    assert rig.meter_status()["holder"] is None


def test_retire_under_the_service_lock_does_not_deadlock(rig):
    """A registry reload retires a slot under `_state` (serialized with hello and stop); `retire` publishes
    the change, which takes `_state` again."""
    def retire():
        with rig.service._state:
            rig.slot.broker.retire(REMOVED)

    Bg(retire).get(5)
    assert rig.meter_status()["holder"] is None


def test_override_racing_retire_gets_removal_error(rig):
    a = rig.fluke("A")
    g = rig.fluke("G", kind="gui")
    ok(exchange(a, "IS"))
    rig.port.arm("QW 11")
    transfer = Bg(lambda: exchange(a, "QW 11", reply="BLOCKS"))
    assert rig.port.entered.wait(10)
    take = Bg(lambda: call(g, {"op": "override"}))
    wait_until(lambda: rig.slot.broker.holder is None)        # inside revoke(), before the grant
    rig.slot.broker.retire(REMOVED)
    rig.port.gate.set()
    ok(transfer.get())
    assert err(take.get()) == REMOVED
    assert rig.meter_status()["holder"] is None
    assert err(exchange(g, "IS")) == REMOVED                  # no explicit hold was counted


# ---- stop -----------------------------------------------------------------------------------------

def test_stop_waits_for_fluke_io_and_restores_1200(rig):
    f = rig.fluke("A", share=False)
    ok(exchange(f, "IS"))
    other = rig.fluke("B", share=False, instrument="fluke123-2")
    ok(exchange(other, "IS"))                                 # an idle open port is closed too
    rig.port.arm("QP 0")

    def screen():
        try:
            exchange(f, "QP 0", reply="SCREEN")
        except OSError:
            pass                                              # the service drops its clients

    op = Bg(screen)
    assert rig.port.entered.wait(10)
    stopping = Bg(rig.service.stop)
    assert stopping.still_running(3.0)                        # longer than the 2 s thread join
    assert rig.port.is_open and not rig.service.is_stopped()
    rig.port.gate.set()
    stopping.get()
    op.get()
    assert rig.service.is_stopped()
    for port in (rig.port, rig.port2):
        assert port.meter_baud == 1200 and not port.is_open and not port.busy and not port._output


def stopping_file(tmp_path):
    try:
        return json.loads((tmp_path / "stopping.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def test_stop_writes_stopping_file_with_busy_ports(rig, tmp_path, monkeypatch):
    a = rig.fluke("A")
    ok(exchange(a, "IS"))
    c = rig.fluke("C", share=False, instrument="fluke123-2")  # already holds a closed slot
    between, proceed = threading.Event(), threading.Event()
    close = rig.service._broker.close

    def gated_close():                                        # after `stopping` is set, before any broker closes
        between.set()
        assert proceed.wait(20)
        close()

    monkeypatch.setattr(rig.service._broker, "close", gated_close)
    rig.port.arm("QP 0")

    def screen():
        try:
            exchange(a, "QP 0", reply="SCREEN")
        except OSError:
            pass

    op = Bg(screen)                                           # a transaction started just before stop()
    assert rig.port.entered.wait(10)
    assert stopping_file(tmp_path) is None
    stopping = Bg(rig.service.stop)
    try:
        assert between.wait(5)
        assert rig.slot.broker.holder is not None
        assert err(exchange(c, "IS")) == "the MetriDeck service is stopping"
        assert rig.port2.opens == 0
    finally:
        proceed.set()
    wait_until(lambda: stopping_file(tmp_path) == {"ports": ["COM6"]}, timeout=5)
    assert stopping.still_running()
    rig.port.gate.set()
    stopping.get()
    op.get()
    assert stopping_file(tmp_path) == {"ports": []}
    assert rig.port2.opens == 0 and list(tmp_path.glob("stopping*.tmp")) == []


def test_start_removes_a_stale_stopping_file(make_service, tmp_path):
    (tmp_path / "stopping.json").write_text('{"ports": ["COM3"]}', encoding="utf-8")
    make_service(lambda r, ms: FakeTransport())
    assert not (tmp_path / "stopping.json").exists()


def test_stop_command_names_the_busy_ports_while_the_service_finishes(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "_STOP_REPORT_AFTER_S", 0.3)
    (tmp_path / "stopping.json").write_text('{"ports": ["COM6", "COM9"]}', encoding="utf-8")
    process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    out = io.StringIO()
    monkeypatch.setattr(sys, "stderr", out)
    try:
        waiter = app._process_waiter(process.pid)
        waiting = Bg(lambda: app._wait_for_exit(waiter, tmp_path))
        wait_until(lambda: "COM9" in out.getvalue(), timeout=10)
        assert waiting.still_running(0.6)
        process.stdin.close()
        waiting.get(10)
    finally:
        process.kill()
        process.wait(10)
    assert out.getvalue().splitlines() == ["waiting for the Fluke on COM6 to finish…",
                                           "waiting for the Fluke on COM9 to finish…"]


def test_stop_command_waits_for_the_service_process(monkeypatch, make_service, tmp_path):
    service, ep = make_service(lambda r, ms: FakeTransport())
    waited = []
    monkeypatch.setattr(app, "_process_waiter", lambda pid: waited.append(pid) or (lambda timeout_s: True))
    assert app.main(["--stop"]) == 0
    assert waited == [ep.pid]
    assert service.wait(5)


def test_process_waiter_never_waits_for_itself():
    import os

    assert app._process_waiter(os.getpid()) is None
