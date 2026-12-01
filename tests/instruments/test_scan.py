"""`registry.scan`, `SerialLink.identify_only`, and the registry lock that keeps a scan off the service's ports.

Every test has its own registry and service folder. No serial port is real: each "COM port" is a simulated
Fluke 123 (or a stand-in for something else). Concurrency is staged with `threading.Event` gates, and every
wait is bounded."""
from __future__ import annotations

import functools
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from freescope.errors import DsoError
from freescope.fake import FakeTransport
from freescope.instruments import registry
from freescope.instruments.fluke import link as link_module
from freescope.instruments.fluke.link import SerialLink
from freescope.instruments.fluke.sim123 import FakeFluke123Port
from freescope.instruments.registry import Found, add_instrument, load_instruments, remove_instrument, scan
from freescope.service import launch, server
from freescope.service.client import RemoteTransport
from freescope.service.server import ScopeService

from service import test_slots
from service.conftest import call, raw_client, wait_until
from service.test_slots import Bench, Bg, MeterPort, exchange, ok

no_link_pauses = test_slots.no_link_pauses          # autouse here too


@pytest.fixture(autouse=True)
def no_retry_pauses(monkeypatch):
    monkeypatch.setattr(link_module, "_RETRY_PAUSES_S", (0.0, 0.0, 0.0))

IDENTITY = FakeFluke123Port().identity
LOCKED = ("the instrument list is locked by another FreeScope program (a scan?); "
          "try again when it has finished")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No test sees the user's registry, service or serial ports, or starts a service."""
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(tmp_path / "instruments.json"))
    monkeypatch.setenv("FREESCOPE_SERVICE_DIR", str(tmp_path / "svc"))
    (tmp_path / "svc").mkdir()

    def refuse(*args, **kwargs):
        raise AssertionError(f"a test reached the real system: {args}")

    monkeypatch.setattr(launch, "start_service", refuse)
    monkeypatch.setattr(link_module, "_open_serial", refuse)
    monkeypatch.setattr("serial.tools.list_ports.comports", refuse)


def silent_port() -> FakeFluke123Port:
    """Nothing that answers on it."""
    return FakeFluke123Port(powered_off=True)


class Ports:
    """The computer's serial ports, and the `open_port` a scan is given."""

    def __init__(self, **ports):
        self.ports = ports
        self.opened: list[str] = []
        self.failures: dict[str, Exception] = {}
        self.entered = threading.Event()            # an open has been asked for
        self.gate: threading.Event | None = None    # set to hold every open until it is set

    def names(self) -> list[str]:
        return list(self.ports)

    def open(self, name, baud, *, timeout, write_timeout):
        self.opened.append(name)
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(20), "the test never opened the gate"
        if name in self.failures:
            raise self.failures[name]
        port = self.ports[name]
        port.is_open, port.baudrate, port.timeout, port.write_timeout = True, baud, timeout, write_timeout
        return port

    def scan(self, **kwargs):
        kwargs.setdefault("list_ports", self.names)
        return scan(open_port=self.open, **kwargs)


# ---- identify_only --------------------------------------------------------------------------------------

def one_link(port) -> SerialLink:
    def open_port(*args, **kwargs):
        return port

    return SerialLink("COM6", open_port=open_port)


def test_identify_only_never_sends_pc_and_closes():
    port = FakeFluke123Port()
    assert one_link(port).identify_only(1.5) == IDENTITY
    assert port.log == ["ID"]
    assert b"".join(port.writes) == b"\x1b\x11\x11ID\r"         # ESC, XON, then XON ID: nothing else
    assert port.is_open is False and port.meter_baud == 1200


def test_identify_only_finds_a_meter_at_19200_and_leaves_it_there():
    port = FakeFluke123Port(meter_baud=19200)
    assert one_link(port).identify_only(1.5) == IDENTITY
    assert port.log == ["ID"] and port.meter_baud == 19200 and port.is_open is False


