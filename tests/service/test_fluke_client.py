"""The client side of a meter in the service: the version probe, `ServiceFlukeLink`, `Fluke123.connect`,
cancelling a connect, the deadline of one request and `hold()`.

The service and its simulated meters are those of test_slots.py. "An old service" and "a service that stops
answering" are a small socket server here. Concurrency is staged with `threading.Event` gates, and every wait
is bounded."""
from __future__ import annotations

import contextlib
import dataclasses
import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest
from numpy.testing import assert_array_equal, assert_equal  # loading it starts a subprocess

from metrideck.errors import DsoError, FlukeRejected, ScopeBusy, ScopeTimeout
from metrideck.instruments.fluke import Fluke123, remote
from metrideck.instruments.fluke import link as link_module
from metrideck.instruments.fluke.link import Reply, SerialLink, worst_case_s
from metrideck.instruments.fluke.remote import ServiceFlukeLink
from metrideck.instruments.fluke.sim123 import fake_link
from metrideck.service import client as client_module
from metrideck.service import launch
from metrideck.service import protocol as protocol_module
from metrideck.service.client import RemoteTransport
from metrideck.service.endpoint import Endpoint, remove_endpoint, write_endpoint
from metrideck.service.protocol import recv_msg, send_msg

from . import test_slots
from .conftest import connect, wait_until
from .test_slots import Bg, expected_setup_after_123_ps, holder_name, names

rig, no_link_pauses = test_slots.rig, test_slots.no_link_pauses      # its fixtures, the second autouse

OLD_SERVICE = ("the running MetriDeck service is older than this MetriDeck; restart it "
               "(metrideck service --stop)")
H_PUBLIC = {"id": 1, "name": "H", "pid": 99, "kind": "client", "share": False}


@pytest.fixture(autouse=True)
def never_the_real_service(tmp_path, monkeypatch):
    """No test here may find the user's own service, or start one."""
    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))

    def popen(*args, **kwargs):
        raise AssertionError("a test tried to start a real service")

    monkeypatch.setattr(launch.subprocess, "Popen", popen)


@pytest.fixture
def meters():
    """`meters(**kw)` is `Fluke123.connect` (shared, by default); every meter is closed at teardown."""
    opened = []

    def make(**kw):
        kw.setdefault("share", True)
        kw.setdefault("name", "test")
        meter = Fluke123.connect(**kw)
        opened.append(meter)
        return meter

    yield make
    for meter in opened:
        meter.close()


class StubService:
    """A service of its own making. `protocol2`: its status says it speaks protocol 2; without that it
    answers exactly as a protocol-1 service does. `stall_at`: the request of that connection (counted from
    1) is never answered. A second lifetime `hello` is queued behind the first, for ever."""

    def __init__(self, directory, *, protocol2=False, stall_at=None):
        self.directory = directory
        self.protocol2, self.stall_at = protocol2, stall_at
        self.requests: list[dict] = []
        self.stalled = threading.Event()
        self.holder: dict | None = None
        self._socks: list[socket.socket] = []
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.ep = Endpoint(port=self._listener.getsockname()[1], token="stub", pid=os.getpid())
        write_endpoint(self.ep, directory)
        threading.Thread(target=self._accept, daemon=True).start()

    def hellos(self) -> list[str]:
        return [r["name"] for r in self.requests if r["op"] == "hello"]

    def _accept(self):
        count = 0
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            count += 1
            self._socks.append(sock)
            threading.Thread(target=self._serve, args=(sock, count), daemon=True).start()

    def _status(self) -> dict:
        v1 = {"usb": "open", "resource": None, "waiting": [], "clients": [H_PUBLIC],
              "holder": {**H_PUBLIC, "since": 0.0, "activity": None}}
        if not self.protocol2:
            return v1
        hantek = {key: v1[key] for key in ("usb", "resource", "holder", "waiting")}
        return {**v1, "protocol": 2, "instruments": {"hantek": hantek}}

    def _serve(self, sock, number):
        try:
            header, _ = recv_msg(sock)
            self.requests.append(header)
            if number == self.stall_at:
                self.stalled.set()
            elif header["op"] == "subscribe":
                send_msg(sock, {"ok": True})
                send_msg(sock, {"event": "status", "status": self._status()})
            elif header["op"] == "hello" and self.holder is None:
                self.holder = header
                send_msg(sock, {"ok": True, "client_id": number})
            elif header["op"] == "hello":
                send_msg(sock, {"waiting": H_PUBLIC})
            while sock.recv(4096):          # until the client goes
                pass
        except OSError:
            pass

    def close(self):
        remove_endpoint(self.directory, pid=self.ep.pid)     # or the session's cleanup tries to stop it
        for sock in (self._listener, *self._socks):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()


@pytest.fixture
def stub(tmp_path):
    made = []

    def make(**kw):
        service = StubService(tmp_path, **kw)
        made.append(service)
        return service

    yield make
    for service in made:
        service.close()


@pytest.fixture
def starts(monkeypatch):
    """`start_service` calls, none of which starts anything."""
    calls = []

    def start_service(*args, **kwargs):
        calls.append(args)
        raise AssertionError("no service may be started here")

    monkeypatch.setattr(launch, "start_service", start_service)
    return calls


