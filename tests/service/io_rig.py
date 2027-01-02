"""A simulated I/O board behind a real service, in real time, from a description file in a real folder."""
from __future__ import annotations

import contextlib
import json
import os
import select
import socket
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import yaml

from metrideck.auxio.client import IoClient
from metrideck.auxio.controller import BOARDS_FILE, IoController
from metrideck.auxio.profile import IoProfile, load_io_profile
from metrideck.auxio.sim import SimBoard, SimStream
from metrideck.auxio.wire import IO_VERSION
from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError, ExchangeFailed
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import HANTEK, InstrumentConfig, _save, instruments_path, load_instruments
from metrideck.outputs.sim import SimInstrument
from metrideck.service.slots import InstrumentSlot

from auxio.rig import TEXT, RealClock, described
from outputs.rig import Clock

from .conftest import call, connect, hello_header, wait_until

ID = "fixture"


class IoRig:
    """`board`: the one called "fixture". `served`: `TcpBoard` or `PtyBoard`, which the service reaches by itself;
    otherwise the test hands it the connection. `power`: supplies and loads that the service has, too. `changes`: keys of
    the description file."""

    def __init__(self, make_service, tmp_path: Path, text: str = TEXT, *, idle_s: float = 60.0,
                 timer: bool | None = None, served: Callable[..., SimBoard] | None = None,
                 power: dict[str, SimInstrument] | None = None, **changes) -> None:
        self.make_service, self.tmp_path, self.idle_s, self.timer = make_service, tmp_path, idle_s, timer
        self.folder = tmp_path / "profiles"
        self.folder.mkdir(exist_ok=True)
        self.boards: dict[str, SimBoard] = {}
        self.power = power or {}
        self.configs = [HANTEK, *(InstrumentConfig(ident, sim.profile.id, f"COM{20 + n}")
                                  if sim.profile.connection == "serial" else
                                  InstrumentConfig(ident, sim.profile.id, address=f"tcp://127.0.0.1:{5025 + n}")
                                  for n, (ident, sim) in enumerate(self.power.items()))]
        self.clients: list[IoClient] = []
        self.scope = FakeTransport()        # the same one, however often it is opened
        self._served = served
        self.add_file(ID, yaml.safe_dump(described(text, **changes), sort_keys=False) if changes else text)
        self._add(ID, self.described().id, port="COM7")
        REGISTRY.reload()
        self.start()

    # ---- the files, as another program changes them ----------------------------------------------------------
    def add_file(self, name: str, text: str) -> None:
        (self.folder / f"{name}.yaml").write_text(text, "utf-8")

    def edit(self, old: str, new: str, name: str = ID) -> None:
        text = (self.folder / f"{name}.yaml").read_text("utf-8")
        assert old in text
        self.add_file(name, text.replace(old, new))

    def described(self, name: str = ID) -> IoProfile:
        return load_io_profile(self.folder / f"{name}.yaml")

    def _add(self, ident: str, model: str, port: str | None) -> None:
        profile = next(p for p in map(load_io_profile, self.folder.glob("*.yaml")) if p.id == model)
        self.boards[ident] = (self._served or partial(SimBoard, clock=RealClock()))(profile, timer=self.timer)
        address = getattr(self.boards[ident], "address", None)
        address = address and f"tcp://{address}"            # as the instrument list writes it
        config = InstrumentConfig(ident, model, getattr(self.boards[ident], "port", port) if address is None else None,
                                  address)
        self.configs.append(config)
        self.save()

    def save(self) -> None:
        _save(instruments_path(), self.configs[1:])

    def register(self, ident: str, model: str, port: str) -> None:
        self._add(ident, model, port)
        self.service.reload_instruments()

    def remove(self, ident: str = ID) -> None:
        self.configs = [c for c in self.configs if c.id != ident]
        self.save()
        self.service.reload_instruments()

    # ---- the service -----------------------------------------------------------------------------------------
    def start(self) -> None:
        # (the instrument list takes no pseudo-terminal for a serial port)
        load = partial(load_instruments, strict=True) if self._served is None else lambda: list(self.configs)
        clock = Clock()                     # for supplies and loads: their settle times pass at once
        self.service, self.endpoint = self.make_service(
            lambda _res, _ms: self._the_scope(), idle_s=self.idle_s,
            instruments=load_instruments() if self._served is None else load(), load_registry=load,
            open_fluke_link=None if self._served else lambda config: {**self.boards, **self.power}[config.id].connect(),
            engine_options={"clock": clock, "sleep": clock.sleep})

    def _the_scope(self) -> FakeTransport:
        self.scope.closed = False
        return self.scope

    def dies(self) -> None:
        """The service dies without cleaning up, its programs with it; what it wrote stays for the next one."""
        for slot in self.service._slots.values():
            if slot.board is not None:
                slot.board._note._write = None
                slot.board.close()
            if slot.engine is not None:
                slot.engine._on_state = None
                slot.engine.close()
        for c in self.clients:
            c.abort()
        self.service.stop()

    @property
    def board(self) -> SimBoard:
        return self.boards[ID]

    @property
    def slot(self) -> InstrumentSlot:
        return self.service._slots[ID]

    @property
    def io(self) -> IoController:
        return self.slot.board

    def note(self) -> dict:
        path, until = self.tmp_path / BOARDS_FILE, time.monotonic() + 2
        while True:
            try:
                return json.loads(path.read_text("utf-8")) if path.exists() else {}
            except (PermissionError, FileNotFoundError):    # Windows: being replaced this very moment
                if time.monotonic() > until:
                    raise
                time.sleep(0.01)

    # ---- programs --------------------------------------------------------------------------------------------
    def client(self, name: str = "script", *, instrument: str = ID, **kw) -> IoClient:
        self.clients.append(IoClient.connect(self.endpoint, instrument, name=name, **kw))
        return self.clients[-1]

    @contextlib.contextmanager
    def raw(self, **fields):
        """A connection without the client: `send(op, **fields)` gives the reply."""
        s = connect(self.endpoint)
        try:
            reply = call(s, hello_header(self.endpoint, **{"protocol": 2, "instrument": ID, "aux_io": IO_VERSION,
                                                           **fields}))[0]
            assert reply["ok"], reply
            yield lambda op, **more: call(s, {"op": op, **more})[0]
        finally:
            s.close()

    def close_all(self) -> None:
        for c in self.clients:
            with contextlib.suppress(DsoError):
                c.close()
        self.clients.clear()
        wait_until(lambda: not self.service._conns, timeout=10)

    def close(self) -> None:
        for c in self.clients:
            c.abort()
        for board in self.boards.values():
            if hasattr(board, "switch_off"):
                board.switch_off()