def test_identify_only_tries_1200_then_19200():
    port = silent_port()
    bauds, write = [], port.write

    def recording(data):
        if not bauds or bauds[-1] != port.baudrate:
            bauds.append(port.baudrate)
        return write(data)

    port.write = recording
    assert one_link(port).identify_only(1.5) is None
    assert bauds == [1200, 19200]
    assert port.ignored == ["ID"] and port.log == [] and port.is_open is False
    assert set(b"".join(port.writes)) <= set(b"\x1b\x11ID\r")


def test_identify_only_opens_at_1200_with_the_given_timeout():
    port, opened = FakeFluke123Port(), []

    def open_port(name, baud, **kwargs):
        opened.append((name, baud, kwargs))
        return port

    SerialLink("COM6", open_port=open_port).identify_only(0.7)
    assert opened == [("COM6", 1200, {"timeout": 0.7, "write_timeout": 1})]


@pytest.mark.parametrize("fault, raised", [
    ({"fail_next_write_of": "ID"}, OSError),
    ({"interrupt_at_ack_of": "ID"}, KeyboardInterrupt),
])
def test_identify_only_closes_when_id_raises(fault, raised):
    port = FakeFluke123Port()
    for name, value in fault.items():
        setattr(port, name, value)
    with pytest.raises(raised):
        one_link(port).identify_only(1.5)
    assert port.is_open is False
    assert [line for line in port.log if line != "ID"] == []
    assert b"PC" not in b"".join(port.writes)


def test_identify_only_asks_again_after_a_refusal_and_never_sends_st():
    port = FakeFluke123Port()
    port.reject_next = [1]
    assert one_link(port).identify_only(1.5) == IDENTITY
    assert port.log == ["ID", "ID"] and port.is_open is False


def test_identify_only_that_is_always_refused_is_an_error_and_never_sends_st():
    port = FakeFluke123Port()
    port.reject_next = [1] * 20
    with pytest.raises(DsoError, match="refused ID"):
        one_link(port).identify_only(1.5)
    assert set(port.log) == {"ID"} and port.is_open is False          # ST would clear the meter's error word


class Chatter:
    """A device that never stops sending."""

    def __init__(self):
        self.baudrate, self.timeout, self.write_timeout = 1200, 1.0, 1.0
        self.in_waiting, self.is_open = 0, True

    def write(self, data):
        return len(data)

    def read(self, size=1):
        return b"x" * size

    def reset_input_buffer(self):
        pass

    def close(self):
        self.is_open = False


def test_identify_only_is_bounded_by_its_timeout_on_a_port_that_never_falls_quiet():
    port = Chatter()
    started = time.monotonic()
    assert one_link(port).identify_only(0.2) is None
    assert time.monotonic() - started < 5               # the drain before ID would otherwise run for 60 s
    assert port.is_open is False


# ---- scan -------------------------------------------------------------------------------------------------

def test_scan_finds_fake_fluke():
    ports = Ports(COM3=silent_port(), COM6=FakeFluke123Port())
    assert ports.scan() == [Found("fluke123", "COM6", IDENTITY)]
    assert ports.opened == ["COM3", "COM6"]
    assert not any(port.is_open for port in ports.ports.values())
    assert ports.ports["COM6"].log == ["ID"] and ports.ports["COM6"].meter_baud == 1200
    assert load_instruments() == [registry.HANTEK]      # a scan adds nothing


def test_scan_ignores_other_replies_and_logs_errors_and_silence(caplog):
    other, ninety = FakeFluke123Port(), FakeFluke123Port()
    other.identity, ninety.identity = "ACME 9000;V1", "FLUKE 199C;V07.15"
    ports = Ports(COM1=silent_port(), COM2=other, COM3=silent_port(), COM4=ninety, COM5=FakeFluke123Port())
    ports.failures["COM3"] = PermissionError(13, "Access is denied")
    with caplog.at_level(logging.INFO, logger="freescope"):
        found = ports.scan()
    assert [f.port for f in found] == ["COM5"]
    assert ports.opened == ["COM1", "COM2", "COM3", "COM4", "COM5"]
    assert "COM1" in caplog.text and "ACME 9000" in caplog.text and "Access is denied" in caplog.text