def assert_same_capture(a, b):
    (cap_a, settings_a), (cap_b, settings_b) = a, b
    assert settings_a == settings_b
    assert (cap_a.triggered, cap_a.fresh) == (cap_b.triggered, cap_b.fresh)
    assert list(cap_a.traces) == list(cap_b.traces)
    for channel in cap_a.traces:
        assert_equal(dataclasses.asdict(cap_a.traces[channel]),
                     dataclasses.asdict(cap_b.traces[channel]))


def timed(fn):
    """How long `fn` took, on a thread of its own so that a wait that never ends fails the test."""
    started = time.monotonic()
    Bg(fn).get(8)
    return time.monotonic() - started


# ---- the same meter, through the service ----------------------------------------------------------

def test_fluke123_through_service_matches_direct(rig, meters, starts):
    meter = meters()
    with Fluke123.open(None, fake=True) as direct:
        assert_same_capture(meter.capture("AB"), direct.capture("AB"))
        assert_same_capture(meter.capture("A", minmax=True), direct.capture("A", minmax=True))
        assert (meter.identity, meter.firmware) == (direct.identity, direct.firmware)
        assert meter.readings() == direct.readings()
        assert meter.status() == direct.status()
        assert meter.setup() == direct.setup()
        assert_array_equal(meter.screenshot(), direct.screenshot())
    assert rig.meter_status()["holder"] is None and starts == []


def test_load_setup_through_service_sends_the_block_unchanged(rig, meters, tmp_path):
    block = rig.port.setup
    meter = meters()
    path = meter.save_setup(tmp_path / "bench")
    rig.port.setup = b""
    meter.load_setup(path)
    # Nodes 17 and 27 come back bumped: the 123 rewrites them on every `PS` (F5a), so the stored block is
    # compared byte for byte against the uploaded block with that transformation applied - the exact
    # structure, order and duplicate ids included (N3), as common.md does on the 123.
    assert rig.port.setup == expected_setup_after_123_ps(block) and "PS" in rig.port.log


def test_power_off_through_service(rig, meters):
    meter = meters()
    meter.status()
    meter.power_off()
    assert rig.port.log[-1] == "GD" and rig.port.ignored == []
    assert rig.port.is_open is False                    # the service has closed the port
    assert rig.meter_status()["state"] == "closed"


def test_identity_is_fetched_once_and_only_when_asked_for(rig, meters):
    meter = meters()
    assert rig.port.opens == 0                          # connecting never touches the meter
    assert meter.identity == rig.port.identity and meter.firmware == "V02.04"
    assert rig.port.opens == 1
    sent = len(rig.port.log)
    assert meter.identity == rig.port.identity and len(rig.port.log) == sent


def test_service_link_describes_the_slot(rig):
    link = ServiceFlukeLink.connect(rig.ep, "fluke123-2", name="L", share=True)
    try:
        assert link.model == "fluke123" and link.transport.protocol == 2
        assert rig.port2.opens == 0
        assert rig.status()["clients"][0]["instrument"] == "fluke123-2"
    finally:
        link.close()
    wait_until(lambda: rig.status()["clients"] == [])


def test_service_link_refuses_the_hantek_without_taking_its_lock(rig):
    holder = rig.scope("H")                             # a lifetime holder of the Hantek
    got = Bg(lambda: ServiceFlukeLink.connect(rig.ep, "hantek", name="L"))
    with pytest.raises(DsoError, match="not a Fluke"):
        got.get(3)
    assert rig.status()["waiting"] == []
    holder.close()


def test_unknown_instrument_is_refused_by_name(rig, meters, starts):
    with pytest.raises(DsoError, match="no instrument named 'fluke9'"):
        meters(instrument="fluke9")


def test_connect_fake_is_the_local_simulation(starts):
    with Fluke123.connect(fake=True, fake_mode="trend") as meter:
        assert meter.trend_active() and meter.firmware == "V02.04"
    assert starts == []


# ---- old services, rejections ---------------------------------------------------------------------

def test_old_service_refuses_instrument_cleanly(stub, starts):
    old = stub()
    other = connect(old.ep)                             # another client holds its Hantek
    send_msg(other, {"op": "hello", "token": "stub", "name": "H", "kind": "client", "share": False})
    assert recv_msg(other)[0]["ok"]
    try:
        got = Bg(lambda: Fluke123.connect("fluke123", name="new"))
        with pytest.raises(DsoError) as info:
            got.get(2)
        assert str(info.value) == OLD_SERVICE
        assert old.hellos() == ["H"] and starts == []   # never sent a hello: no lock was asked for
    finally:
        other.close()


def test_service_link_says_lost_connection_when_nothing_answers():
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))                         # bound, never listening
    try:
        ep = Endpoint(port=dead.getsockname()[1], token="x", pid=1)
        with pytest.raises(DsoError, match="^lost connection to the scope service"):
            ServiceFlukeLink.connect(ep, "fluke123", name="L")
    finally:
        dead.close()


