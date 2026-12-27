"""A port that is open as a terminal of the MetriDeck window, for what no description file describes (yet).

What somebody types is sent as it is, once, and whatever comes is shown. MetriDeck asks nothing by itself, does not know what
is switched on there, and makes nothing safe. The port belongs to the connection that has opened it, and is closed with it.

A board of the instrument list only lends its port (`auxio.loan`): what was typed there is on record, and whoever needs the
port to make the board safe takes it back."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

from ..auxio.address import Table
from ..auxio.client import _request
from ..auxio.messages import Message, Messages
from ..auxio.modbus import ModbusLink
from ..auxio.profile import IoProfile, Settings
from ..auxio.registers import check_place, check_words
from ..auxio.stream import Stream, open_stream
from ..auxio.typed import check_line
from ..errors import DsoError, ExchangeFailed, Interrupted
from ..instruments.registry import InstrumentConfig, _valid_port, normalize_port
from ..transport import parse_tcp_address
from .boards import _what_fits, _whole, _word, _words
from .client import RemoteTransport
from .endpoint import Endpoint
from .slots import InstrumentSlot
from .stopped import Had

log = logging.getLogger("metrideck.service")

FEATURE = "bare_port"
_SLICE_S = 0.05                 # so long it is waited for more, before somebody looks whether that is a whole line
_QUIET_S = 0.1                  # half a line is shown once nothing has followed for so long,
_AT_MOST_S = 1.0                # ...and in any case after this
_LONGEST = 1000                 # characters of one message
_WAIT_S = 10.0                  # for each request: opening takes longest
_PORTS = {"text": 5025, "modbus": 502}      # of an address that names none


@dataclass(frozen=True)
class PortSettings:
    """`endpoint`: a port of this computer (`COM7`), or an address (`192.168.1.5:5025`). `end_of_line`: what is sent after each
    line, and where one ends that comes; empty: nowhere. `dtr`: None is as the system does it."""

    kind: Literal["text", "modbus"]
    endpoint: str
    baudrate: int = 9600
    parity: str = "none"
    stopbits: int = 1
    dtr: bool | None = None
    end_of_line: str = "\n"


def checked(settings: PortSettings) -> PortSettings:
    """The same, with the port or address as MetriDeck writes it. `ValueError`: there can be no such port."""
    for name, choices in (("kind", ("text", "modbus")), ("parity", ("none", "even", "odd")), ("stopbits", (1, 2)),
                          ("dtr", (None, True, False)), ("end_of_line", ("\n", "\r\n", "\r", ""))):
        if (value := getattr(settings, name)) not in choices:
            raise ValueError(f"{name}: {value!r} is none of {', '.join(map(repr, choices))}")
    if isinstance(settings.baudrate, bool) or not isinstance(settings.baudrate, int) or settings.baudrate < 50:
        raise ValueError(f"baudrate: {settings.baudrate!r} is no number from 50 on")
    text = settings.endpoint.strip() if isinstance(settings.endpoint, str) else ""
    if not text:
        raise ValueError("which one? It needs a port or an address")
    kind, place = where(text, _PORTS[settings.kind])
    if kind not in ("port", "tcp") or len(text.split()) > 1:
        raise ValueError(f"{text} is neither a port nor an address")
    return replace(settings, endpoint=normalize_port(text) if kind == "port" else place)


def where(endpoint: str, default_port: int = _PORTS["text"]) -> tuple[str, str]:
    """The same for each way to write a place: a serial `port`, host and port (`tcp`), or a whole `host`, if an instrument is
    addressed by VISA, which may use any port there."""
    text = endpoint.strip()
    if "::" in text and "://" not in text and not text.startswith("["):
        first, *rest = text.split("::")
        if first.upper().startswith("ASRL"):
            name = first[4:]
            return "port", _real(f"COM{name}" if name.isdigit() else name)
        if first.upper().startswith("TCPIP") and rest:
            host = rest[0].casefold()
            return ("tcp", f"{host}:{rest[1]}") if len(rest) == 3 and rest[2].upper() == "SOCKET" else ("host", host)
        return "other", text.casefold()
    if _valid_port(normalize_port(text)):
        return "port", _real(text)
    host, port = parse_tcp_address(text, default_port)
    return "tcp", f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _real(port: str) -> str:
    name = normalize_port(port)
    return os.path.realpath(name) if name.startswith("/") else name


def _same(a: tuple[str, str], b: tuple[str, str]) -> bool:
    if a == b:
        return True
    kinds = {a[0]: a[1], b[0]: b[1]}
    return kinds.keys() == {"host", "tcp"} and kinds["tcp"].rpartition(":")[0].strip("[]") == kinds["host"].strip("[]")


def profile_for(settings: PortSettings, board: IoProfile | None = None) -> IoProfile:
    """A description with nothing in it. `board`: whose port that is; what its file says about it is known, then."""
    over_tcp, modbus = where(settings.endpoint)[0] == "tcp", settings.kind == "modbus"
    connection = ("modbus-tcp" if over_tcp else "modbus-rtu") if modbus else "tcp" if over_tcp else "serial"
    chosen: dict[str, Any] = {"baudrate": settings.baudrate, "parity": settings.parity, "stopbits": settings.stopbits,
                              "dtr": settings.dtr, "eol": settings.end_of_line}
    if board is not None and board.connection.startswith("modbus") == modbus:
        return replace(board, connection=connection, settings=replace(board.settings, **chosen))
    return IoProfile(id="port", display_name=settings.endpoint, connection=connection, settings=Settings(**chosen), outputs={},
                     inputs={}, reads=(), actions={}, identify=None, keepalive=None, error=None, safe=None, source="",
                     fingerprint="")


class BarePort:
    """It is open once it is there. `messages`: what has gone and come. `why_closed`: why it is not open any more. Safe for
    threads."""

    def __init__(self, profile: IoProfile, connect: Callable[[], Stream]) -> None:
        self.profile, self.messages, self.why_closed = profile, Messages(), ""
        self._over, self._ending, self._talking = threading.Event(), threading.Lock(), threading.Lock()
        self._link: ModbusLink | None = None
        self._stream: Stream | None = None
        if profile.connection.startswith("modbus"):
            link = self._link = ModbusLink(profile, connect)
            link.trace = lambda way, text: self.messages.add(way, text, "typed", link.about)
            link.hurry = link.cancel_read = self._over.is_set
            link.only_connect()
        else:
            self._stream = connect()
        self._thread = threading.Thread(target=self._run, name="scope-service-terminal", daemon=True)
        self._thread.start()

    # ---- its end -----------------------------------------------------------------------------------------------
    def close(self, why: str) -> None:
        """Return only once the stream has closed."""
        self.leave(why)
        self._thread.join()

    def leave(self, why: str) -> None:
        """The same, but nobody waits for it."""
        with self._ending:
            if not self.why_closed:
                self.why_closed = why
                self.messages.add("!", why, "connect")
        self._over.set()

    def _run(self) -> None:
        try:
            if self._stream is not None:
                self._keep_reading(self._stream)
            self._over.wait()
        except ExchangeFailed as exc:
            self.leave(exc.why)
        finally:
            with self._talking:
                (self._link or self._stream).close()

    def check_open(self) -> None:
        if self.why_closed:
            raise DsoError(f"not sent: {self.why_closed}")

    # ---- text --------------------------------------------------------------------------------------------------
    def _keep_reading(self, stream: Stream) -> None:
        end, rest, begun, heard = self.profile.settings.eol.encode(), b"", 0.0, 0.0
        while not self._over.is_set():
            data, now = stream.read(_SLICE_S), time.perf_counter()
            if data:
                *lines, left = (rest + data).split(end) if end else (rest + data,)
                begun, heard, rest = begun if rest and not lines else now, now, left
                for line in lines:
                    self._has_come(line)
                time.sleep(0.001)                       # (one that never stops talking holds up nobody else)
            if rest and (now - heard >= _QUIET_S or now - begun >= _AT_MOST_S or len(rest) >= _LONGEST):
                self._has_come(rest, "no line end")
                rest = b""

    def _has_come(self, data: bytes, about: str = "") -> None:
        text = data.decode("utf-8", "backslashreplace")
        pieces = [text[n:n + _LONGEST] for n in range(0, len(text) or 1, _LONGEST)]
        for piece in pieces[:-1]:
            self.messages.add("<", piece, "typed", "goes on")
        self.messages.add("<", pieces[-1], "typed", about)

    def send(self, line: str) -> None:
        with self._talking:
            self.check_open()
            self.messages.add(">", line, "typed")
            try:
                self._stream.write((line + self.profile.settings.eol).encode())
            except ExchangeFailed as exc:
                self.leave(exc.why)
                raise DsoError(f"it may not have been sent: {exc.why}") from exc

    # ---- Modbus ------------------------------------------------------------------------------------------------
    def registers(self, device: int, table: Table, address: int, count: int) -> list[int]:
        return self._exchange(lambda link: link.read_raw(device, table, address, count))

    def write_register(self, device: int, table: Table, address: int, words: list[int]) -> None:
        self._exchange(lambda link: link.write_raw(device, table, address, words, self.check_open))

    def _exchange(self, what: Callable[[ModbusLink], Any]) -> Any:
        with self._talking:
            self.check_open()
            try:
                return what(self._link)
            except Interrupted as exc:
                raise DsoError(f"not sent: {self.why_closed}") from exc
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    self.leave(exc.why)
                else:
                    self.messages.add("!", exc.why, "typed", exc.wanted)
                raise


# ---- in the service --------------------------------------------------------------------------------------------------------
OpenPort = Callable[[IoProfile, str, InstrumentConfig | None], Stream]      # (how, where, the board whose port that is)


def open_real_port(profile: IoProfile, endpoint: str, _board: InstrumentConfig | None) -> Stream:
    return open_stream(profile, endpoint)


def open_no_port(_profile: IoProfile, endpoint: str, _board: InstrumentConfig | None) -> Stream:
    """For a service whose instruments are simulated."""
    raise ExchangeFailed(f"{endpoint} was not opened: the instruments here are simulated, and no real port is touched", kind="lost")


@dataclass(eq=False)
class _Open:
    """One that is open, or is just being opened (then there is no `port` yet). `board`: the slot whose port that is."""

    endpoint: str
    board: InstrumentSlot | None = None
    port: BarePort | None = None
    given_up: str = ""
    program: int = 0
    stopping: bool = False
    connecting: threading.Lock = field(default_factory=threading.Lock)

    def leave(self, why: str) -> None:
        self.given_up = self.given_up or why
        if self.port is not None:
            self.port.leave(why)

    def close(self, why: str) -> None:
        self.leave(why)
        with self.connecting:                   # also when open has the OS handle but has not published it yet
            if self.port is not None:
                self.port.close(why)


class BarePorts:
    """Those of all windows. `lock` guards the slots, and what is in here."""

    def __init__(self, lock: Any, slots: Callable[[], Mapping[str, InstrumentSlot]], on_change: Callable[[], None],
                 open_port: OpenPort = open_real_port, refused: Callable[[int], str] = lambda pid: "") -> None:
        self._lock, self._slots, self._on_change, self._open_port = lock, slots, on_change, open_port
        self._open: list[_Open] = []
        self._refused = refused
        self.ops = {"port_open": self._open_one, "port_send": self._send, "port_watch": self._watch, "port_close": self._close,
                    "port_registers": self._registers, "port_write_register": self._write_register}

    def endpoints(self) -> list[str]:
        """With the lock held."""
        return [this.endpoint for this in self._open]

    def serial(self) -> list[str]:
        return [endpoint for endpoint in self.endpoints() if where(endpoint)[0] == "port"]

    def leave(self, slot: InstrumentSlot) -> None:
        """That instrument has its port from now on. With the lock held, so nobody waits here until the port is free."""
        for this in self._open:
            if this.board is None and _same(where(this.endpoint), where(slot.config.endpoint)):
                this.leave(f"{slot.config.id} has its port now")

    def stop_program(self, pid: int) -> list[Had]:
        """With the service lock. Block further sends now. Board recovery runs alongside supply shutdown."""
        had = []
        for this in self._open:
            if this.program == pid and not this.given_up:
                this.leave("the window was stopped")
                if this.board is not None:
                    this.stopping = True
                    had.append(Had(this.board.config.id, this.board.board, "", True, this.close))
        return had

    def shutdown(self) -> list[_Open]:
        """With the service lock. The boards take their own ports back."""
        for this in self._open:
            this.leave("the MetriDeck service is stopping")
        return [this for this in self._open if this.board is None]

    def gone(self, conn: Any) -> None:
        """The window is done with it, or its connection has ended."""
        this, conn.port = conn.port, None
        if this is None:
            return
        if this.board is not None and not this.stopping:
            this.board.board.loan.end("it was closed", of=this.close)
        this.close("it was closed")
        with self._lock:
            self._open.remove(this)
        self._on_change()

    # ---- what the window asks: each gets the connection, the request and its payload -----------------------------
    def _open_one(self, conn: Any, h: dict, _payload: bytes):
        if not conn.apart or conn.port is not None:
            raise DsoError("a terminal needs one connection for each port, and that is for no instrument")
        try:
            settings = PortSettings(**h.get("settings", {}))
        except TypeError as exc:
            raise DsoError(f"these are no settings of a port: {exc}") from None
        with self._lock:
            if why := self._refused(conn.program):
                raise DsoError(why)
            this, settings = self._reserved(settings, h.get("instrument"))
            this.program = conn.program
            conn.port = this
        try:
            if this.board is not None:
                this.board.board.loan.begin("the MetriDeck window", this.close, pid=conn.client.pid,
                                            cancelled=lambda: this.given_up)
            with this.connecting:
                if this.given_up:
                    raise DsoError(this.given_up)
                self._connect(this, settings)
        except BaseException:
            self.gone(conn)
            raise
        log.info("%s (PID %s) has %s open as a terminal", conn.client.name, conn.client.pid, conn.port.endpoint)
        self._on_change()
        return {"ok": True, "endpoint": conn.port.endpoint}, b""

    def _reserved(self, settings: PortSettings, instrument: object) -> tuple[_Open, PortSettings]:
        if instrument is None:
            settings = checked(settings)
            self._check_free(settings.endpoint)
            self._open.append(this := _Open(settings.endpoint))
            return this, settings
        slot = self._slots().get(instrument) if isinstance(instrument, str) else None
        if slot is None or slot.retiring:
            raise DsoError(f"no instrument named {instrument!r}")
        if slot.board is None:
            raise DsoError(f"{instrument} is no I/O board: there is no terminal for it")
        settings = checked(replace(settings, endpoint=slot.config.endpoint))
        this = _Open(settings.endpoint, slot)
        self._open.append(this)
        return this, settings

    def _connect(self, this: _Open, settings: PortSettings) -> None:
        profile = profile_for(settings, None if this.board is None else this.board.board.profile)
        config = None if this.board is None else this.board.config
        try:
            this.port = BarePort(profile, lambda: self._open_port(profile, settings.endpoint, config))
        except ExchangeFailed as exc:
            taken = any(word in exc.why.casefold() for word in ("denied", "busy", "exclusively lock"))
            raise DsoError(exc.why + ": another program may have it open" * taken) from exc
        if this.given_up:                                               # (somebody has needed it meanwhile)
            this.port.close(this.given_up)

    def _check_free(self, endpoint: str) -> None:
        here = where(endpoint)
        for ident, slot in self._slots().items():
            if _same(where(slot.config.endpoint), here):
                raise DsoError(f"{endpoint} belongs to the instrument {ident}" if slot.board is None else
                               f'{endpoint} belongs to {ident}: use "Terminal only" there')
        if any(_same(where(other), here) for other in self.endpoints()):
            raise DsoError(f"{endpoint} is open as a terminal already")

    @staticmethod
    def _of(conn: Any) -> BarePort:
        if conn.port is None:
            raise DsoError("this connection has no port open")
        return conn.port.port

    @staticmethod
    def _about_to_send(conn: Any, what: str) -> None:
        """It goes into the log, and what it may do to a board of the list on record."""
        this = conn.port
        this.port.check_open()
        if this.board is not None:
            this.board.board.loan.before_typing(of=this.close)
        log.info("%s: %s (PID %s) typed %s", this.endpoint, conn.client.name, conn.client.pid, what)

    def _send(self, conn: Any, h: dict, _payload: bytes):
        port, line = self._of(conn), _word(h, "line")
        check_line(line, port.profile)
        self._about_to_send(conn, repr(line))
        port.send(line)
        return {"ok": True}, b""

    def _watch(self, conn: Any, h: dict, _payload: bytes):
        port = self._of(conn)
        closed = port.why_closed                                # (first: then the message about that is there, too)
        messages, missed = port.messages.after(_whole(h, "after"))
        return {"ok": True, "missed": missed, "closed": closed}, _what_fits(messages)

    def _registers(self, conn: Any, h: dict, _payload: bytes):
        port = self._of(conn)
        place = _whole(h, "device"), _word(h, "table"), _whole(h, "address"), _whole(h, "count")
        check_place(port.profile, *place)
        return {"ok": True}, json.dumps(port.registers(*place)).encode("utf-8")

    def _write_register(self, conn: Any, h: dict, _payload: bytes):
        port, words = self._of(conn), _words(h)
        device, table, address = _whole(h, "device"), _word(h, "table"), _whole(h, "address")
        check_place(port.profile, device, table, address, max(1, len(words)))
        check_words(table, words)
        self._about_to_send(conn, f"{table} {address} = {words}, device {device}")
        port.write_register(device, table, address, words)
        return {"ok": True}, b""

    def _close(self, conn: Any, _h: dict, _payload: bytes):
        self.gone(conn)
        return {"ok": True}, b""


# ---- in the window ---------------------------------------------------------------------------------------------------------
class BarePortClient:
    """The port is open once this is there. `instrument`: the board of the list whose port that is (then its address counts).
    `closed`: why it is not open any more, as `watch` has heard. Used from one thread, but for `abort`."""

    def __init__(self, settings: PortSettings, instrument: str | None = None, *, name: str = "MetriDeck",
                 service: Endpoint | None = None) -> None:
        from . import launch

        self.closed = ""
        self._remote = RemoteTransport.connect(service or launch.ensure_service(), name=name, kind="gui", share=True, protocol=2,
                                               extra={"no_instrument": True}, hello_deadline_s=_WAIT_S)
        try:
            if FEATURE not in self._remote.features:
                raise DsoError("the running MetriDeck service is older than this program: stop it (metrideck service --stop), and "
                               "try again")
            self.endpoint: str = self._ask("port_open", settings=asdict(settings), instrument=instrument)[0]["endpoint"]
        except BaseException:
            self._remote.close(total_s=1.0)
            raise

    def _ask(self, op: str, **fields: Any) -> tuple[dict, bytes]:
        return _request(self._remote, op, _WAIT_S, fields)

    def send(self, line: str) -> None:
        self._ask("port_send", line=line)

    def watch(self, after: int) -> tuple[list[Message], int]:
        """The messages after that number, and how many of them are no longer kept."""
        head, payload = self._ask("port_watch", after=after)
        self.closed = head["closed"]
        return [Message(**message) for message in json.loads(payload)], head["missed"]

    def registers(self, device: int, table: Table, address: int, count: int) -> list[int]:
        return json.loads(self._ask("port_registers", device=device, table=table, address=address, count=count)[1])

    def write_register(self, device: int, table: Table, address: int, words: list[int]) -> None:
        self._ask("port_write_register", device=device, table=table, address=address, words=list(words))

    def close(self) -> None:
        """The port is free afterwards."""
        try:
            self._ask("port_close")
        finally:
            self._remote.close(total_s=1.0)

    def abort(self) -> None:
        """At once, from any thread. The service sees that nobody is there any more, and closes the port."""
        self._remote.abort()