def test_scan_probes_each_port_once_under_its_normal_name():
    ports = Ports(COM6=FakeFluke123Port())
    assert [f.port for f in ports.scan(list_ports=lambda: ["com6", "\\\\.\\COM6", "COM6"])] == ["COM6"]
    assert ports.opened == ["COM6"]


def test_scan_default_lists_the_computers_ports_and_opens_them(monkeypatch):
    ports = Ports(COM9=FakeFluke123Port())
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: [SimpleNamespace(device="com9")])
    monkeypatch.setattr(link_module, "_open_serial", ports.open)
    assert scan() == [Found("fluke123", "COM9", IDENTITY)]


def test_scan_passes_its_timeout_to_each_probe(monkeypatch):
    seen = []
    monkeypatch.setattr(SerialLink, "identify_only", lambda self, timeout_s: seen.append((self.port, timeout_s)))
    Ports(COM6=silent_port()).scan(timeout_s=0.25)
    Ports(COM7=silent_port()).scan()
    assert seen == [("COM6", 0.25), ("COM7", 1.5)]


def test_scan_skips_configured_ports():
    add_instrument("fluke123", "COM6")
    ports = Ports(com6=FakeFluke123Port(), COM7=FakeFluke123Port())
    assert [f.port for f in ports.scan()] == ["COM7"]
    assert ports.opened == ["COM7"] and ports.ports["com6"].writes == []


def test_scan_probes_nothing_if_the_instrument_list_cannot_be_read(tmp_path):
    (tmp_path / "instruments.json").write_text("not json", encoding="utf-8")
    ports = Ports(COM6=FakeFluke123Port())
    with pytest.raises(ValueError, match="instrument list"):
        ports.scan()
    assert ports.opened == []


def test_scan_probes_nothing_if_the_service_does_not_say_which_ports_it_has(monkeypatch):
    monkeypatch.setattr(launch, "find_service", lambda *a, **k: object())
    monkeypatch.setattr(launch, "fetch_status", lambda *a, **k: None)
    ports = Ports(COM6=FakeFluke123Port())
    with pytest.raises(DsoError, match="which ports"):
        ports.scan()
    assert ports.opened == []


def test_scan_beside_an_older_service_probes_the_ports(monkeypatch):
    """An older service knows the Hantek only: it has no serial port."""
    monkeypatch.setattr(launch, "find_service", lambda *a, **k: object())
    monkeypatch.setattr(launch, "fetch_status", lambda *a, **k: {"usb": "closed"})
    ports = Ports(COM6=FakeFluke123Port())
    assert [f.port for f in ports.scan()] == ["COM6"]


# ---- the registry lock ----------------------------------------------------------------------------------

def lock_is_free() -> bool:
    try:
        with registry.registry_lock(wait_s=0):
            return True
    except DsoError:
        return False


@pytest.fixture
def lock_waits(monkeypatch):
    """How long each taking of the registry lock was prepared to wait."""
    waits: list[float] = []
    real = registry._locked

    def locked(path, wait_s):
        waits.append(wait_s)
        return real(path, wait_s)

    monkeypatch.setattr(registry, "_locked", locked)
    return waits


def test_add_remove_and_scan_wait_60_s_for_the_lock(lock_waits):
    add_instrument("fluke123", "COM6")
    remove_instrument("fluke123")
    Ports().scan()
    assert lock_waits == [60.0, 60.0, 60.0]


def test_a_lock_that_stays_taken_is_given_up_after_the_wait_asked_for():
    with registry.registry_lock(wait_s=0):
        started = time.monotonic()
        with pytest.raises(registry.RegistryLocked, match="within 0.2 s"):
            with registry.registry_lock(wait_s=0.2):
                pass
        assert 0.2 <= time.monotonic() - started < 5
    assert lock_is_free()


def test_add_waits_for_running_scan():
    ports = Ports(COM6=FakeFluke123Port())
    ports.gate = threading.Event()
    scanning = Bg(ports.scan)
    try:
        assert ports.entered.wait(10)
        assert not lock_is_free()
        adding = Bg(lambda: add_instrument("fluke123", "COM7"))
        assert adding.still_running()
        assert load_instruments() == [registry.HANTEK]
    finally:
        ports.gate.set()
    assert adding.get(10).port == "COM7"
    assert [f.port for f in scanning.get(10)] == ["COM6"]
    assert lock_is_free()