@pytest.mark.parametrize("cancel", [False, True])
def test_lost_connection_is_retried_once_unless_cancelled(monkeypatch, cancel):
    event = threading.Event()
    ensured, tried = [], []

    def ensure_service(directory=None, **kw):
        ensured.append(1)
        return Endpoint(1, "t", 1)

    def lost(cls, ep, instrument, **kw):
        tried.append(instrument)
        if cancel:
            event.set()
        raise DsoError("lost connection to the scope service: gone")

    monkeypatch.setattr(launch, "ensure_service", ensure_service)
    monkeypatch.setattr(ServiceFlukeLink, "connect", classmethod(lost))
    with pytest.raises(DsoError, match="^cancelled$" if cancel else "^lost connection"):
        Fluke123.connect(cancel=event)
    assert len(tried) == len(ensured) == (1 if cancel else 2)


def test_connect_passes_its_arguments_on(monkeypatch):
    seen = {}

    def link(cls, ep, instrument, **kw):
        seen.update(kw, instrument=instrument)
        raise DsoError("enough")

    monkeypatch.setattr(launch, "ensure_service", lambda directory=None, **kw: Endpoint(1, "t", 1))
    monkeypatch.setattr(ServiceFlukeLink, "connect", classmethod(link))
    on_wait = print
    with pytest.raises(DsoError, match="enough"):
        Fluke123.connect("fluke123-2", name="N", kind="gui", share=True, wait_s=4.0, on_wait=on_wait,
                         expect_port="COM7")
    assert seen == {"instrument": "fluke123-2", "name": "N", "kind": "gui", "share": True, "wait_s": 4.0,
                    "on_wait": on_wait, "cancel": None, "on_socket": None, "expect_port": "COM7"}


def test_connect_closes_the_link_it_cannot_use(monkeypatch):
    closed = []

    class Stranger:
        model = "other"
        identity = "FLUKE 192B;V01.00"

        def close(self):
            closed.append(1)

    monkeypatch.setattr(launch, "ensure_service", lambda directory=None, **kw: Endpoint(1, "t", 1))
    monkeypatch.setattr(ServiceFlukeLink, "connect", classmethod(lambda cls, ep, instrument, **kw: Stranger()))
    with pytest.raises(DsoError, match="not as a Fluke 123"):
        Fluke123.connect()
    assert closed == [1]


def test_connect_expecting_another_port_is_refused(rig, meters, starts):
    for expect in (None, "com6"):
        assert meters(expect_port=expect).identity.startswith("FLUKE 123")
    with pytest.raises(DsoError, match="is on COM6 in the running service, not COM7"):
        meters(expect_port="COM7")
    with pytest.raises(DsoError, match="is on COM6 in the running service, not COM7"):
        ServiceFlukeLink.connect(rig.ep, "fluke123", name="L", expect_port="COM7")
    assert rig.meter_status()["holder"] is None and starts == []


def test_flukerejected_reraised_with_all_fields(rig, meters):
    meter = meters()
    link = ServiceFlukeLink.connect(rig.ep, "fluke123", name="L", share=True)
    try:
        with pytest.raises(FlukeRejected) as info:
            link.exchange("QS 3", Reply.SETUP)          # an empty register
        e = info.value
        assert (e.command, e.ack, e.error_word) == ("QS 3", 2, 0)
        assert "present state" in e.explanation
        assert str(e) == f"Fluke QS 3 rejected (acknowledge 2): {e.explanation}"
        assert link.exchange("IS", Reply.LINE) == b"13416"      # the connection is still good
    finally:
        link.close()
    with pytest.raises(FlukeRejected) as info:
        meter.setup(3)
    assert info.value.explanation == "setup register 3 is empty"


# ---- the link's calls -----------------------------------------------------------------------------

class RecordingTransport:
    def __init__(self):
        self.calls = []

    def _request(self, header, payload=b"", *, deadline_s=None):
        self.calls.append((header, payload, deadline_s))
        return {"ok": True, "identity": "FLUKE 123;V9"}, b"data"


def test_each_op_sends_its_request_budget():
    transport = RecordingTransport()
    transport.features = ["single_resend"]
    link = ServiceFlukeLink(transport, "fluke123")
    assert link.exchange("IS", Reply.LINE) == b"data"
    link.exchange("QW 11", Reply.BLOCKS, retry_rejected=True)
    link.exchange("QP 0,0", Reply.SCREEN)
    link.exchange("AS", Reply.ACK, timeout_s=30)
    link.exchange("QW 11", Reply.BLOCKS, single_resend=True)
    assert link.identity == "FLUKE 123;V9" and link.identity == "FLUKE 123;V9"
    link.program_setup(b"block")
    link.settle_command("DS")
    link.resync()
    link.power_off()
    assert [(h["op"], budget) for h, _, budget in transport.calls] == [
        ("fluke_exchange", worst_case_s(Reply.LINE)), ("fluke_exchange", worst_case_s(Reply.BLOCKS)),
        ("fluke_exchange", worst_case_s(Reply.SCREEN)), ("fluke_exchange", worst_case_s(Reply.ACK, 30)),
        ("fluke_exchange", worst_case_s(Reply.BLOCKS)),
        ("fluke_identity", remote.IDENTITY_BUDGET_S), ("fluke_program_setup", remote.PROGRAM_SETUP_BUDGET_S),
        ("fluke_settle_command", remote.SETTLE_COMMAND_BUDGET_S), ("fluke_resync", remote.RESYNC_BUDGET_S),
        ("fluke_power_off", remote.POWER_OFF_BUDGET_S)]
    budgets = [budget for _, _, budget in transport.calls]
    assert budgets[2] > budgets[0] and budgets[3] > budgets[0]     # a longer reply deadline, a longer budget
    assert transport.calls[1][0] == {"op": "fluke_exchange", "command": "QW 11", "reply": "BLOCKS",
                                     "timeout_s": None, "retry_rejected": True}
    assert transport.calls[4][0]["single_resend"] is True and "single_resend" not in transport.calls[1][0]
    assert [p for h, p, _ in transport.calls if h["op"] == "fluke_program_setup"] == [b"block"]
    assert transport.calls[7][0] == {"op": "fluke_settle_command", "command": "DS"}


