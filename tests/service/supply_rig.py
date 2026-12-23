"""A simulated supply (or load) behind a real service that switches it only through the engine."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager

from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import HANTEK, InstrumentConfig
from metrideck.outputs import wire
from metrideck.outputs.client import OutputClient
from metrideck.outputs.driver import SupplyDriver
from metrideck.outputs.records import OBLIGATIONS_FILE
from metrideck.outputs.sim import SimInstrument

from outputs.rig import Clock, Pause, caught
from .conftest import call, connect, hello_header, wait_until

ENDPOINT = "tcp://127.0.0.1:5025"
CONTRACT = f"protected_outputs/{wire.PROTECTED_VERSION}"


class Rig:
    """`close()` ends every client the test has left open."""

    def __init__(self, make_service, tmp_path, model: str = "siglent-spd3303x") -> None:
        self.make_service, self.tmp_path = make_service, tmp_path
        self.profile = REGISTRY.get(model).profile
        self.sim = SimInstrument(self.profile)
        self.configs = [HANTEK, InstrumentConfig("psu1", model, address=ENDPOINT)]
        self.clients: list[OutputClient] = []
        self.start()

    def start(self) -> None:
        clock = Clock()                     # its settle times and late-command window pass at once
        self.service, self.endpoint = self.make_service(
            lambda _res, _ms: FakeTransport(), instruments=list(self.configs), load_registry=lambda: list(self.configs),
            open_fluke_link=lambda _config: self.sim.connect(),
            engine_options={"clock": clock, "sleep": clock.sleep})
        self.slot = self.service._slots["psu1"]
        self.engine = self.slot.engine

    def dies(self) -> None:
        """The service dies without cleaning up, its programs with it; its records stay for the next one."""
        self.engine._on_state = None
        self.engine.close()
        for c in self.clients:
            c.abort()
        self.service.stop()

    def close(self) -> None:
        self.sim.hook = None
        for c in self.clients:
            caught(c.close)

    # ---- programs ------------------------------------------------------------------------------------------
    def client(self, name: str = "script", *, gives_up_after: float | None = None, **kw) -> OutputClient:
        """`gives_up_after`: from now on, but not for the connection itself, which a loaded machine takes longer for."""
        self.clients.append(OutputClient.connect(self.endpoint, "psu1", name=name, **kw))
        if gives_up_after is not None:
            self.clients[-1].deadline_s = gives_up_after
        return self.clients[-1]

    def driver(self, name: str = "A") -> SupplyDriver:
        return SupplyDriver(self.profile, self.client(name))

    def hello(self, sock, **fields) -> dict:
        return call(sock, hello_header(self.endpoint, protocol=2, instrument="psu1", **fields))[0]

    @contextmanager
    def raw(self):
        """A session without the client: `send(op, **fields)` gives the reply."""
        s = connect(self.endpoint)
        try:
            reply = self.hello(s, protected_outputs=wire.PROTECTED_VERSION)
            assert reply["ok"], reply
            yield lambda op, **fields: call(s, {"op": op, **fields})[0]
        finally:
            s.close()

    def settled(self) -> None:
        """Every connection has ended, and the service has dealt with that."""
        wait_until(lambda: not self.service._conns, timeout=10)
        for thread in list(self.service._threads):
            if thread.name == "scope-service-conn":
                thread.join(10)

    def forgotten(self, c: OutputClient) -> None:
        wait_until(lambda: c.session not in self.engine._sessions, timeout=5)

    # ---- the service's side --------------------------------------------------------------------------------
    def instead(self, op: str, fn) -> None:
        """`fn(real, conn, header, payload)` handles `op` from now on."""
        real = self.service._ops[op]
        self.service._ops[op] = lambda *args: fn(real, *args)

    @contextmanager
    def held(self, op: str, *, after: bool = False):
        """The service's first `op` waits at the start, or once it is done and before it is answered."""
        pause, real = Pause(), self.service._ops[op]

        def handle(*args):
            if not after:
                pause()
            reply = real(*args)
            if after:
                pause()
            return reply
        self.service._ops[op] = handle
        try:
            yield pause
        finally:
            pause.go.set()
            self.service._ops[op] = real

    def paused_at(self, cmd: str) -> Pause:
        """The first command that starts with `cmd` waits on its way to the instrument."""
        pause = Pause()
        self.sim.hook = lambda sent, _conn: pause() if sent.startswith(cmd) else None
        return pause

    def records(self) -> dict:
        path = self.tmp_path / OBLIGATIONS_FILE
        try:
            return json.loads(path.read_text("utf-8"))
        except (FileNotFoundError, PermissionError):
            return {"(being written)": None} if path.exists() else {}

    def writes(self, cmd: str) -> int:
        return sum(e.kind == "recv" and e.detail == cmd for e in self.sim.trace)


def request(c: OutputClient, op: str, **fields):
    """What the service makes of a request the client itself would not send: its reply, or the exception."""
    return caught(lambda: c._remote._request({"op": op, **fields}, waits=True)[0])


def refused(result, why: str = "") -> None:
    assert isinstance(result, DsoError) and why in str(result), result


def in_time(**late) -> dict:
    """The time fields of a request decided now, except for `late`."""
    now = time.perf_counter()
    return {"decided_at": now, "deadline_at": now + 5, "expires_in": 5.0, **late}


def expired() -> dict:
    now = time.perf_counter()
    return {"decided_at": now - 2.0, "deadline_at": now - 1.0, "expires_in": -1.0}


class Cable:
    """Whether the instrument can be reached."""

    def __init__(self, rig: Rig, monkeypatch) -> None:
        from metrideck.outputs import engine as engine_module

        monkeypatch.setattr(engine_module, "_RETRY_S", (0.02,))
        self.plugged, link = True, rig.engine.link
        real = link._open_transport

        def connect_again():
            if not self.plugged:
                raise DsoError("no route to it")
            return real()

        def hook(_cmd, conn) -> None:
            if not self.plugged:
                conn.lost = True
                raise DsoError("the cable")
        link._open_transport, rig.sim.hook = connect_again, hook