class TcpBoard(SimBoard):
    """A simulated board behind a real socket."""

    def __init__(self, profile: IoProfile, *, timer: bool | None = None) -> None:
        super().__init__(profile, clock=RealClock(), timer=timer)
        self._socks: list[socket.socket] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self._listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            self._socks.append(sock)
            threading.Thread(target=self._talk, args=(sock,), daemon=True).start()

    def _talk(self, sock: socket.socket) -> None:
        with contextlib.suppress(OSError, ExchangeFailed), sock:
            _pump(self.connect(), sock.fileno(), lambda: sock.recv(4096), sock.sendall)

    def hangs_up(self) -> None:
        for sock in self._socks:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def switch_off(self) -> None:
        self._listener.close()


class PtyBoard(SimBoard):
    """A simulated board behind a pseudo-terminal, which the service opens like a serial port. Not on Windows."""

    def __init__(self, profile: IoProfile, *, timer: bool | None = None) -> None:
        import tty

        super().__init__(profile, clock=RealClock(), timer=timer)
        self._ours, self._theirs = os.openpty()         # (theirs stays open, so that ours never sees an end)
        tty.setraw(self._theirs)
        self.port = os.ttyname(self._theirs)
        threading.Thread(target=self._talk, daemon=True).start()

    def _talk(self) -> None:
        with contextlib.suppress(OSError, ExchangeFailed):
            _pump(self.connect(), self._ours, lambda: os.read(self._ours, 4096), lambda data: os.write(self._ours, data))

    def switch_off(self) -> None:
        for fd in (self._ours, self._theirs):
            os.close(fd)


def _pump(stream: SimStream, fd: int, receive: Callable[[], bytes], send: Callable[[bytes], object]) -> None:
    while True:
        if select.select([fd], [], [], 0.002)[0]:
            data = receive()
            if not data:
                return
            stream.write(data)
        answer = stream.read(0.0)
        if answer:
            send(answer)