@pytest.mark.parametrize("command", [b"IS", b"IS\r", "is", "I", "ISX", "IS\r", "IS\nGD", "", " IS", 5, None])
def test_exchange_refuses_bytes_and_malformed_commands_locally(command):
    transport = RecordingTransport()
    with pytest.raises(ValueError):
        ServiceFlukeLink(transport, "fluke123").exchange(command, Reply.ACK)
    assert transport.calls == []


@pytest.mark.parametrize("method, command", [("reset", "RI"), ("default_setup", "DS")])
def test_reset_and_default_setup_use_settle_command(method, command):
    link = fake_link()
    settled = []
    link.settle_command = settled.append
    with Fluke123(link) as meter:
        getattr(meter, method)()
    assert settled == [command]


def test_serial_link_hold_takes_nothing():
    link = fake_link()
    try:
        with link.hold():
            with link.hold(wait_s=0.5):
                assert link.exchange("IS", Reply.LINE) == b"13416"
    finally:
        link.close()


class HeldLink:
    """A simulated meter's link that says when it is held."""

    def __init__(self, **kw):
        self.link = fake_link(**kw)
        self.events: list = []

    def __getattr__(self, name):
        return getattr(self.link, name)

    def exchange(self, command, reply, **kw):
        self.events.append(command)
        return self.link.exchange(command, reply, **kw)

    @contextlib.contextmanager
    def hold(self, wait_s=None):
        self.events.append(("hold", wait_s))
        try:
            yield
        finally:
            self.events.append("release")


def outermost_holds(events):
    """The commands sent under each outermost hold, and those sent under none."""
    depth, groups, loose = 0, [], []
    for event in events:
        if event == "release":
            depth -= 1
        elif isinstance(event, tuple):
            if depth == 0:
                groups.append([])
            depth += 1
        else:
            (groups[-1] if depth else loose).append(event)
    assert depth == 0
    return groups, loose


@pytest.mark.parametrize("job, first, count", [
    (lambda m: m.capture("AB"), ["IS", "QW 11", "QW 21", "QS"], 4),
    (lambda m: m.readings(["A.main", "B.main"]), ["QM 11", "QM 21"], 2),
    (lambda m: m.readings(), ["QM 13", "QM 11"], 5),                    # TrendPlot test, then the readings
    (lambda m: m.clock(), ["RD", "RT", "RD"], 3),
    (lambda m: m.sync_clock(), ["RD", "RT", "RD"], 5),                  # then WD and WT
])
def test_multi_command_jobs_are_held(job, first, count):
    link = HeldLink()
    with Fluke123(link) as meter:
        job(meter)
    groups, loose = outermost_holds(link.events)
    assert loose == [] and len(groups) == 1
    assert groups[0][:len(first)] == first and len(groups[0]) == count


def test_capture_stops_at_the_first_bad_trace():
    link = HeldLink(mode="trend")                       # input A's min/max record is then the TrendPlot
    with Fluke123(link) as meter:
        with pytest.raises(DsoError, match="TrendPlot is on"):
            meter.capture("AB", minmax=True)
    assert outermost_holds(link.events) == ([["IS", "QW 10"]], [])     # B is not downloaded after that


def test_single_commands_are_not_held(tmp_path):
    link = HeldLink(mode="trend")
    with Fluke123(link) as meter:
        meter.trend("A")
        meter.setup()
        meter.status()
        meter.reading("A.main")
        meter.load_setup(meter.save_setup(tmp_path / "s"))
        meter.screenshot()
        with pytest.raises(ValueError):
            meter.readings(["A.nothing"])               # refused before the meter is taken
    assert outermost_holds(link.events)[0] == []


def test_fluke123_hold_is_a_null_context_without_a_link_hold():
    class Bare:
        model = "fluke123"

        def close(self):
            pass

    with Fluke123(Bare()).hold(wait_s=1):
        pass


# ---- locks ----------------------------------------------------------------------------------------

def test_connect_takes_no_lock_and_reads_no_identity(rig, starts):
    holder = rig.fluke("A", share=False)
    got = Bg(lambda: Fluke123.connect("fluke123", name="B", share=True))
    meter = got.get(2)
    try:
        assert rig.meter_status()["waiting"] == [] and rig.port.opens == 0
        busy = []

        def hold():
            with pytest.raises(ScopeBusy) as info:
                with meter.hold(wait_s=0.5):
                    pass
            busy.append(info.value)

        assert 0.4 < timed(hold) < 3
        assert busy[0].holder["name"] == "A" and rig.port.opens == 0
        holder.close()

        def take():                                     # the connection is still good
            with meter.hold(wait_s=5):
                assert holder_name(rig.meter_status()) == "B"

        Bg(take).get(8)
        assert rig.meter_status()["holder"] is None
    finally:
        meter.close()