def test_a_failed_scan_releases_the_lock():
    ports = Ports(COM6=FakeFluke123Port())
    ports.failures["COM6"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        ports.scan()
    assert lock_is_free()


# ---- with the service ------------------------------------------------------------------------------------

class Served:
    """A real service on the test's registry; its meters are those of `bench`, by instrument id."""

    def __init__(self, directory, bench):
        self.bench, self.sockets = bench, []
        self.service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=60, endpoint_dir=directory,
                                    instruments=load_instruments(), open_fluke_link=bench.open,
                                    load_registry=functools.partial(load_instruments, strict=True))
        self.ep = self.service.start()

    def hold(self, instrument="fluke123"):
        sock = raw_client(self.ep, name="holder", share=True, protocol=2, instrument=instrument)
        sock.settimeout(20)
        self.sockets.append(sock)
        ok(call(sock, {"op": "acquire"}))
        return sock

    def reserved(self) -> list[str]:
        return self.service.status_v2()["reserved_ports"]

    def stop(self):
        for port in self.bench.ports.values():          # never leave a gate shut under stop()
            port.gated = None
            port.gate.set()
        for sock in self.sockets:
            sock.close()
        self.service.stop()


@pytest.fixture
def serve(tmp_path):
    made = []

    def make(*idents) -> Served:
        bench = Bench()
        bench.ports = {ident: MeterPort() for ident in idents or ("fluke123",)}
        made.append(Served(tmp_path / "svc", bench))
        return made[-1]

    yield make
    for served in made:
        served.stop()


def test_status_reports_the_ports_of_the_slots(serve):
    add_instrument("fluke123", "COM7", id="second")
    add_instrument("fluke123", "COM6")
    served = serve()
    assert served.reserved() == ["COM6", "COM7"]
    assert launch.fetch_status(served.ep, protocol=2)["reserved_ports"] == ["COM6", "COM7"]
    assert "reserved_ports" not in launch.fetch_status(served.ep)      # protocol 1 is frozen


def test_scan_skips_retiring_slot_port(serve):
    add_instrument("fluke123", "COM6")
    served = serve()
    holder = served.hold()
    ok(exchange(holder, "IS"))                          # the slot has its port open
    remove_instrument("fluke123")
    served.service.reload_instruments()
    assert load_instruments() == [registry.HANTEK]
    assert served.service.status_v2()["instruments"]["fluke123"]["retiring"] is True
    assert served.reserved() == ["COM6"]
    ports = Ports(COM6=FakeFluke123Port(), COM7=FakeFluke123Port())
    assert [f.port for f in ports.scan()] == ["COM7"]
    assert ports.opened == ["COM7"]

    ok(call(holder, {"op": "release"}))                 # now the slot closes its port and goes
    wait_until(lambda: served.reserved() == [])
    assert served.bench.ports["fluke123"].is_open is False
    assert [f.port for f in ports.scan()] == ["COM6", "COM7"]


def test_reserved_ports_include_a_replacement_that_has_no_slot_yet(serve):
    add_instrument("fluke123", "COM6")
    served = serve()
    holder = served.hold()
    remove_instrument("fluke123")
    add_instrument("fluke123", "COM7")                  # same id: its slot waits for the old one to go
    served.service.reload_instruments()
    assert served.service.status_v2()["instruments"]["fluke123"]["port"] == "COM6"
    assert served.reserved() == ["COM6", "COM7"]
    ok(call(holder, {"op": "release"}))
    wait_until(lambda: served.reserved() == ["COM7"])


def gate_publish(served, monkeypatch) -> tuple[threading.Event, threading.Event]:
    """Stop reloads between reading the registry and publishing: (`read`: one is there, the gate to open)."""
    read, gate = threading.Event(), threading.Event()
    publish = served.service._publish_instruments

    def gated(configs):
        read.set()
        assert gate.wait(20), "the test never opened the gate"
        return publish(configs)

    monkeypatch.setattr(served.service, "_publish_instruments", gated)
    return read, gate


