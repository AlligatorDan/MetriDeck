"""Fixtures for service tests: a ScopeService on a FakeTransport and a raw protocol client."""
from __future__ import annotations

import contextlib
import os
import socket
import time

import pytest
from pyvisa.constants import StatusCode
from pyvisa.errors import VisaIOError

from metrideck.errors import ScopeNotFound, ScopeTimeout
from metrideck.fake import FakeTransport
from metrideck.service.endpoint import Endpoint
from metrideck.service.protocol import recv_msg, send_msg
from metrideck.transport import VisaTransport


def other_pid(offset: int = 0) -> int:
    """A synthetic PID guaranteed not to match this worker's real OS PID (odd, so never a Windows PID)."""
    pid = 994121 + 2 * offset
    while pid == os.getpid():
        pid += 2
    return pid


OTHER_PID = other_pid()


@pytest.fixture(autouse=True)
def own_registry(tmp_path, monkeypatch):
    """A reload takes the registry's lock: no test may reach the user's registry folder."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))


@pytest.fixture
def make_service(tmp_path, monkeypatch):
    """Start ScopeServices (`make_service(factory, **kw)`); every one is stopped at teardown."""
    from metrideck.service.server import ScopeService

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    started = []

    def make(factory, **kw):
        kw.setdefault("idle_s", 60)
        svc = ScopeService(factory, **kw)
        ep = svc.start()
        started.append(svc)
        return svc, ep

    yield make
    for svc in started:
        svc.stop()


@pytest.fixture
def fake_service(make_service):
    fake = FakeTransport()

    def factory(resource, ms):
        fake.closed = False              # (re)opening USB hands out the same simulated scope
        return fake

    service, endpoint = make_service(factory)
    yield service, fake, endpoint


class VisaScope:
    """A simulated Hantek on a simulated USB cable: `open` is a service's `open_transport`, and hands out a real
    `VisaTransport` each time. Unplugged, every connection there was is lost for good, as with pyvisa."""

    def __init__(self, name: str = "USB0::1183::20574::CN1::0::INSTR") -> None:
        self.fake, self.name = FakeTransport(), name
        self.plugged_in = True
        self.opened = 0                 # so many connections were opened
        self.fails: list[str] = []      # the next operation of this kind ("write", "read") is a USB error
        self._generation = 0            # of connections: those before the last unplugging are dead

    def unplug(self) -> None:
        self.plugged_in, self._generation = False, self._generation + 1

    def plug_in(self) -> None:
        self.plugged_in = True

    def open(self, resource: str | None, timeout_ms: int) -> VisaTransport:
        if not self.plugged_in or resource not in (None, self.name):
            raise ScopeNotFound("no Hantek DSO2000 scope found on USB")
        self.opened += 1
        return VisaTransport(_VisaResource(self), timeout_ms)


class _VisaResource:
    def __init__(self, scope: VisaScope) -> None:
        self._scope, self._generation = scope, scope._generation
        self.resource_name, self.timeout = scope.name, 0

    def _reach(self, kind: str) -> FakeTransport:
        if self._generation != self._scope._generation or kind in self._scope.fails:
            with contextlib.suppress(ValueError):
                self._scope.fails.remove(kind)
            raise VisaIOError(StatusCode.error_connection_lost)
        return self._scope.fake

    def write(self, cmd: str) -> None:
        self._reach("write").write(cmd)

    def write_raw(self, data: bytes) -> None:
        self._reach("write").write_raw(data)

    def read_raw(self) -> bytes:
        try:
            return self._reach("read").read_raw()
        except ScopeTimeout as e:
            raise VisaIOError(StatusCode.error_timeout) from e

    def clear(self) -> None:
        self._reach("clear")

    def close(self) -> None:
        pass


@pytest.fixture
def visa_scope():
    return VisaScope()


@pytest.fixture
def make_supply(make_service, tmp_path):
    """`make_supply(model)`: a simulated supply (or load) behind a service of its own."""
    from .supply_rig import Rig

    rigs = []

    def make(model: str = "siglent-spd3303x") -> Rig:
        rigs.append(Rig(make_service, tmp_path, model))
        return rigs[-1]
    yield make
    for r in rigs:
        r.close()


@pytest.fixture
def supply(make_supply):
    return make_supply()


@pytest.fixture
def load(make_supply):
    return make_supply("siglent-sdl1020x")


@pytest.fixture
def board_text():
    """The description file of the board: a test can be run with others, too."""
    from auxio.rig import TEXT

    return TEXT


@pytest.fixture
def make_io(make_service, tmp_path, monkeypatch, board_text):
    """`make_io(**changes)`: a simulated I/O board behind a service, from a description file in a folder of its own."""
    from metrideck.drivers.loader import REGISTRY

    from .io_rig import IoRig

    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(tmp_path / "profiles"))
    rigs = []

    def make(text: str = board_text, **changes) -> IoRig:
        rigs.append(IoRig(make_service, tmp_path, text, **changes))
        return rigs[-1]
    yield make
    for r in rigs:
        r.close()
    monkeypatch.delenv("METRIDECK_PROFILES_DIR")
    REGISTRY.reload()


@pytest.fixture
def io(make_io):
    return make_io()


class Processes:
    """`with as_process(4120):` connections that begin in there come from that process. The service takes it for a living
    one until `as_process.ends(4120)`."""

    def __init__(self, monkeypatch) -> None:
        import os

        from metrideck.service import client, server

        self._pid: int | None = None
        self._living: dict[int, int] = {}           # with a number for each that has had it
        self._os, self._server = os, server
        real_alive = server.process_alive
        monkeypatch.setattr(client, "os", self)
        monkeypatch.setattr(server, "process_alive", lambda pid: pid in self._living or real_alive(pid))

    def __getattr__(self, name: str):
        return getattr(self._os, name)

    def getpid(self) -> int:
        return self._os.getpid() if self._pid is None else self._pid

    @contextlib.contextmanager
    def __call__(self, pid: int):
        if pid and pid != self._os.getpid():
            self._living[pid] = 1
        before, self._pid = self._pid, pid
        try:
            yield
        finally:
            self._pid = before

    def ends(self, pid: int) -> None:
        del self._living[pid]


@pytest.fixture
def as_process(monkeypatch):
    return Processes(monkeypatch)


def call(sock: socket.socket, header: dict, payload: bytes = b"", waits: list | None = None):
    """Send one request; returns (reply header, payload). Interim `waiting` messages go to `waits`."""
    send_msg(sock, header, payload)
    while True:
        reply, data = recv_msg(sock)
        if "waiting" in reply and "ok" not in reply:
            if waits is not None:
                waits.append(reply["waiting"])
            continue
        return reply, data


def hello_header(endpoint: Endpoint, **hello) -> dict:
    h = {"op": "hello", "token": endpoint.token, "name": "test", "pid": 1234, "kind": "client",
         "share": False, "resource": None, "wait_s": None, "timeout_ms": 3000}
    h.update(hello)
    return h


def connect(endpoint: Endpoint) -> socket.socket:
    s = socket.create_connection(("127.0.0.1", endpoint.port), timeout=5)
    return s


def raw_client(endpoint: Endpoint, **hello) -> socket.socket:
    """A connected socket after a successful hello (test helper)."""
    s = connect(endpoint)
    reply, _ = call(s, hello_header(endpoint, **hello))
    assert reply.get("ok"), reply
    return s


def wait_until(pred, timeout: float = 2.0) -> None:
    """Poll a condition the service exposes no event for (state changed on another thread)."""
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.005)


@pytest.fixture
def spawn_env(tmp_path, monkeypatch):
    """Environment for tests that auto-start a real service process (fake scope, headless, short idle).

    Whatever service ends up running in tmp_path is force-stopped at teardown."""
    from metrideck.service import app

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("METRIDECK_SERVICE_EXTRA_ARGS", "--fake --no-tray --idle-minutes 1")
    yield tmp_path
    # a racing spawn may still be starting up (a late instance finds the service gone and starts its own):
    # stop, wait briefly for stragglers, and repeat with a longer grace period only if one reappears
    for attempt in range(5):
        app.main(["--stop", "--force"])
        time.sleep(0.15 if attempt == 0 else 0.5)
        if app.main(["--status"]) != 0:
            break


@pytest.fixture(scope="session", autouse=True)
def _stop_stray_services(tmp_path_factory):
    """Safety net: at session end stop any service whose endpoint lives under the test tmp dirs."""
    yield
    import os

    from metrideck.service import app
    from metrideck.service.endpoint import process_alive, read_endpoint

    base = tmp_path_factory.getbasetemp()
    old = os.environ.get("METRIDECK_SERVICE_DIR")
    try:
        for f in base.rglob("service.json"):
            ep = read_endpoint(f.parent)
            if ep is None or ep.pid == os.getpid() or not process_alive(ep.pid):
                continue
            os.environ["METRIDECK_SERVICE_DIR"] = str(f.parent)
            try:
                app.main(["--stop", "--force"])
            except Exception:  # noqa: BLE001
                pass
            from metrideck.service.launch import find_service
            if find_service(f.parent) is not None:
                import warnings
                warnings.warn(f"a test left a scope service running (endpoint {f}); not killing it",
                              RuntimeWarning)
    finally:
        if old is None:
            os.environ.pop("METRIDECK_SERVICE_DIR", None)
        else:
            os.environ["METRIDECK_SERVICE_DIR"] = old