def test_hold_wait_passes_through_link(rig, meters):
    holder = rig.fluke("A", share=False)
    meter = meters(wait_s=1.5)

    def hold(**kw):
        with pytest.raises(ScopeBusy) as info:
            with meter.hold(**kw):
                pass
        assert info.value.holder["name"] == "A"

    assert 0.4 < timed(lambda: hold(wait_s=0.5)) < 1.3
    assert 1.4 < timed(hold) < 4                        # no argument: the connection's wait_s
    holder.close()


def test_transport_hold_sends_wait_s_only_when_given(rig, monkeypatch):
    sent = []
    real = client_module.send_msg

    def send(sock, header, payload=b""):
        sent.append(header)
        real(sock, header, payload)

    monkeypatch.setattr(client_module, "send_msg", send)
    transport = RemoteTransport.connect(rig.ep, name="T", share=True)
    try:
        assert {"protocol", "instrument"} & set(sent[0]) == set()       # a protocol-1 hello, as before
        with transport.hold():
            pass
        with transport.hold(wait_s=2.5):
            with transport.hold(wait_s=9):              # inner levels talk to nobody
                pass
    finally:
        transport.close()
    assert [h for h in sent if h["op"] == "acquire"] == [{"op": "acquire"}, {"op": "acquire", "wait_s": 2.5}]


def test_capture_sequence_not_interleaved(rig, meters, monkeypatch):
    first, second = meters(name="first"), meters(name="second")
    first.status()                                      # the port is open: its own IS is out of the way
    gated, gate = threading.Event(), threading.Event()
    real = first._link.exchange

    def exchange(command, reply, **kw):
        if command == "QW 11":                          # the IS of the capture has been answered
            gated.set()
            assert gate.wait(20), "the test never opened the gate"
        return real(command, reply, **kw)

    monkeypatch.setattr(first._link, "exchange", exchange)
    mark = len(rig.port.log)
    try:
        capture = Bg(lambda: first.capture("A"))
        assert gated.wait(10)
        readings = Bg(lambda: second.readings(["A.main"]))
        wait_until(lambda: names(rig.meter_status()["waiting"]) == ["second"] or readings.done.is_set())
        assert readings.still_running(), "the readings came between IS and QW 11"
    finally:
        gate.set()
    capture.get()
    assert readings.get()["A.main"] is not None
    assert rig.port.log[mark:] == ["IS", "QW 11", "QS", "QM 11"]


# ---- deadlines ------------------------------------------------------------------------------------

def test_default_screen_survives_long_transfer(rig, meters, monkeypatch):
    # The plan's 15 s screen against a 3 s socket timeout, scaled down (controller ruling, Task 3 review):
    # a 1.5 s screen against a 0.3 s socket timeout proves the same thing, five times over.
    monkeypatch.setattr(client_module, "_MIN_SOCKET_TIMEOUT_S", 0.1)    # the socket timeout is then 0.3 s
    meter = meters(share=False)                         # a lifetime client: its plain requests have a deadline
    meter._link.transport.timeout_ms = 100
    meter.status()
    chunks = 247                                        # the 7903 bytes of the screen, 32 at a time
    rig.port.pace_s = 1.5 / chunks
    started = time.perf_counter()
    screen = meter.screenshot()
    assert time.perf_counter() - started >= 1.4
    assert screen.shape == (240, 240) and screen.any()


def test_queued_then_stalled_op_times_out(rig, monkeypatch):
    monkeypatch.setattr(remote, "RESYNC_BUDGET_S", 1.0)
    monkeypatch.setattr(client_module, "_MIN_SOCKET_TIMEOUT_S", 0.5)
    holder = rig.fluke("A")
    send_msg(holder, {"op": "acquire"})
    assert recv_msg(holder)[0]["ok"]
    waits = []
    link = ServiceFlukeLink.connect(rig.ep, "fluke123", name="B", share=True, on_wait=waits.append)
    try:
        rig.port.arm("ID")                              # the transaction will never finish
        stalled = Bg(link.resync)
        wait_until(lambda: names(rig.meter_status()["waiting"]) == ["B"])
        assert stalled.still_running(1.6)               # queued for longer than its budget: still waiting
        assert [w["name"] for w in waits] == ["A"]
        started = time.monotonic()
        send_msg(holder, {"op": "release"})
        assert recv_msg(holder)[0]["ok"]
        with pytest.raises(ScopeTimeout, match="fluke_resync"):
            stalled.get(5)
        assert 0.9 < time.monotonic() - started < 3
        assert rig.port.entered.is_set()
        assert holder_name(rig.meter_status()) == "B"   # the service is still at it
        with pytest.raises(DsoError, match="^lost connection"):
            link.resync()                               # the client dropped its connection
    finally:
        rig.port.gate.set()
        link.close()
    wait_until(lambda: rig.meter_status()["holder"] is None, timeout=10)