def test_reload_holds_registry_lock_until_published(serve, monkeypatch):
    served = serve()                                    # started with no meter
    add_instrument("fluke123", "COM6")
    read, gate = gate_publish(served, monkeypatch)
    reloading = Bg(served.service.reload_instruments)
    ports = Ports(COM6=FakeFluke123Port())
    try:
        assert read.wait(10)
        assert not lock_is_free()

        def remove_then_scan():
            remove_instrument("fluke123")
            return ports.scan()

        scanning = Bg(remove_then_scan)
        assert scanning.still_running()
        assert [c.port for c in load_instruments()[1:]] == ["COM6"] and ports.opened == []
        assert served.reserved() == []                  # and `status` waits for neither lock
    finally:
        gate.set()
    assert reloading.get(10)["added"] == ["fluke123"]
    assert scanning.get(10) == []                       # no longer configured, but reserved: not probed
    assert ports.opened == [] and served.reserved() == ["COM6"]


def test_a_scan_waits_for_a_reload_that_is_publishing(serve, monkeypatch):
    served = serve()
    add_instrument("fluke123", "COM6")
    read, gate = gate_publish(served, monkeypatch)
    reloading = Bg(served.service.reload_instruments)
    ports = Ports(COM7=FakeFluke123Port())
    try:
        assert read.wait(10)
        scanning = Bg(ports.scan)
        assert scanning.still_running() and ports.opened == []
    finally:
        gate.set()
    reloading.get(10)
    assert [f.port for f in scanning.get(10)] == ["COM7"]


def test_reload_waits_2_s_for_the_lock(serve, lock_waits):
    served = serve()
    served.service.reload_instruments()
    assert lock_waits == [2.0]


def test_reload_gives_up_on_a_locked_registry(serve, monkeypatch):
    monkeypatch.setattr(server, "_REGISTRY_LOCK_WAIT_S", 0.2)
    served = serve()
    add_instrument("fluke123", "COM6")
    connection = RemoteTransport.connect(served.ep, name="reloader", share=True, protocol=2)
    try:
        with registry.registry_lock(wait_s=0):
            with pytest.raises(DsoError) as raised:
                connection.reload_instruments()
        assert str(raised.value) == LOCKED
        assert served.reserved() == []                  # nothing was read or changed
        assert connection.reload_instruments()["added"] == ["fluke123"]
    finally:
        connection.close()


def test_reload_that_cannot_make_the_lock_file_says_so(serve, monkeypatch):
    served = serve()

    def broken(*args, **kwargs):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(registry, "_locked", broken)
    with pytest.raises(DsoError, match="not reloaded.*Access is denied"):
        served.service.reload_instruments()


def test_reload_lets_go_of_the_lock_while_retired_slots_close(serve):
    add_instrument("fluke123", "COM6")
    served = serve()
    holder = served.hold()
    ok(exchange(holder, "IS"))
    ok(call(holder, {"op": "release"}))                 # free, with its port open
    port = served.bench.ports["fluke123"]
    port.arm("PC 1200")                                 # closing it stops here
    remove_instrument("fluke123")
    reloading = Bg(served.service.reload_instruments)
    try:
        assert port.entered.wait(10)
        assert reloading.still_running()
        assert lock_is_free()
        assert served.reserved() == ["COM6"]            # until it has closed
    finally:
        port.gate.set()
    assert reloading.get(10)["removed"] == ["fluke123"]
    assert served.reserved() == []


def test_reload_uses_the_lock_of_the_registry_it_was_given(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_REGISTRY_LOCK_WAIT_S", 0.1)
    other = tmp_path / "elsewhere" / "list.json"
    add_instrument("fluke123", "COM6", path=other)
    service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=60, endpoint_dir=tmp_path / "svc",
                           load_registry=functools.partial(load_instruments, other, strict=True),
                           registry_path=other)
    service.start()
    try:
        with registry.registry_lock(other, wait_s=0):
            with pytest.raises(DsoError, match="locked by another"):
                service.reload_instruments()
        assert service.reload_instruments()["added"] == ["fluke123"]
    finally:
        service.stop()