def test_reset_settles_and_resyncs_in_service(rig, meters, monkeypatch):
    monkeypatch.setattr(link_module, "_SETTLE_S", 0.5)
    rig.port.reset_resets_baud = True
    first, second = meters(name="first"), meters(name="second")
    first.status()
    mark = len(rig.port.log)
    reset = Bg(first.reset)
    wait_until(lambda: "RI" in rig.port.log)            # fluke_settle_command is sent, and under way
    sock = first._link.transport._sock
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    sock.close()
    with pytest.raises(DsoError, match="^lost connection"):
        reset.get(5)
    assert Bg(second.status).get(10).on                 # a plain IS, at the speed the service left it at
    sent = rig.port.log[mark:]
    assert sent[0] == "RI" and "ID" in sent[1:] and sent[-1] == "IS"
    assert rig.port.meter_baud == rig.port.baudrate == 19200
    assert rig.port.opens == 1


@contextlib.contextmanager
def scripted_service(script):
    """A transport whose other end is `script(sock)`, run once the first request has arrived."""
    ours, theirs = socket.socketpair()
    done = threading.Event()

    def serve():
        recv_msg(theirs)
        script(theirs, done)
        done.wait(20)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield RemoteTransport(ours, 10, None)           # a client that does not queue, as a lifetime one
    finally:
        done.set()
        thread.join(5)
        ours.close()
        theirs.close()


def test_request_deadline_runs_from_the_started_frame(monkeypatch):
    monkeypatch.setattr(client_module, "_MIN_SOCKET_TIMEOUT_S", 0.2)

    def script(sock, done):
        done.wait(0.6)                                  # longer than the socket timeout: still queued
        send_msg(sock, {"started": True})
        done.wait(0.6)                                  # and again, within the budget
        send_msg(sock, {"ok": True, "n": 1})

    with scripted_service(script) as transport:
        assert Bg(lambda: transport._request({"op": "x"}, deadline_s=1.5)).get(5)[0] == {"ok": True, "n": 1}


@pytest.mark.parametrize("sent", [b"", bytes(5)], ids=["nothing", "half a frame"])
def test_request_past_its_deadline_drops_the_connection(monkeypatch, sent):
    monkeypatch.setattr(client_module, "_MIN_SOCKET_TIMEOUT_S", 20.0)

    def script(sock, done):
        send_msg(sock, {"started": True})
        sock.sendall(sent)

    with scripted_service(script) as transport:
        request = Bg(lambda: transport._request({"op": "fluke_x"}, deadline_s=0.5))
        with pytest.raises(ScopeTimeout, match="did not finish fluke_x within 0.5 s"):
            request.get(5)
        with pytest.raises(DsoError, match="^lost connection"):
            transport._request({"op": "x"})


def test_a_deadline_that_dropped_the_connection_says_the_session_is_over(monkeypatch):
    """The caller is handed the timeout its own budget means - that is what a budget is for. What it cannot
    see from that exception is that the socket went with it, so whoever works through this connection, a
    log for one, needs to be able to tell that asking again is not on the table. An instrument that did not
    answer over a connection that is still there is the other case, and stays that one's failure."""
    monkeypatch.setattr(client_module, "_MIN_SOCKET_TIMEOUT_S", 20.0)

    def script(sock, done):
        send_msg(sock, {"started": True})

    with scripted_service(script) as transport:
        assert transport.lost is None
        request = Bg(lambda: transport._request({"op": "fluke_exchange"}, deadline_s=0.4))
        with pytest.raises(ScopeTimeout, match="did not finish fluke_exchange within 0.4 s"):
            request.get(5)
        assert transport.lost and "fluke_exchange" in transport.lost


def test_a_connection_that_is_still_there_is_not_reported_lost():
    """A meter that did not answer, over a connection that is fine: the service answered, so this is one
    transaction's failure and the connection goes on being used."""

    def script(sock, done):
        send_msg(sock, {"started": True})
        send_msg(sock, {"ok": False, "error": "ScopeTimeout", "message": "the meter did not answer the IS"})
        recv_msg(sock)                                  # the next request, on the same live connection
        send_msg(sock, {"ok": True})

    with scripted_service(script) as transport:
        with pytest.raises(ScopeTimeout, match="did not answer"):
            transport._request({"op": "fluke_exchange"}, deadline_s=5.0)
        assert transport.lost is None
        assert transport._request({"op": "x"})[0] == {"ok": True}


def frame(header: dict, payload: bytes = b"") -> bytes:
    """One frame as it goes over the wire."""
    ours, theirs = socket.socketpair()
    with ours, theirs:
        send_msg(ours, header, payload)
        ours.shutdown(socket.SHUT_WR)
        out = bytearray()
        while chunk := theirs.recv(65536):
            out += chunk
    return bytes(out)


def test_a_reply_that_trickles_past_the_deadline_is_refused(monkeypatch):
    """Each piece arrives well within the time that was left when the first one did."""
    monkeypatch.setattr(client_module, "_MIN_SOCKET_TIMEOUT_S", 20.0)
    data = frame({"ok": True}, bytes(300))
    pieces = [data[:4], data[4:-200], data[-200:-100], data[-100:]]

    def script(sock, done):
        send_msg(sock, {"started": True})
        for piece, gap in zip(pieces, (0.15, 0.2, 0.2, 0.2)):     # the last one at 0.75 s of a 0.6 s budget
            done.wait(gap)
            with contextlib.suppress(OSError):
                sock.sendall(piece)

    with scripted_service(script) as transport:
        request = Bg(lambda: transport._request({"op": "fluke_x"}, deadline_s=0.6))
        with pytest.raises(ScopeTimeout, match="did not finish fluke_x within 0.6 s"):
            request.get(5)
        with pytest.raises(DsoError, match="^lost connection"):
            transport._request({"op": "x"})


class TimedSocket:
    """`recv` hands out one piece of a frame per call, and takes `step_s` of simulated time to do it."""

    def __init__(self, pieces, step_s):
        self.pieces, self.step_s = list(pieces), step_s
        self.now = 100.0
        self.timeouts: list[float] = []

    def settimeout(self, value):
        self.timeouts.append(value)

    def recv(self, n):
        self.now += self.step_s
        piece = self.pieces.pop(0)
        if len(piece) > n:
            self.pieces.insert(0, piece[n:])
        return piece[:n]


def timed_socket(monkeypatch, step_s):
    data = frame({"ok": True}, bytes(30))
    sock = TimedSocket([data[:8], data[8:-30], data[-30:-10], data[-10:]], step_s)
    monkeypatch.setattr(protocol_module, "time", SimpleNamespace(perf_counter=lambda: sock.now))
    return sock


def test_each_receive_of_a_frame_gets_only_the_time_left(monkeypatch):
    sock = timed_socket(monkeypatch, 1.0)
    assert protocol_module.recv_msg(sock, deadline=110.0) == ({"ok": True}, bytes(30))
    assert sock.timeouts == [10.0, 9.0, 8.0, 7.0]


def test_a_frame_whose_last_bytes_come_late_is_refused(monkeypatch):
    sock = timed_socket(monkeypatch, 1.0)
    with pytest.raises(socket.timeout):
        protocol_module.recv_msg(sock, deadline=103.5)          # the fourth receive returns at 104
    assert sock.pieces == []


def test_nothing_more_is_received_once_the_deadline_has_passed(monkeypatch):
    sock = timed_socket(monkeypatch, 1.0)
    with pytest.raises(socket.timeout):
        protocol_module.recv_msg(sock, deadline=101.5)
    assert len(sock.pieces) == 2 and all(t > 0 for t in sock.timeouts)   # never a non-blocking socket


def test_a_frame_without_a_deadline_is_received_as_before(monkeypatch):
    sock = timed_socket(monkeypatch, 1000.0)
    assert protocol_module.recv_msg(sock) == ({"ok": True}, bytes(30))
    assert sock.timeouts == []


# ---- direct -----------------------------------------------------------------------------------------

def test_direct_refused_while_service_holds_port(rig, meters, monkeypatch, starts):
    opened = []
    monkeypatch.setattr(Fluke123, "open", classmethod(lambda cls, port, **kw: opened.append(port) or "meter"))
    meter = meters()
    with meter.hold():
        meter._link.exchange("IS", Reply.LINE)
        for port in ("COM6", "com6", "\\\\.\\COM6"):
            with pytest.raises(ScopeBusy) as info:
                Fluke123.connect(direct=True, port=port)
            assert "fluke123" in str(info.value) and "COM6" in str(info.value)
            assert info.value.holder["name"] == "test"
    assert opened == []
    assert Fluke123.connect(direct=True, port="COM9") == "meter"        # not the service's port
    assert rig.slot.idle_close() is True
    assert Fluke123.connect(direct=True, port="COM6") == "meter"        # the slot has let go of it
    assert opened == ["COM9", "COM6"] and starts == []


def test_direct_without_a_service_opens_the_port(monkeypatch, starts):
    opened = []
    monkeypatch.setattr(Fluke123, "open", classmethod(lambda cls, port, **kw: opened.append(port) or "meter"))
    assert Fluke123.connect(direct=True, port="COM6") == "meter"
    assert opened == ["COM6"] and starts == []


def test_direct_without_a_port_is_refused(starts):
    with pytest.raises(ValueError, match="serial port"):
        Fluke123.connect(direct=True)


def test_direct_serial_link_still_checks_the_identity(monkeypatch):
    link = fake_link()
    try:
        link.identity = "FLUKE 192B;V01.00"
        with pytest.raises(DsoError, match="not as a Fluke 123"):
            Fluke123(link)
        assert isinstance(link, SerialLink) and not hasattr(link, "model")
    finally:
        link.close()


# ---- cancelling a connect -------------------------------------------------------------------------

@pytest.mark.parametrize("stalled_connection", [1, 2, 3], ids=["discovery", "probe", "hello"])
def test_connect_cancel_at_each_stage(stub, starts, stalled_connection):
    service = stub(protocol2=True, stall_at=stalled_connection)
    cancel, socks = threading.Event(), []
    connecting = Bg(lambda: Fluke123.connect(name="C", cancel=cancel, on_socket=socks.append))
    assert service.stalled.wait(5)
    assert connecting.still_running(0.05)
    started = time.monotonic()
    cancel_now(cancel, socks)
    with pytest.raises(DsoError) as info:
        connecting.get(5)
    assert str(info.value) == "cancelled" and time.monotonic() - started < 2
    time.sleep(0.3)
    assert len(service.requests) == stalled_connection  # no retry, no further poll
    assert len(socks) == stalled_connection and all(s.fileno() == -1 for s in socks)
    assert starts == []
    ops = [(r["op"], r.get("protocol")) for r in service.requests]
    assert ops == [("subscribe", None), ("subscribe", 2), ("hello", 2)][:stalled_connection]


def cancel_now(cancel, socks):
    """As an owner does it: the event first, then every socket it was given."""
    cancel.set()
    for sock in list(socks):
        sock.close()


@pytest.mark.parametrize("connect_with", [
    lambda ep, **kw: ServiceFlukeLink.connect(ep, "fluke123", name="C", **kw),
    lambda ep, **kw: RemoteTransport.connect(ep, name="C", instrument="fluke123", protocol=2, **kw),
], ids=["link", "transport"])
def test_cancel_a_hello_queued_for_the_meter(rig, connect_with):
    holder = rig.fluke("A", share=False)
    cancel, socks = threading.Event(), []
    connecting = Bg(lambda: connect_with(rig.ep, cancel=cancel, on_socket=socks.append))
    wait_until(lambda: names(rig.meter_status()["waiting"]) == ["C"])
    cancel_now(cancel, socks)
    with pytest.raises(DsoError, match="^cancelled$"):
        connecting.get(5)
    wait_until(lambda: rig.meter_status()["waiting"] == [])     # the service has taken it out of the queue
    assert holder_name(rig.meter_status()) == "A"
    holder.close()


def test_socket_registered_after_cancel_is_closed_at_once(stub):
    service = stub(protocol2=True)
    for attempt in (
            lambda **kw: launch.fetch_status(service.ep, protocol=2, **kw),
            lambda **kw: RemoteTransport.connect(service.ep, name="late", **kw),
            lambda **kw: ServiceFlukeLink.connect(service.ep, "fluke123", name="late", **kw),
            lambda **kw: Fluke123.connect(name="late", **kw)):
        cancel, socks = threading.Event(), []

        def late(sock):
            cancel.set()                                # cancelled while this socket was being made
            socks.append(sock)

        with pytest.raises(DsoError, match="^cancelled$"):
            attempt(cancel=cancel, on_socket=late)
        assert len(socks) == 1 and socks[0].fileno() == -1
    time.sleep(0.2)
    assert service.requests == []                       # nothing was ever sent


def test_cancel_set_beforehand_does_nothing_at_all(stub, starts):
    service = stub(protocol2=True)
    cancel, socks = threading.Event(), []
    cancel.set()
    for attempt in (
            lambda **kw: launch.fetch_status(service.ep, **kw),
            lambda **kw: launch.find_service(**kw),
            lambda **kw: launch.ensure_service(**kw),
            lambda **kw: RemoteTransport.connect(service.ep, name="x", **kw),
            lambda **kw: Fluke123.connect(**kw),
            lambda **kw: Fluke123.connect(direct=True, port="COM6", **kw)):
        with pytest.raises(DsoError, match="^cancelled$"):
            attempt(cancel=cancel, on_socket=socks.append)
    assert socks == [] and starts == [] and service.requests == []


def test_cancel_before_starting_a_service(monkeypatch, starts):
    cancel = threading.Event()

    def no_endpoint(directory=None):
        cancel.set()                                    # cancelled during discovery
        return None

    monkeypatch.setattr(launch, "read_endpoint", no_endpoint)
    with pytest.raises(DsoError, match="^cancelled$"):
        launch.ensure_service(cancel=cancel)
    assert starts == []


def test_cancel_ends_the_wait_for_a_starting_service(monkeypatch):
    spawned, polls = [], []
    cancel = threading.Event()
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(launch, "read_endpoint", lambda directory=None: polls.append(1))
    connecting = Bg(lambda: Fluke123.connect(cancel=cancel))
    wait_until(lambda: len(polls) >= 3)                 # one before the start, then it polls
    cancel.set()
    with pytest.raises(DsoError, match="^cancelled$"):
        connecting.get(2)
    seen = len(polls)
    time.sleep(0.3)
    assert len(polls) == seen and len(spawned) == 1


def test_cancel_checked_before_each_discovery_poll(monkeypatch):
    cancel = threading.Event()
    polls = []

    def poll(directory=None):
        polls.append(1)
        cancel.set()
        return None

    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(launch, "read_endpoint", poll)
    with pytest.raises(DsoError, match="^cancelled$"):
        launch.start_service(cancel=cancel)
    assert len(polls) == 1


def test_connect_reports_every_socket(rig, meters, starts):
    socks = []
    meter = meters(cancel=threading.Event(), on_socket=socks.append)
    assert len(socks) == 3                              # discovery, the version probe, hello
    assert socks[-1] is meter._link.transport._sock


@pytest.mark.parametrize("features, sent", [(["single_resend"], True), ([], False)],
                         ids=["new service", "old service"])
def test_single_resend_is_sent_only_to_a_service_that_offers_it(features, sent):
    """An older protocol-2 service ignores the flag and would send the command once: it is not sent there, and the
    download goes out as it did before the flag (no resend, no retry flag)."""
    transport = RecordingTransport()
    transport.features = features
    ServiceFlukeLink(transport, "fluke199c").exchange("QW 11", Reply.BLOCKS, single_resend=True)
    header = transport.calls[0][0]
    assert ("single_resend" in header) is sent
    assert header["retry_rejected"] is False
