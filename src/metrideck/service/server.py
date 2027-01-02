"""ScopeService: the loopback TCP server that owns the scope's USB connection and the meters' serial ports.

One thread per client connection, and one connection per instrument. Every USB operation and the broker's
cleanup run under one USB mutex; inside it each op re-checks that its client still holds the scope, because a
drop or revoke can end a lock while the old holder's op is still in flight. Each configured Fluke meter is an
`InstrumentSlot` with its own lock and I/O mutex (slots.py, which also states the lock order), so a meter
never waits for the scope, nor the scope for a meter. `reload_instruments` changes the set of slots while the
service runs; a slot in use is retired and replaced only once its port has been closed. It answers once that
is done for every slot nobody held, and does not wait for the others.

Protocol 1 sees the Hantek only. Protocol 2 (asked for in `hello` and `subscribe`) sees every instrument.
"""
from __future__ import annotations

import contextlib
import dataclasses
import itertools
import json
import logging
import math
import os
import secrets
import select
import socket
import threading
import time
from collections.abc import Iterable
from concurrent.futures import Future, wait
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..errors import ControlEnded, DsoError, Interrupted, ScopeNotFound, ScopeTimeout, StaleDecision
from ..instruments.fluke.codec import parse_setup
from ..instruments.fluke.link import FlukeLink, Reply, SerialLink
from ..instruments.fluke.profiles import PROFILE_123, PROFILES
from ..instruments.registry import (HANTEK, RELOAD_LOCKED, InstrumentConfig, RegistryLocked, normalize_port,
                                    registry_lock)
from ..outputs.records import ObligationStore, record_key
from ..transport import Transport
from . import bare_port, bench, launch, stopped
from .boards import Boards, UnusableBoard
from .broker import Broker, ClientInfo
from .endpoint import (Endpoint, InstanceLocked, instance_lock, process_alive, remove_endpoint, service_dir,
                       write_endpoint)
from .events import EventHub, Subscriber
from .guard import TransferGuard
from .protocol import (FLUKE_COMMAND, MAX_PAYLOAD, PROTOCOL, drain_payload, error_header, recv_header, recv_msg,
                       recv_payload, send_msg)
from .slots import InstrumentSlot

if TYPE_CHECKING:
    from ..outputs.engine import OutputEngine

log = logging.getLogger("metrideck.service")

_OK = {"ok": True}
_OP_ID_MAX = 64
_URGENT_OPS = frozenset({"out_safe_state", "out_view"})   # all an urgent connection may do
_ENGINE_WAIT_S = 120.0      # the longest the engine is waited for on a program's behalf


def _finite(value: object) -> float | None:
    """A finite number as a float (not a bool, not one too large for a float), or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        v = float(value)
    except OverflowError:
        return None
    return v if math.isfinite(v) else None
# A reload waits this long for its two locks together: its client waits 30 s, and closing ports may take 27.
_REGISTRY_LOCK_WAIT_S = 2.0
# Whoever asks for the status waits 1 s for it, and takes no answer for no service.
_FILES_WAIT_S = 0.3
# A Safe State of the bench that has found a board between two controllers waits this long for the new one, once
# everything else is switched off.
_NEW_CONTROLLER_WAIT_S = 3.0
_SAYS_WHAT_IT_WANTS_S = 0.2

STOPPING_FILE = "stopping.json"        # while stopping: the ports of the meters still being waited for
# Not through fluke_exchange: a setup block, the baud rate, the commands the meter must settle after and
# power off and on. Each has an operation that does the whole job, or is not available through the service.
_RESERVED_COMMANDS = ("PS", "PC", "RI", "DS", "GD", "SO")
# The one command `fluke_exchange` may resend after ESC under `single_resend`: the authorised stop-recording download
# (`QW`). The driver's recording guard decides whether a QW may go out at all; the retry does not. Anything else would
# run twice if its acknowledge were lost, or resend a query the guard did not mean to repeat.
_SINGLE_RESEND_COMMANDS = ("QW",)
# What this service offers beyond protocol 2, said in its hello: `fluke_exchange`'s single resend and a LAN scope's
# command sent when its lock ends, one Safe State for all supplies, loads and I/O boards, stopping a program from the
# window, a port open as a terminal there. A supply or load's hello adds `protected_outputs`.
FEATURES = ["single_resend", "scpi_on_release", "scpi_on_leave", bench.FEATURE, stopped.FEATURE, bare_port.FEATURE]
_ALIVE_EVERY_S = 1.0        # how often it is looked whether a stopped program still runs
_MAX_TIMEOUT_S = 120
# The longest a reload waits for retired slots nobody held to close. Closing the port of a meter that has
# stopped answering takes about 24 s; the client gives up on a reply after 30 s.
_CLOSE_WAIT_S = 27.0


def _answer(answer: Future, read: Callable[[], Any]) -> None:
    try:
        answer.set_result(read())
    except Exception:  # noqa: BLE001 - nobody waits for it in vain
        log.exception("a file could not be read")
        answer.set_result(None)


def _open_serial_link(config: InstrumentConfig):
    """Open the transport link for a configured instrument (YAML/plugin SCPI, OpenLCR, or Fluke)."""
    from ..drivers.loader import REGISTRY

    plugin_link = REGISTRY.open_link(config)
    if plugin_link is not None:
        return plugin_link
    if config.model == "openlcr":
        from ..instruments.openlcr.driver import SerialOpenLcrLink

        link = SerialOpenLcrLink(config.port)
        link.open()
        return link
    link = SerialLink(config.port, profile=PROFILES.get(config.model, PROFILE_123))
    link.open()
    return link


class _Closed(Exception):
    """End this connection (after the reply already sent)."""


class _Conn:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.client: ClientInfo | None = None
        self.timeout_ms = 3000
        self.wait_s: float | None = None
        self.activity: str | None = None
        self.implicit = False          # holds an implicit (per-op) lock
        self.explicit = 0              # outstanding explicit `acquire`s
        self.bye = False               # clean end requested: close after the reply
        self.stop_after = False        # stop the whole service once the reply has been sent
        self.wants_a_stop = False      # it has asked for that: no reason to refuse it to somebody else
        self.release_after_reply = False   # end the lock once the reply is out (its cleanup may take minutes)
        self.slot: InstrumentSlot | None = None     # the meter this connection is for; None: the Hantek, or
        self.apart = False             # ...no instrument at all: a terminal of the window (see bare_port.py)
        self.port = None               # which has this one open
        self.protocol = 1
        self.send_lock = threading.Lock()
        self.activity_pub = float("-inf")   # when this client's activity last went out as an event
        self.prebuf = bytearray()      # bytes the close-watcher read while the client was queued
        self.out_session: str | None = None     # its session with the slot's output engine
        self.out_urgent = False        # a second connection of that session, for a Safe State: never ends it
        self.out_keep = False          # what it switched on stays on, however it ends
        self.io = None                 # the controller of the I/O board it is connected to (see boards.py)
        self.io_session: str | None = None
        self.io_urgent = False         # a connection for one Safe State
        self.io_looks = False          # its program changes nothing: it looks, and may make the board safe
        self.ended = False             # the program has ended its session with the engine or controller, or is gone
        self.next_session: str | None = None    # its program was stopped: what it goes on with from its next request on
        self._why_next = ""            # what that program is told
        self._session_lock = threading.Lock()   # for these three
        self.tells: dict = {}          # what its program has to know with the next answer: its new session
        self.received_at = 0.0         # time.perf_counter() when the request being served was read

    @property
    def program(self) -> int:
        """The process it comes from. Below 0 if that does not say which one it is: then it is known by its connection."""
        return self.client.pid or -self.client.id

    @property
    def session(self) -> str | None:
        """With the engine or controller."""
        return self.next_session or self.out_session or self.io_session

    def gets(self, new_session: Callable[[], str], why: Callable[[], str]) -> bool:
        """Its program is stopped: another session, as whoever stops it ends the one it has. `why`: what the program is told;
        that comes first, so that nothing is done with the new one before. False, and nothing is done, if the program has
        ended its session by itself."""
        with self._session_lock:
            if self.ended:
                return False
            self._why_next, self.next_session = why(), new_session()
            return True

    def goes_on(self) -> str:
        """With a new session, if there is one: why. Only for its own thread: a request goes to its end with the session it
        was begun with."""
        with self._session_lock:
            if self.ended or self.next_session is None:
                return ""
            if self.io is None:
                self.out_session = self.next_session
            else:
                self.io_session = self.next_session
            self.next_session = None
            return self._why_next

    def ends(self) -> None:
        """The program ends its session by itself. Not if that is being ended just now: then it is about the next one."""
        with self._session_lock:
            if self.next_session is not None:
                raise Interrupted("this program was stopped just now")
            self.ended = True

    def goes(self) -> bool:
        """The connection has gone, or the program is done with it. Whether its session has yet to be ended: not if the
        program has done that, or somebody is just stopping it."""
        with self._session_lock:
            its_own, self.ended = not self.ended and self.next_session is None, True
            return its_own

    def recv(self, n: int) -> bytes:
        """socket.recv, serving bytes the close-watcher buffered first (used by recv_msg)."""
        if self.prebuf:
            chunk = bytes(self.prebuf[:n])
            del self.prebuf[:n]
            return chunk
        return self.sock.recv(n)

    def send(self, header: dict, payload: bytes = b"") -> None:
        with self.send_lock:
            send_msg(self.sock, header, payload)


class ScopeService:
    def __init__(
        self,
        open_transport: Callable[[str | None, int], Transport],
        *,
        token: str | None = None,
        port: int = 0,
        idle_s: float | None = 600.0,
        endpoint_dir: Path | None = None,
        publish_endpoint: bool = True,
        hello_timeout_s: float = 10.0,
        instruments: list[InstrumentConfig] | None = None,
        open_fluke_link: Callable[[InstrumentConfig], FlukeLink] | None = None,
        open_port: bare_port.OpenPort = bare_port.open_real_port,
        load_registry: Callable[[], list[InstrumentConfig]] | None = None,
        registry_path: Path | None = None,
        engine_options: dict | None = None,
    ):
        """`load_registry` is what `reload_instruments` reads; without it the instruments never change.
        `registry_path` is the file it reads, whose lock a reload takes (None: `instruments_path()`).
        `open_fluke_link` opens an instrument, and `open_port` a terminal: whoever simulates the one has to see to the other.
        Supplies and loads are switched only by an output engine each (`metrideck.outputs`), for clients with
        `protected_outputs`; `engine_options` go to every engine (tests: a virtual clock)."""
        self._open_transport = open_transport
        self.token = token if token is not None else secrets.token_hex(16)
        self.incarnation = secrets.token_hex(8)
        self._engine_options = dict(engine_options or {})
        self._records = None                     # the ObligationStore, once a protected slot needs it
        self._port = port
        self._idle_s = idle_s
        self._endpoint_dir = endpoint_dir
        self._publish = publish_endpoint
        self._hello_timeout_s = hello_timeout_s
        self.endpoint: Endpoint | None = None
        self._listeners: list[Callable[[], None]] = []   # called on every status change (any thread)

        # clients, idle timer, stopping, the set of slots. Re-entrant: a change made under it (a slot's
        # `broker.retire()`) publishes the status, which takes it again.
        self._state = threading.RLock()
        self._usb_mutex = threading.RLock()       # all USB I/O and the broker cleanup
        self._broker = Broker(self._cleanup, self._changed)
        self._hub = EventHub()
        self._pub_lock = threading.Lock()         # snapshot + enqueue of status events stay in order
        self._conns: list[_Conn] = []
        self._pending: set[socket.socket] = set()   # connected, no successful hello yet
        self._threads: list[threading.Thread] = []
        self._ids = itertools.count(1)
        self._guard: TransferGuard | None = None
        self._dead: TransferGuard | None = None     # the holder's connection was lost: what it left undone there
        self._usb = "closed"
        self._resource: str | None = None
        self._listener: socket.socket | None = None
        self._idle: threading.Timer | None = None
        self._stopping = False
        self._stopped = threading.Event()
        # The meters; the Hantek has the fields above. `_wanted` is what the registry last said; `_slots` is
        # what exists. They differ while a removed or re-pointed slot, still in use, keeps its id and port.
        self._open_fluke_link = open_fluke_link or _open_serial_link
        self._load_registry = load_registry
        self._registry_path = registry_path
        # reloads publish in the order they read. Taken in this order: this, the service folder's lock
        # (`instance_lock`), the registry's lock, `_state`
        self._reload_lock = threading.Lock()
        self._boards = Boards(lambda: self._endpoint_dir or service_dir(), open_fluke_link, self._power_off_of,
                              self._changed, lambda: self._listed(boards=True))
        self._ports = bare_port.BarePorts(self._state, lambda: self._slots, self._changed, open_port,
                                          lambda pid: "service stopping" if self._stopping else self._programs.why(pid))
        self._wanted = {config.id: config for config in instruments or () if config.id != HANTEK.id}
        self._slots: dict[str, InstrumentSlot] = {}
        self._unusable: dict[str, str] = {}         # wanted I/O boards without a slot, and why
        self._reads_lock = threading.Lock()
        self._reads: dict[str, Future] = {}         # what is being read from the disk: see `_from_disk`
        self._programs = stopped.StoppedPrograms(lambda program: self._still_runs(program))
        self._stops: dict[int, tuple[set[tuple[str, str]], Future]] = {}    # of each: which sessions it lost, the results
        self._stopping_file_lock = threading.Lock()
        self._draining = False                      # stopping, with every broker closed
        self._add_wanted_slots_locked()             # last: the engine of what was left on starts at once, and tells of it
        self._ops = {
            "hello": self._op_hello, "acquire": self._op_acquire, "release": self._op_release,
            "write": self._op_write, "write_raw": self._op_write_raw, "read_raw": self._op_read_raw,
            "query": self._op_query, "timeout": self._op_timeout, "status": self._op_status,
            "activity": self._op_activity, "bye": self._op_bye,
            "ask_release": self._op_ask_release, "override": self._op_override,
            "shutdown": self._op_shutdown, "reload_instruments": self._op_reload_instruments,
            "fluke_identity": self._op_fluke_identity, "fluke_exchange": self._op_fluke_exchange,
            "fluke_program_setup": self._op_fluke_program_setup,
            "fluke_settle_command": self._op_fluke_settle_command, "fluke_resync": self._op_fluke_resync,
            "fluke_power_off": self._op_fluke_power_off,
            "lcr_identity": self._op_lcr_identity, "lcr_query": self._op_lcr_query,
            "lcr_write": self._op_lcr_write, "lcr_screen": self._op_lcr_screen,
            "scpi_write": self._op_scpi_write, "scpi_query": self._op_scpi_query,
            "scpi_query_binary": self._op_scpi_query_binary,
            "scpi_on_release": self._op_scpi_on_release, "scpi_on_leave": self._op_scpi_on_leave,
            "out_view": self._op_out_view, "out_status": self._op_out_status, "out_query": self._op_out_query,
            "out_apply": self._op_out_apply, "out_apply_load": self._op_out_apply_load,
            "out_safe_state": self._op_out_safe_state, "out_rearm": self._op_out_rearm,
            "out_acknowledge_off": self._op_out_acknowledge_off, "out_release": self._op_out_release,
            "out_keep": self._op_out_keep,
            "out_override": self._op_out_override, "out_end": self._op_out_end,
            "out_told": self._op_out_told, "bench_safe": self._op_bench_safe, "forget_left": self._op_forget_left,
            "stop_program": self._op_stop_program, "allow_program": self._op_allow_program,
            **self._boards.ops, **self._ports.ops,
        }

    def _new_slot(self, config: InstrumentConfig,
                  open_link: Callable[[InstrumentConfig], FlukeLink]) -> InstrumentSlot:
        board = self._boards.controller(config)
        # a client queued for a meter is told, whether it asked for the lock or only for one op
        slot = InstrumentSlot(config, open_link, self._slot_changed,
                              acquire=lambda conn: self._acquire(conn, conn.wait_s, notify=True),
                              ended=self._meter_lock_ended)
        slot.engine = self._new_engine(config, open_link)
        if slot.engine is not None:
            slot.engine.add_listener(slot.seen.note)
            slot.seen.note(slot.engine.view())      # (it may have begun already)
        slot.board = board
        return slot

    def _new_engine(self, config: InstrumentConfig, open_link: Callable[[InstrumentConfig], FlukeLink]):
        """The output engine of a supply or load (None for anything else). It inherits what a previous engine
        at this model and endpoint left on record."""
        from ..drivers.loader import REGISTRY
        from ..outputs.engine import OutputEngine
        from ..outputs.profile import compiled

        registration = REGISTRY.get(config.model)
        profile = None if registration is None else registration.profile
        if profile is None or profile.archetype not in ("power_stimulus", "electronic_load"):
            return None
        store, key = self._supply_records(), record_key(config.model, config.endpoint)
        entry = store.load(key)
        made: list = []

        def on_state(records: list[dict], latch: dict | None) -> None:
            engine = made[0] if made else None
            identity = (engine.link.bound_identity if engine is not None else None) or (entry or {}).get("identity")
            store.save_state(key, model=config.model, endpoint=config.endpoint, identity=identity, records=records,
                             latch=latch)

        engine = OutputEngine(compiled(profile), lambda: open_link(config), instrument_id=config.id,
                              expected_identity=None if entry is None else entry.get("identity"),
                              on_state=on_state,
                              inherited=None if entry is None else entry["records"],
                              latch=None if entry is None else entry.get("latch"), **self._engine_options)
        made.append(engine)
        engine.add_listener(lambda _status: self._slot_changed())
        return engine

    def _supply_records(self) -> ObligationStore:
        if self._records is None:
            self._records = ObligationStore(self._endpoint_dir or service_dir(), listed=lambda: self._listed(boards=False))
        return self._records

    def _listed(self, *, boards: bool) -> list[tuple[str, str]]:
        """Model and endpoint of every I/O board, or else of every supply and load, that the service has or is to have."""
        from ..drivers.loader import REGISTRY

        def is_one(model: str) -> bool:
            found = REGISTRY.get(model)
            if found is None:
                return False
            return found.io is not None if boards else (
                found.profile is not None and found.profile.archetype in ("power_stimulus", "electronic_load"))
        configs = [*self._wanted.values(), *(slot.config for slot in list(self._slots.values()))]
        return [(c.model, c.endpoint) for c in configs if is_one(c.model)]

    # ---- lifecycle -------------------------------------------------------------------
    def start(self) -> Endpoint:
        lst = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lst.bind(("127.0.0.1", self._port))
        lst.listen(16)
        lst.settimeout(0.2)
        self._listener = lst
        if self._publish and self._endpoint_dir is None:
            # the folder this service publishes into is fixed now: its endpoint, its stopping report and their
            # removal all go to the one folder it started in, whatever the environment names later
            self._endpoint_dir = service_dir()
        if self._publish:
            self._remove_stale_stopping_file()
        self._look_for_boards_left()
        self.endpoint = Endpoint(port=lst.getsockname()[1], token=self.token, pid=os.getpid())
        if self._publish:
            write_endpoint(self.endpoint, self._endpoint_dir)
        t = threading.Thread(target=self._accept_loop, name="scope-service-accept", daemon=True)
        t.start()
        with self._state:
            self._threads.append(t)
            self._arm_idle_locked()
        log.info("scope service listening on 127.0.0.1:%s", self.endpoint.port)
        return self.endpoint

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the service has stopped (or `timeout` s pass); True if it has stopped."""
        return self._stopped.wait(timeout)

    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    def before_a_stop(self) -> str:
        """What a person should know before stopping the service, or nothing. Takes a second at most."""
        def connected() -> bench.Connected:
            with self._state:
                return bench.Connected(
                    {ident: slot.engine for ident, slot in self._slots.items() if slot.engine is not None},
                    {ident: slot.board for ident, slot in self._slots.items() if slot.board is not None},
                    {c.out_session for c in self._conns if c.out_session and not c.out_urgent and not c.out_keep},
                    {ident: slot.seen for ident, slot in self._slots.items()})
        return bench.before_a_stop(connected)

    def stop(self, *, idle: threading.Timer | None = None) -> None:
        """`idle`: only if that idle timer still counts, so that nobody has connected since it fired."""
        with self._state:
            if self._stopping or idle is not None and (self._conns or self._idle is not idle):
                return
            self._stopping = True
            free_ports = self._ports.shutdown()
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
            conns = list(self._conns)
            pending = list(self._pending)
            threads = list(self._threads)
            slots = list(self._slots.values())
        try:
            # First, so that from here no meter op is admitted, even for a client that already holds one: what
            # stopping.json lists below is then all there is to wait for.
            for slot in slots:
                slot.stop_admitting()
            engines = [slot.engine for slot in slots if slot.engine is not None]
            for engine in engines:
                engine.stop_admitting("the MetriDeck service is stopping")
            # what connected programs answer for goes off now, while the engines still run, whatever their
            # connection threads are waiting for; and the boards, in the order of a Safe State (see bench.py)
            ends = [threading.Thread(target=self._end_sessions_of, args=(engine,), daemon=True) for engine in engines]
            for thread in ends:
                thread.start()
            self._boards.make_all_safe_and_close([slot.board for slot in slots if slot.board is not None],
                                                 "the MetriDeck service is stopping",
                                                 power_off=lambda: not any(thread.is_alive() for thread in ends))
            for port in free_ports:
                port.close("the MetriDeck service is stopping")
            for thread in ends:
                thread.join()                   # (30 s at most)
            if self._listener is not None:
                try:
                    self._listener.close()
                except OSError:
                    pass
            # The queue is cancelled first: a queued client must not be handed the scope while the
            # service shuts down (it would open USB after _close_usb() and leak the handle).
            self._broker.close()
            for slot in slots:
                slot.broker.close()
            self._draining = True
            self._write_stopping_file()
            for sock in pending:
                self._close_sock(sock)
            for conn in conns:
                self._close_sock(conn.sock)
            self._hub.close_all()
            # the Hantek's clients first: dropping a meter's holder waits for its transaction
            for conn in sorted(conns, key=lambda conn: conn.slot is not None):
                if conn.client is not None and not conn.apart:
                    self._broker_of(conn).drop(conn.client)
            me = threading.current_thread()
            for t in threads:
                if t is not me:
                    t.join(2.0)
            for slot in slots:
                try:
                    slot.keep_promises()
                    slot.close()        # waits for the transaction in flight, which has its own deadlines
                    if not slot.close_engine():     # after the sessions' ends: what is left stays on record
                        log.error("%s: its output engine did not stop with the service: a request it was doing "
                                  "may still reach the instrument", slot.config.id)
                except Exception:  # noqa: BLE001
                    log.exception("closing %s failed", slot.config.port)
            self._report_unrestored(slots)
            self._close_usb("closed")
            if self._publish and self.endpoint is not None:
                remove_endpoint(self._endpoint_dir, pid=self.endpoint.pid)
            log.info("scope service stopped")
        except Exception:  # noqa: BLE001
            log.exception("error while stopping the scope service")
        finally:
            self._stopped.set()

    @staticmethod
    def _end_sessions_of(engine: OutputEngine) -> None:
        """Whatever a program answers for goes off. If there is nothing, nobody waits for an instrument that hangs."""
        if not any(o.responsible_session or o.needs_off for o in engine.view().outputs):
            return
        try:
            left = engine.end_all_sessions(timeout=30.0)
        except DsoError as exc:                 # it is closed already
            log.error("%s: %s", engine.instrument_id, exc)
            return
        if left:
            log.error("%s: the service stops with %s possibly still on (on record for its next start)",
                      engine.instrument_id, ", ".join(left))

    def _arm_idle_locked(self) -> None:
        if self._idle_s is None:
            return
        if self._idle is not None:
            self._idle.cancel()
        timer = threading.Timer(self._idle_s, lambda: self._idle_fire(timer))
        timer.daemon = True
        self._idle = timer
        timer.start()

    def _idle_fire(self, timer: threading.Timer) -> None:
        """The idle timer fired: stop the service, unless a newer timer was armed in the meantime, or an OFF is still
        to be delivered to a supply or load that cannot be reached at present: nobody else would do that. An I/O board is
        looked after as long as an output is, or may be, away from its safe value."""
        with self._state:
            if self._stopping or self._conns or self._idle is not timer:
                return
            if self._pending:                       # somebody is just connecting (or gives up, and it counts anew)
                self._arm_idle_locked()
                return
            waits_for = [slot.config.id for slot in self._slots.values()
                         if slot.engine is not None and slot.engine.has_undelivered()
                         or slot.board is not None and slot.board.away()]
            if waits_for:
                log.info("no clients for %s s, but %s is not known to be off or safe: not stopping", self._idle_s,
                         ", ".join(waits_for))
                self._arm_idle_locked()
                return
        log.info("no clients for %s s: stopping", self._idle_s)
        self.stop(idle=timer)

    @staticmethod
    def _close_sock(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stopping:
            try:
                sock, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            sock.settimeout(None)
            t = threading.Thread(target=self._serve, args=(sock,), name="scope-service-conn", daemon=True)
            with self._state:
                if self._stopping:
                    self._close_sock(sock)
                    break
                self._threads = [x for x in self._threads if x.is_alive()]
                self._threads.append(t)
            t.start()

    def _pending_count(self) -> int:
        with self._state:
            return len(self._pending)

    # ---- status ----------------------------------------------------------------------
    def status(self) -> dict:
        return self.status_v1()

    def status_v1(self) -> dict:
        """Protocol 1's status: the Hantek, and only the Hantek's clients."""
        with self._state:
            return self._status_v1_locked()

    def status_v2(self) -> dict:
        """Protocol 1's fields, but with every connection among the clients, and every instrument."""
        with self._state:
            return self._status_v2_locked(self._status_v1_locked())

    def _status_v1_locked(self) -> dict:
        holder = self._broker.holder
        since = self._broker.since
        waiting = self._broker.waiting
        conns = [c for c in self._conns if c.client is not None and c.slot is None and not c.apart]
        h = None
        if holder is not None:
            activity = next((c.activity for c in conns if c.client is holder), None)
            h = {**holder.public(), "since": since, "activity": activity}
        return {"usb": self._usb, "resource": self._resource, "holder": h,
                "waiting": [w.public() for w in waiting], "clients": [c.client.public() for c in conns]}

    def _status_v2_locked(self, v1: dict) -> dict:
        clients = [{**c.client.public(),
                    "instrument": None if c.apart else HANTEK.id if c.slot is None else c.slot.config.id}
                   for c in self._conns if c.client is not None]
        instruments = {HANTEK.id: {k: v1[k] for k in ("usb", "resource", "holder", "waiting")}}
        for ident, slot in self._slots.items():
            instruments[ident] = slot.public()
        # for a scan: the port of every slot (a retiring one until it has closed and gone) and of every meter
        # still waiting for its slot
        reserved = {slot.config.port for slot in self._slots.values() if slot.config.port}
        reserved.update(config.port for config in self._wanted.values() if config.port)
        reserved.update(self._ports.serial())
        return {"protocol": PROTOCOL, **v1, "clients": clients, "instruments": instruments,
                "reserved_ports": sorted(reserved), "io_left": self._boards.left, "unusable": dict(self._unusable),
                "stopped": [dataclasses.asdict(program) for program in self._programs.all()],
                "terminals": self._ports.endpoints()}

    @staticmethod
    def _status_event(sub: Subscriber, v1: dict, v2: dict) -> dict | None:
        if sub.protocol >= PROTOCOL:
            return {"event": "status", "status": v2}
        if v1 == sub.last_status:
            return None                     # nothing a protocol-1 subscriber can see has changed
        sub.last_status = v1
        return {"event": "status", "status": v1}

    def _changed(self) -> None:
        """Broker, port or activity state changed: tell the subscribers (queued, never sent from here)."""
        with self._state:                   # held until the events are queued: they stay in order
            v1 = self._status_v1_locked()
            v2 = self._status_v2_locked(v1)
            with self._pub_lock:
                self._hub.publish(lambda sub: self._status_event(sub, v1, v2))
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("change listener failed")

    def add_change_listener(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Call `fn()` (on whatever thread changed it) after every status change. Returns a remover."""
        self._listeners.append(fn)

        def remove() -> None:
            try:
                self._listeners.remove(fn)
            except ValueError:
                pass
        return remove

    # ---- meters ----------------------------------------------------------------------
    def _slot_changed(self) -> None:
        if self._draining:
            self._write_stopping_file()
        self._changed()

    def _stopping_path(self) -> Path:
        return (self._endpoint_dir or service_dir()) / STOPPING_FILE

    def _report_unrestored(self, slots: list[InstrumentSlot]) -> None:
        """The last words about each meter that may not be back at 1200 baud: to the log, and for `--stop`."""
        unrestored = {}
        for slot in slots:
            report = slot.unrestored_report()
            if report is not None:
                unrestored[slot.config.port] = report
                log.warning("stopping: %s on %s: %s", slot.config.id, slot.config.port, report)
        if unrestored:
            self._write_stopping_file(unrestored)

    def _write_stopping_file(self, unrestored: dict[str, str] | None = None) -> None:
        """For `--stop`, which says what it is waiting for: the ports of the meters still busy or open. At the
        end, also which meters may not be back at 1200 baud (`unrestored`)."""
        if not self._publish or not self._slots:
            return
        with self._stopping_file_lock:          # an older list never overwrites a newer one
            ports = [slot.config.port for slot in list(self._slots.values()) if slot.busy()]
            report = {"ports": ports, **({"unrestored": unrestored} if unrestored else {})}
            try:
                path = self._stopping_path()
                tmp = path.with_name(f"{STOPPING_FILE}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(report), encoding="utf-8")
                for attempt in range(5):
                    try:
                        os.replace(tmp, path)
                        break
                    except PermissionError:     # being read just now
                        if attempt == 4:
                            raise
                        time.sleep(0.05)
            except OSError as e:
                log.warning("could not write %s: %s", STOPPING_FILE, e)

    def _remove_stale_stopping_file(self) -> None:
        try:
            self._stopping_path().unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not remove an old %s: %s", STOPPING_FILE, e)

    def _meter_lock_ended(self, c: ClientInfo) -> None:
        """What the Hantek's `_cleanup` also does for its client's connection."""
        with self._state:
            for conn in self._conns:
                if conn.client is c:
                    conn.activity = None
                    conn.implicit = False

    # ---- the set of meters -----------------------------------------------------------
    def reload_instruments(self) -> dict:
        """Take the registry as it is now: `{"added": [ids], "removed": [ids], "replaced": [ids]}`, against
        what it said last time.

        A retired slot nobody held is closed and gone, and what was waiting only for such slots is created,
        when this returns (unless the close takes more than `_CLOSE_WAIT_S`). It does not wait for a slot in
        use to be removed or replaced."""
        if self._load_registry is None:
            return {"added": [], "removed": [], "replaced": []}
        with self._reload_lock:                 # held from the read to the publish, both here
            # The two locks a scan holds: this service folder's, which a scan shares whatever registry it
            # reads, and this registry's, which its changes take. No slot appears on a port while a scan runs,
            # and none starts between the read and the publish, when a port is on its way to being used.
            deadline = time.monotonic() + _REGISTRY_LOCK_WAIT_S
            try:
                with instance_lock(self._endpoint_dir, wait_s=_REGISTRY_LOCK_WAIT_S), registry_lock(
                        self._registry_path, wait_s=max(0.0, deadline - time.monotonic())):
                    try:
                        configs = self._registered()
                    except (OSError, ValueError, DsoError) as e:
                        raise DsoError(f"the instruments were not reloaded: {e}") from e
                    changes, closing = self._publish_instruments(configs)
            except (InstanceLocked, RegistryLocked) as e:
                raise DsoError(RELOAD_LOCKED) from e
            except OSError as e:                # a lock file cannot be made or opened
                raise DsoError(f"the instruments were not reloaded: {e}") from e
        self._join_closing(closing)             # with no lock held: closing a port takes time
        return changes

    def _registered(self) -> list[InstrumentConfig]:
        """What the registry says. An instrument may have been added together with its profile or description file, which
        this process has not read yet: then all of those are read again, once."""
        from ..drivers.loader import REGISTRY

        try:
            return self._load_registry()
        except ValueError:
            REGISTRY.reload()
            return self._load_registry()

    def _publish_instruments(
            self, configs: list[InstrumentConfig]) -> tuple[dict, list[tuple[InstrumentSlot, threading.Thread]]]:
        """The changes, and each slot retired with no holder, with the thread that is closing it."""
        closing = []
        wanted = {config.id: config for config in configs if config.id != HANTEK.id}
        with self._state:                       # serialized with `hello` and `stop`
            if self._stopping:
                raise DsoError("the MetriDeck service is stopping")
            old, self._wanted = self._wanted, wanted
            changes = {"added": [i for i in wanted if i not in old],
                       "removed": [i for i in old if i not in wanted],
                       "replaced": [i for i in wanted if i in old and wanted[i] != old[i]]}
            for ident, slot in list(self._slots.items()):
                if not slot.retiring and wanted.get(ident) != slot.config:
                    log.info("%s on %s was removed from the registry or changed", ident, slot.config.port)
                    free = slot.retire(f"instrument '{ident}' was removed")
                    thread = threading.Thread(target=self._finish_retiring, args=(slot,),
                                              name="scope-service-retire", daemon=True)
                    thread.start()
                    if free:
                        closing.append((slot, thread))
            self._add_wanted_slots_locked()
        self._look_for_boards_left()
        self._changed()
        return changes, closing

    @staticmethod
    def _join_closing(closing: list[tuple[InstrumentSlot, threading.Thread]]) -> None:
        """Wait for these retirements, which no client holds up, under one deadline: they run side by side."""
        deadline = time.monotonic() + _CLOSE_WAIT_S
        for slot, thread in closing:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                log.warning("%s on %s has not closed after %g s: answering the reload without waiting longer",
                            slot.config.id, slot.config.port, _CLOSE_WAIT_S)

    def _add_wanted_slots_locked(self) -> None:
        """Create each wanted meter that has no slot, unless a slot, a retiring one included, still has its id
        or its endpoint: that one is created when the retiring slot has closed. An I/O board whose options do not fit its
        description file gets none, and takes nothing else away."""
        endpoints = {slot.config.endpoint for slot in self._slots.values()}
        self._unusable = {}
        for ident, config in self._wanted.items():
            if ident not in self._slots and config.endpoint not in endpoints:
                try:
                    slot = self._new_slot(config, self._open_fluke_link)
                except UnusableBoard as exc:
                    self._unusable[ident] = str(exc)
                    log.error("%s cannot be used: %s", ident, exc)
                    continue
                self._slots[ident] = slot
                self._ports.leave(slot)
                endpoints.add(config.endpoint)

    def _finish_retiring(self, slot: InstrumentSlot) -> None:
        """On its own thread: once the retired slot is free and its port closed, forget it and create what was
        waiting for its id or port. `_state` is taken only after the close."""
        if not slot.close_when_free():
            return
        with self._state:
            if self._stopping:
                return
            del self._slots[slot.config.id]
            self._add_wanted_slots_locked()
        log.info("%s on %s is gone", slot.config.id, slot.config.port)
        self._look_for_boards_left()
        self._changed()

    def _look_for_boards_left(self) -> None:
        with self._state:
            boards = [slot.config for slot in self._slots.values() if slot.board is not None]
            unusable = [self._wanted[ident] for ident in self._unusable if ident in self._wanted]
        try:
            self._boards.look_for_what_is_left(boards, unusable)
        except OSError as exc:
            log.error("the notes about I/O boards cannot be read: %s", exc)

    def _look_at_unusable_boards(self, within: float) -> None:
        """One whose description file has been corrected can be used at once. A disk that takes longer than `within` holds
        up nobody: what was found counts for whoever asks next."""
        with self._state:
            unusable = [self._wanted[ident] for ident in self._unusable if ident in self._wanted]
        if unusable:
            self._from_disk("the unusable ones", lambda: self._look_at_the_files_of(unusable), within)

    def _from_disk(self, what: str, read: Callable[[], Any], within: float) -> Any:
        """What `read` returns, or None if the disk takes longer than `within`. No lock is to be held meanwhile, and whoever
        wants the same (`what`) as somebody who still waits for the disk waits for that."""
        with self._reads_lock:
            answer = self._reads.get(what)
            if answer is None or answer.done():
                answer = self._reads[what] = Future()
                threading.Thread(target=_answer, args=(answer, read), name="scope-service-files", daemon=True).start()
        return answer.result() if wait([answer], within).done else None

    def _look_at_the_files_of(self, unusable: list[InstrumentConfig]) -> None:
        why = {config.id: self._boards.why_unusable(config) for config in unusable}
        with self._state:
            if self._stopping:
                return
            # (while the disk was read, one of them may have been removed, or added anew)
            still = {c.id: why[c.id] for c in unusable if c.id in self._unusable and self._wanted.get(c.id) == c}
            if all(still.values()):
                self._unusable.update(still)
                return
            self._add_wanted_slots_locked()
        self._look_for_boards_left()
        self._changed()

    # ---- broker cleanup --------------------------------------------------------------
    def _cleanup(self, c: ClientInfo, abnormal: bool) -> None:
        with self._state:
            for conn in self._conns:
                if conn.client is c:
                    conn.activity = None
                    conn.implicit = False
        with self._usb_mutex:
            restore = abnormal or c.restore_depth      # (a bye from a capture it couldn't finish asks for it)
            g, dead = self._guard, self._dead
            if g is None and dead is not None and (
                    dead.unread_reply or dead.pending_transfer or abnormal and dead.used_generator
                    or restore and (dead.baseline_depth is not None or dead.baseline_panel is not None)):
                g = self._reopen_for_what_is_left(generator=abnormal)
            self._dead = None
            if g is None:
                return
            if g.unread_reply or g.pending_transfer:
                # never hand over a half-read reply or transfer; a clean end keeps a depth set on purpose
                actions = g.recover(restore_depth=restore, restore_panel=restore, generator_off=abnormal)
            elif restore:
                actions = g.recover(generator_off=abnormal)
            else:
                g.reset()
                actions = []
            for action in actions:
                log.info("after %s (PID %s): %s", c.name, c.pid, action)
            if g.lost:
                self._close_usb("error")

    # ---- connection ------------------------------------------------------------------
    def _serve(self, sock: socket.socket) -> None:
        conn = _Conn(sock)
        with self._state:
            if self._stopping:
                self._close_sock(sock)
                return
            self._pending.add(sock)
        try:
            sock.settimeout(self._hello_timeout_s)
            header, plen = recv_header(sock)
            op = header.get("op") if isinstance(header, dict) else None
            if op not in ("hello", "subscribe"):
                drain_payload(sock, plen)
                sock.settimeout(None)
                conn.send(error_header(DsoError("the first request must be hello")))
                return
            if not self._knows_token(header):
                # The token is checked before the payload is read: an unauthenticated local process must
                # not make the service allocate a buffer of the announced size.
                drain_payload(sock, plen)
                sock.settimeout(None)
                conn.send(error_header(DsoError("bad service token")))
                return
            payload = recv_payload(sock, plen)
            sock.settimeout(None)
            if op == "subscribe":
                self._serve_subscriber(conn, header)
                return
            try:
                conn.send(self._op_hello(conn, header, payload)[0])
            except _Closed:
                return
            except Exception as e:  # noqa: BLE001
                conn.send(error_header(e))
                return
            while True:
                header, payload = recv_msg(conn)
                conn.received_at = time.perf_counter()
                if not isinstance(header, dict):
                    return
                try:
                    reply, data = self._carry_out(conn, header, payload)
                except DsoError as e:
                    reply, data = error_header(e), b""
                except Exception as e:  # noqa: BLE001
                    log.exception("op %r failed", header.get("op"))
                    reply, data = error_header(e), b""
                if len(data) > MAX_PAYLOAD:             # the client could not read it, and would lose the connection
                    reply, data = error_header(DsoError(f"the reply has {len(data)} bytes; the service passes on at most "
                                                        f"{MAX_PAYLOAD}: ask for less at a time")), b""
                told, conn.tells = conn.tells, {}
                conn.send({**reply, **told}, data)
                if conn.release_after_reply:
                    conn.release_after_reply = False
                    self._end_lock(conn)
                if conn.stop_after:
                    threading.Thread(target=self.stop, name="scope-service-shutdown", daemon=True).start()
                if conn.bye:
                    return
        except (ConnectionError, OSError):
            pass
        finally:
            with self._state:
                self._pending.discard(sock)
            self._close_sock(sock)
            self._disconnect(conn)

    def _carry_out(self, conn: _Conn, header: dict, payload: bytes, stopped_meanwhile: str = "") -> tuple[dict, bytes]:
        """The answer to a request. A program that a person has stopped gets only what lets it look and switch off; also if it
        may go on by now, but was stopped while this was under way (`stopped_meanwhile`: why)."""
        op = header.get("op")
        # a malformed op (a JSON list, say) must not raise out of the dict lookup
        handler = self._ops.get(op) if isinstance(op, str) and op != "hello" else None
        if handler is None:
            raise DsoError(f"unknown op {op!r}")
        if conn.out_urgent and op not in _URGENT_OPS:
            raise DsoError(f"the urgent connection is for a Safe State only, not {op!r}")
        self._goes_on(conn)
        why, asked = stopped_meanwhile or self._programs.why(conn.program), header
        if why:
            asked = stopped.still_gets(op, header)
            if asked is None:
                raise ControlEnded(why)
        try:
            answer = handler(conn, asked, payload)
        except DsoError:
            if not (why := self._goes_on(conn)):
                raise
            return self._carry_out(conn, header, payload, why)
        if len(asked) < len(header):
            raise ControlEnded(why)
        return answer

    @staticmethod
    def _goes_on(conn: _Conn) -> str:
        """See `_Conn.goes_on`. Its program hears of its new session with the next answer."""
        why = conn.goes_on()
        if why and not conn.out_urgent:
            conn.tells = {"session": conn.session}
            if conn.io is None:
                with contextlib.suppress(DsoError):             # (it is over already)
                    conn.tells["urgent_key"] = conn.slot.engine.session_key(conn.out_session)
        return why

    def _knows_token(self, header: dict) -> bool:
        return secrets.compare_digest(str(header.get("token", "")).encode("utf-8", "replace"), self.token.encode("utf-8"))

    def _serve_subscriber(self, conn: _Conn, h: dict) -> None:
        """A one-way event stream: not a client (holds nothing, never keeps USB open or blocks idle stop)."""
        conn.sock.settimeout(None)
        if not self._knows_token(h):
            conn.send(error_header(DsoError("bad service token")))
            return
        cid = h.get("client_id")
        with self._state:
            known = cid is None or any(c.client is not None and c.client.id == cid for c in self._conns)
            if known:
                self._pending.discard(conn.sock)
        if not known:
            conn.send(error_header(DsoError(f"no connected client with id {cid!r}")))
            return
        protocol = PROTOCOL if h.get("protocol") == PROTOCOL else 1
        if protocol >= PROTOCOL:                    # (protocol 1 asks for the Hantek, and whether the service is there)
            self._look_at_unusable_boards(_FILES_WAIT_S)
        sub = Subscriber(conn.sock, None if cid is None else int(cid), protocol)
        # Register first, then acknowledge: the OK means "registered", so a release request sent the moment the
        # client sees it is delivered. Events queue up (the sender thread is not running yet) and none reaches
        # the wire ahead of the OK, which is written before `start()`.
        with self._state:
            v1 = self._status_v1_locked()
            v2 = self._status_v2_locked(v1)
            with self._pub_lock:
                added = self._hub.add(sub)
                if added:
                    sub.put(self._status_event(sub, v1, v2))
        if not added:
            return
        try:
            conn.send(_OK)
        except (ConnectionError, OSError, ValueError):
            self._hub.remove(sub)                   # the client never learned it was registered
            return
        try:
            sub.start()                             # a failure to start unregisters too, via the finally
            while True:                    # nothing is expected from a subscriber; this notices it closing
                recv_msg(conn.sock)
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            self._hub.remove(sub)

    def _disconnect(self, conn: _Conn) -> None:
        with self._state:
            if conn in self._conns:
                self._conns.remove(conn)
        if conn.client is None:
            return
        if conn.out_session is not None:
            self._end_output_session(conn)
            return
        if conn.apart:
            self._ports.gone(conn)
        if conn.io is not None:
            try:
                self._boards.gone(conn)
                self._end_unused_session(conn)
            finally:
                conn.slot.detach()              # or the slot would wait for this connection for ever
        if conn.apart or conn.io is not None:
            with self._state:
                if not self._conns and not self._stopping:
                    self._arm_idle_locked()
            self._changed()
            return
        self._broker_of(conn).drop(conn.client)
        if conn.slot is not None:           # a meter's client never waits for the USB mutex
            conn.slot.left(conn.client)
            with self._state:
                if not self._conns and not self._stopping:
                    self._arm_idle_locked()
            return
        with self._usb_mutex:
            with self._state:
                if self._stopping:
                    return
                if not self._conns:
                    self._arm_idle_locked()
                if any(other.slot is None and not other.apart for other in self._conns):
                    return
            # Keep "error" sticky until a subsequent USB open succeeds so the tray and GUI stay red
            # while the scope is unplugged instead of flashing green "Free".
            self._close_usb("error" if self._usb == "error" else "closed")

    def _end_output_session(self, conn: _Conn) -> None:
        """A connection to an output engine ended: without `out_end` that is an abnormal end of its session
        (what it answers for is switched off, unless it opted out). Its urgent connection ends nothing."""
        slot = conn.slot
        try:
            if not conn.out_urgent and conn.goes():
                log.info("%s (PID %s) ended without closing %s", conn.client.name, conn.client.pid,
                         slot.config.id)
                results = slot.engine.end_session(conn.out_session, clean=False)
                for r in results:
                    log.info("%s %s after %s: %s %s", slot.config.id, r.channel, conn.client.name, r.outcome,
                             r.detail)
        except Exception:  # noqa: BLE001 - a closed engine: its records are what a new one acts on
            log.exception("ending the session of %s on %s failed", conn.client.name, slot.config.id)
        finally:
            self._end_unused_session(conn)
            slot.detach()
            with self._state:
                if not self._conns and not self._stopping:
                    self._arm_idle_locked()

    @staticmethod
    def _end_unused_session(conn: _Conn) -> None:
        """One that it got when its program was stopped, and has never used."""
        if conn.next_session is not None and not conn.out_urgent:       # (an urgent connection's is that of another one)
            with contextlib.suppress(Exception):        # (closed meanwhile, or it takes very long: there is nothing to end)
                (conn.io or conn.slot.engine).end_session(conn.next_session, clean=True)

    def _close_usb(self, state: str) -> None:
        with self._usb_mutex:
            if state == "closed" and self._dead is not None and self._dead.used_generator:
                self._reopen_for_what_is_left(generator=True)
            guard, self._guard = self._guard, None
            self._dead = None
            if guard is not None:
                if state == "closed" and (guard.unread_reply or guard.pending_transfer or guard.used_generator):
                    try:
                        for action in guard.recover():
                            log.info("closing USB: %s", action)
                    except Exception:  # noqa: BLE001
                        log.exception("recovering the scope before closing USB failed")
                try:
                    guard.close()
                except Exception:  # noqa: BLE001
                    log.exception("closing USB failed")
            self._usb = state
            self._resource = None
        self._changed()

    def _reopen_for_what_is_left(self, generator: bool) -> TransferGuard | None:
        """The same scope on a new connection, for what its holder left undone on the one that was lost. None if it cannot
        be opened, as while it is unplugged; `generator`: its generator was to be switched off. Under the USB mutex."""
        dead = self._dead
        try:
            return self._open_usb(getattr(dead.inner, "resource_name", None), dead.timeout_ms, "what was left undone")
        except Exception as e:  # noqa: BLE001
            if generator and dead.used_generator:
                log.error("could not switch the generator off, it may still be on: %s", e)
            else:
                log.warning("what a lost connection left undone stays undone: %s", e)
            return None

    # ---- locking helpers -------------------------------------------------------------
    def _broker_of(self, conn: _Conn) -> Broker:
        if conn.apart:
            raise DsoError("this connection is for no instrument")
        return self._broker if conn.slot is None else conn.slot.broker

    def _acquire(self, conn: _Conn, wait_s: float | None, notify: bool) -> None:
        """broker.acquire, dropping the client if its socket closes while it waits."""
        c = conn.client
        broker = self._broker_of(conn)
        done = threading.Event()
        watchers: list[threading.Thread] = []

        def on_wait(holder: ClientInfo | None) -> None:
            # The watcher starts BEFORE the notice: it is the only thing that notices a queued client's
            # socket closing (the connection thread is blocked in the broker and never reads it). A
            # failing notice must not skip it, or the waiter would stay in the queue for ever.
            t = threading.Thread(target=self._watch, args=(conn, done), daemon=True)
            watchers.append(t)
            t.start()
            if not notify:
                return
            try:
                conn.send({"waiting": None if holder is None else holder.public()})
            except Exception:  # noqa: BLE001 - the peer is gone (EPIPE/ECONNRESET): drop it, never leave a ghost
                log.info("could not tell %s (PID %s) that it is waiting: dropping it", c.name, c.pid)
                broker.drop(c)

        try:
            broker.acquire(c, wait_s, on_wait)
        finally:
            done.set()
            for t in watchers:
                t.join()       # quick (select timeout 0.05 s); the watcher must not read after we do

    def _watch(self, conn: _Conn, done: threading.Event) -> None:
        """While a client waits for the lock, notice its socket closing (Ctrl-C, kill).

        The connection thread is blocked in the broker meanwhile, so nothing else reads the socket. Data
        the client sends while queued is kept in `conn.prebuf` (read later, in order), so a close after it
        is still seen.
        """
        while not done.is_set():
            try:
                readable, _, _ = select.select([conn.sock], [], [], 0.05)
                if not readable:
                    continue
                data = conn.sock.recv(65536)
            except (OSError, ValueError):
                data = b""
            if not data:
                if not done.is_set():
                    self._broker_of(conn).drop(conn.client)
                return
            conn.prebuf += data

    def _usb_op(self, conn: _Conn, fn: Callable[[TransferGuard], object]):
        c = conn.client
        self._broker.check(c)
        if self._broker.holder is not c:
            if c.lifetime:
                raise DsoError("lost the scope lock")
            self._acquire(conn, conn.wait_s, notify=False)
            conn.implicit = True
        keep = False
        try:
            with self._usb_mutex:
                self._broker.check(c)
                if self._broker.holder is not c:
                    conn.implicit = False
                    raise DsoError("lost the scope lock")
                guard = self._open_usb(c.resource, conn.timeout_ms, f"{c.name} (PID {c.pid})")
                owned = self._resource
                if c.resource is not None and owned is not None and c.resource != owned:
                    raise ScopeNotFound(f"the service owns {owned}, not {c.resource}")
                guard.timeout_ms = conn.timeout_ms
                try:
                    result = fn(guard)
                except ScopeTimeout:
                    if conn.implicit and (guard.unread_reply or guard.pending_transfer):
                        # don't keep a per-op lock for a reply that may never come
                        for action in guard.recover(restore_depth=False, generator_off=False):
                            log.info("after timeout of %s (PID %s): %s", c.name, c.pid, action)
                    raise
                except ScopeNotFound:
                    self._close_usb("error")
                    raise
                finally:
                    if guard.lost and self._guard is guard:
                        self._close_usb("error")        # the next operation opens it again,
                        self._dead = guard              # ...and goes on with what was left undone
                    g = self._guard
                    keep = g is not None and (g.unread_reply or g.pending_transfer)
            return result
        finally:
            if conn.implicit and not keep:
                conn.implicit = False
                self._broker.release(c)

    def _open_usb(self, resource: str | None, timeout_ms: int, whom: str) -> TransferGuard:
        """Under the USB mutex."""
        if self._guard is None:
            try:
                inner = self._open_transport(resource, timeout_ms)
            except Exception:
                self._usb = "error"
                self._changed()
                raise
            self._guard = TransferGuard(inner)
            if self._dead is not None:
                self._guard.take_over(self._dead)
                self._dead = None
            self._usb = "open"
            self._resource = resource or getattr(inner, "resource_name", None)
            log.info("USB open (%s) for %s", self._resource or "first scope found", whom)
            self._changed()
        return self._guard

    # ---- ops -------------------------------------------------------------------------
    def _op_hello(self, conn: _Conn, h: dict, payload: bytes):
        if not self._knows_token(h):
            conn.send(error_header(DsoError("bad service token")))
            raise _Closed()
        kind = h.get("kind", "client")
        if kind not in ("client", "gui"):
            raise DsoError(f"bad client kind {kind!r}")
        protocol = PROTOCOL if h.get("protocol") == PROTOCOL else 1
        apart = h.get("no_instrument") is True
        if apart and (kind != "gui" or protocol < PROTOCOL):
            raise DsoError("a connection for no instrument is for the MetriDeck window only")
        instrument = None if apart else h.get("instrument", HANTEK.id)
        if instrument != HANTEK.id and protocol < PROTOCOL:
            raise DsoError(f"the instrument {instrument!r} needs protocol {PROTOCOL}")
        # the serial port the client believes the instrument is on (protocol 2 only)
        expected = h.get("port") if protocol >= PROTOCOL else None
        if expected is not None and not isinstance(expected, str):
            raise DsoError(f"bad port {expected!r}")
        resource = h.get("resource")
        owned = self._resource          # single attribute read: never wait for a USB op here
        if instrument == HANTEK.id and resource is not None and owned is not None and resource != owned:
            raise ScopeNotFound(f"the service owns {owned}, not {resource}")
        pid = h.get("pid")
        c = ClientInfo(id=next(self._ids), name=str(h.get("name", "?")), pid=pid if type(pid) is int and pid > 0 else 0,
                       kind=kind, share=bool(h.get("share", False)), resource=resource,
                       keep_outputs_on=bool(h.get("keep_outputs_on", False)))
        conn.timeout_ms = self._checked_timeout(h.get("timeout_ms") or 3000)
        conn.wait_s = h.get("wait_s")
        if not h.get("io_urgent"):      # (a Safe State waits for no file)
            self._look_at_the_file_of(instrument, only_looks=h.get("io_looks") is True)
        self._forget_ended_programs()   # (this may be a new one, with the number of a stopped one)
        with self._state:
            if self._stopping:
                raise _Closed()
            configured = self._instrument_ids_locked()          # without the retiring ones
            slot = self._slots.get(instrument) if isinstance(instrument, str) else None     # (None for the Hantek)
            # refused before any lock is taken (an I/O board can be made safe until it is gone)
            if slot is None and isinstance(instrument, str) and instrument in self._unusable:
                raise DsoError(launch.cannot_be_used(instrument, self._unusable[instrument]))
            if instrument not in configured and (slot is None or slot.board is None) and not apart:
                raise DsoError(f"no instrument named {instrument!r} (configured: {', '.join(configured)})")
            if expected is not None:                            # refused before anything is bound or taken
                self._check_port(instrument, slot, expected)
            if protocol >= PROTOCOL and slot is not None:
                self._check_same_instrument(slot, h.get("expect_model"), h.get("expect_endpoint"))
            engine = None if slot is None else slot.engine
            if engine is not None:
                self._open_output_session(conn, engine, c, h)
                slot.attach()
            board = {}
            if slot is not None and slot.board is not None:
                board = self._boards.hello(conn, slot, c, h)
                slot.attach()
            conn.slot, conn.apart = slot, apart
            conn.protocol = protocol
            conn.client = c
            reply = {"ok": True, "client_id": c.id}
            if protocol >= PROTOCOL:
                model = None if apart else HANTEK.model if conn.slot is None else conn.slot.config.model
                reply.update(protocol=PROTOCOL, instruments=configured, instrument=instrument, model=model,
                             features=FEATURES, bench_safe_within_s=bench.takes_at_most(
                                 slot.board for slot in self._slots.values() if slot.board is not None))
            if engine is not None:
                from ..outputs.wire import CAPABILITY, to_wire

                reply.update(features=[*FEATURES, CAPABILITY], session=conn.out_session,
                             service_incarnation=self.incarnation, engine_incarnation=engine.incarnation,
                             view=to_wire(engine.view()))
                if not conn.out_urgent:     # what the urgent connection of this session proves itself with
                    reply["urgent_key"] = engine.session_key(conn.out_session)
            if board:
                reply.update(board, features=[*FEATURES, *board["features"]])
            self._conns.append(conn)
            self._pending.discard(conn.sock)
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
        self._changed()
        log.info("client %s (PID %s, %s%s) connected", c.name, c.pid, kind, ", share" if c.share else "")
        if c.lifetime and conn.out_session is None and conn.io is None:     # (neither is held through the broker)
            try:
                self._acquire(conn, conn.wait_s, notify=True)
            except DsoError as e:
                conn.send(error_header(e))
                raise _Closed() from e
        return reply, b""

    def _look_at_the_file_of(self, instrument: object, *, only_looks: bool = False) -> None:
        """An I/O board is about to be opened: if its description file has changed, that counts from now on. (Unless the disk
        hangs: then what the file said before is as good as anything.) `only_looks`: see
        `Boards.after_a_change_of_its_file`."""
        if isinstance(instrument, str) and instrument in self._unusable:
            self._look_at_unusable_boards(_FILES_WAIT_S)
        with self._state:
            slot = self._slots.get(instrument) if isinstance(instrument, str) else None
        if slot is None or slot.board is None:
            return
        text = self._from_disk(slot.board.profile.source, lambda: self._boards.what_its_file_says(slot), _FILES_WAIT_S)
        if text is None or not self._reload_lock.acquire(timeout=_FILES_WAIT_S):        # (no slot is retired meanwhile)
            return
        try:
            if slot.retiring:
                return
            new = self._boards.after_a_change_of_its_file(slot, text, only_looks=only_looks)
            if new is not None:
                with self._state:
                    slot.board, too_late = new, self._stopping
                if too_late:                # (`stop` has closed the one before it)
                    new.close()
        finally:
            self._reload_lock.release()

    @staticmethod
    def _open_output_session(conn: _Conn, engine, c: ClientInfo, h: dict) -> None:
        """A protected supply or load: only a client that speaks this version of `protected_outputs`; its
        session with the engine (or, for its urgent connection, the session it already has)."""
        from ..outputs.wire import CAPABILITY, PROTECTED_VERSION

        if h.get("protocol") != PROTOCOL or h.get("protected_outputs") != PROTECTED_VERSION:
            raise DsoError(f"{engine.instrument_id} is switched only through {CAPABILITY}, which this program "
                           "does not speak: update it to the MetriDeck version of the running service")
        urgent_for = h.get("urgent_for")
        if urgent_for is not None:
            if not engine.session_alive(str(urgent_for), pid=c.pid, key=str(h.get("urgent_key") or "")):
                raise DsoError(f"no open session {urgent_for!r} of this program")
            conn.out_session, conn.out_urgent = str(urgent_for), True
            return
        conn.out_session = engine.open_session(c.name, pid=c.pid, keep_outputs_on=c.keep_outputs_on)
        conn.out_keep = c.keep_outputs_on

    @staticmethod
    def _check_port(instrument: str, slot: InstrumentSlot | None, expected: str) -> None:
        """The client resolved `instrument` against a registry that may be newer than this service's slots: a
        command meant for the meter on one port must never reach the meter on another."""
        expected = normalize_port(expected)
        if slot is None:
            raise DsoError(f"instrument '{instrument}' is on no serial port in the running service, not {expected}")
        if slot.config.port != expected:
            raise DsoError(f"instrument '{instrument}' is on {slot.config.port} in the running service, not "
                           f"{expected} (the registry changed; run metrideck instruments list)")

    @staticmethod
    def _check_same_instrument(slot: InstrumentSlot, model: object, endpoint: object) -> None:
        """The same for a SCPI instrument: an OFF that another supply gets, and confirms, is worse than none."""
        config = slot.config
        if (model in (None, config.model)
                and (endpoint is None or str(endpoint).casefold() == config.endpoint.casefold())):
            return
        raise DsoError(f"instrument '{config.id}' is {config.model} on {config.endpoint} in the running service, not "
                       f"{model or config.model} on {endpoint or config.endpoint} (the registry changed; run "
                       "metrideck instruments list)")

    def _instrument_ids_locked(self) -> list[str]:
        ids = [HANTEK.id]
        for ident, slot in self._slots.items():
            with slot.state_lock:
                if not slot.retiring:
                    ids.append(ident)
        return ids

    def _op_acquire(self, conn: _Conn, h: dict, payload: bytes):
        self._broker_of(conn).check(conn.client)
        self._acquire(conn, h.get("wait_s", conn.wait_s), notify=True)
        conn.explicit += 1
        return _OK, b""

    def _op_release(self, conn: _Conn, h: dict, payload: bytes):
        """Undo one explicit acquire. A lifetime client can't release below its hello-level lock."""
        broker = self._broker_of(conn)
        broker.check(conn.client)
        if conn.explicit > 0:
            conn.explicit -= 1
            broker.release(conn.client)
        elif conn.implicit:
            conn.implicit = False
            broker.release(conn.client)
        return _OK, b""

    def _op_bye(self, conn: _Conn, h: dict, payload: bytes):
        """Clean end: the lock ends normally (no depth restore unless the bye asks for it), then the connection
        closes.

        The lock is released AFTER the reply was sent: releasing it may drain an abandoned transfer (minutes
        at 4 M points) and the client's socket timeout is 30 s - it must not see the service as gone."""
        c = conn.client
        c.restore_depth = bool(h.get("restore_depth"))
        conn.explicit, conn.implicit, conn.bye = 0, False, True
        conn.release_after_reply = True
        return _OK, b""

    def _end_lock(self, conn: _Conn) -> None:
        """End the client's lock (after its bye reply was sent).

        The cleanup runs under the USB mutex, so the scope stays out of other clients' hands until an
        abandoned transfer has been drained."""
        c = conn.client
        if conn.apart:                          # (it can have none)
            return
        broker = self._broker_of(conn)
        try:
            while broker.holder is c:
                broker.release(c)
        except Exception:  # noqa: BLE001
            log.exception("could not end the lock of %s (PID %s)", c.name, c.pid)

    @staticmethod
    def _hantek_only(conn: _Conn) -> None:
        if conn.slot is not None or conn.apart:
            raise DsoError("this connection is for no instrument" if conn.apart else "not a Hantek connection")

    def _op_write(self, conn: _Conn, h: dict, payload: bytes):
        self._hantek_only(conn)
        cmd = str(h["cmd"])
        self._usb_op(conn, lambda g: g.write(cmd))
        return _OK, b""

    def _op_write_raw(self, conn: _Conn, h: dict, payload: bytes):
        self._hantek_only(conn)
        self._usb_op(conn, lambda g: g.write_raw(payload))
        return _OK, b""

    def _op_read_raw(self, conn: _Conn, h: dict, payload: bytes):
        self._hantek_only(conn)
        return _OK, self._usb_op(conn, lambda g: g.read_raw())

    def _op_query(self, conn: _Conn, h: dict, payload: bytes):
        self._hantek_only(conn)
        cmd = str(h["cmd"])
        return {"ok": True, "reply": self._usb_op(conn, lambda g: g.query(cmd))}, b""

    @staticmethod
    def _checked_timeout(ms: object) -> int:
        if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not 1 <= ms < 1e9:
            raise DsoError(f"a timeout must be at least 1 ms, not {ms!r}")
        return int(ms)

    def _op_timeout(self, conn: _Conn, h: dict, payload: bytes):
        conn.timeout_ms = self._checked_timeout(h["ms"])
        return _OK, b""

    def _op_status(self, conn: _Conn, h: dict, payload: bytes):
        self._look_at_unusable_boards(_FILES_WAIT_S)
        status = self.status_v2() if conn.protocol >= PROTOCOL else self.status_v1()
        return {"ok": True, "status": status}, b""

    def _op_activity(self, conn: _Conn, h: dict, payload: bytes):
        text = h.get("text")
        text = None if text is None else str(text)
        changed = text != conn.activity
        conn.activity = text
        now = time.monotonic()
        if changed and (text is None or now - conn.activity_pub >= 1.0):
            conn.activity_pub = now
            self._changed()
        return _OK, b""

    def _op_ask_release(self, conn: _Conn, h: dict, payload: bytes):
        """Ask the holder (through its event subscription) to let go. Delivered only if it listens."""
        broker = self._broker_of(conn)
        broker.check(conn.client)
        holder = broker.holder
        if holder is None or holder is conn.client:
            return {"ok": True, "delivered": False}, b""
        event = {"event": "release_request", "target": holder.id, "from": conn.client.public()}
        delivered = self._publish_about(conn, event, lambda s: s.client_id == holder.id)
        return {"ok": True, "delivered": delivered}, b""

    def _publish_about(self, conn: _Conn, event: dict, wanted: Callable[[Subscriber], bool]) -> bool:
        """Publish an event about `conn`'s instrument. A meter's go to protocol-2 subscriptions only."""
        lowest = 1 if conn.slot is None else PROTOCOL
        return self._hub.publish(lambda s: event if s.protocol >= lowest and wanted(s) else None)

    def _op_override(self, conn: _Conn, h: dict, payload: bytes):
        """Pre-empt the holder for good and take the scope (MetriDeck only).

        Replies after the holder's cleanup has run, with the caller already holding (ahead of the queue)."""
        c = conn.client
        if c.kind != "gui":
            raise DsoError("only MetriDeck can override")
        if conn.out_session is not None:
            raise DsoError("a supply or load is taken over with out_override")
        broker = self._broker_of(conn)
        broker.check(c)
        if broker.holder is c:
            return {"ok": True, "revoked": None}, b""
        prev = broker.revoke(c)
        if prev is None:
            if broker.holder is c:           # it waited while a meter's port was closed, and was then granted
                conn.explicit += 1
                return {"ok": True, "revoked": None, "granted": True}, b""
            return {"ok": True, "revoked": None}, b""
        conn.explicit += 1                   # the overrider holds now; its normal `release` lets go
        self._say_preempted(conn, prev)
        return {"ok": True, "revoked": prev.public()}, b""

    def _say_preempted(self, conn: _Conn, prev: ClientInfo) -> None:
        c = conn.client
        log.info("%s (PID %s) pre-empted %s (PID %s)", c.name, c.pid, prev.name, prev.pid)
        self._publish_about(conn, {"event": "preempted", "target": prev.id, "by": c.public()},
                            lambda s: s.client_id in (None, prev.id))

    # ---- meter ops -------------------------------------------------------------------
    # Each checks its arguments before the slot sees it: a refused op neither queues nor opens the port.
    @staticmethod
    def _meter_only(conn: _Conn) -> None:
        if conn.slot is None or conn.slot.config.model == "openlcr":
            raise DsoError("not a Fluke connection")

    @staticmethod
    def _lcr_only(conn: _Conn) -> None:
        if conn.slot is None or conn.slot.config.model != "openlcr":
            raise DsoError("not an OpenLCR connection")

    @staticmethod
    def _meter_op(conn: _Conn, fn: Callable[[FlukeLink], object], **options):
        """The `started` frame tells the client that any queueing is over: its deadline runs from here."""
        return conn.slot.run(conn, fn, started=lambda: conn.send({"started": True}), **options)

    def _op_fluke_identity(self, conn: _Conn, h: dict, payload: bytes):
        self._meter_only(conn)
        return {"ok": True, "identity": self._meter_op(conn, lambda link: link.identity)}, b""

    def _op_fluke_exchange(self, conn: _Conn, h: dict, payload: bytes):
        self._meter_only(conn)
        command, reply = h.get("command"), h.get("reply")
        timeout_s, retry = h.get("timeout_s"), h.get("retry_rejected", False)
        single = h.get("single_resend", False)
        if payload or "command_hex" in h:
            raise DsoError("fluke_exchange takes a text command only, no raw bytes")
        if not isinstance(command, str) or not FLUKE_COMMAND.fullmatch(command):
            raise DsoError(f"fluke_exchange: {command!r} is not one Fluke command")
        if command[:2] in _RESERVED_COMMANDS:
            raise DsoError(f"fluke_exchange does not send {command[:2]}: it has an operation of its own, "
                           "or is not available through the service")
        if not isinstance(reply, str) or reply not in Reply.__members__:
            raise DsoError(f"fluke_exchange: reply must be one of {', '.join(Reply.__members__)}")
        if timeout_s is not None and not (type(timeout_s) in (int, float) and 0 < timeout_s <= _MAX_TIMEOUT_S):
            raise DsoError(f"fluke_exchange: timeout_s must be more than 0 and at most {_MAX_TIMEOUT_S}")
        if not isinstance(retry, bool):
            raise DsoError("fluke_exchange: retry_rejected must be true or false")
        if not isinstance(single, bool):
            raise DsoError("fluke_exchange: single_resend must be true or false")
        if single and command[:2] not in _SINGLE_RESEND_COMMANDS:
            raise DsoError(f"fluke_exchange: single_resend is only for the stop-recording download "
                           f"({', '.join(_SINGLE_RESEND_COMMANDS)}), not {command[:2]}")
        data = self._meter_op(conn, lambda link: link.exchange(command, Reply[reply], timeout_s=timeout_s,
                                                               retry_rejected=retry, single_resend=single))
        return _OK, data

    def _op_fluke_program_setup(self, conn: _Conn, h: dict, payload: bytes):
        self._meter_only(conn)
        parse_setup(payload)                 # only a whole, sound setup block ever goes to the meter
        self._meter_op(conn, lambda link: link.program_setup(payload))
        return _OK, b""

    def _op_fluke_settle_command(self, conn: _Conn, h: dict, payload: bytes):
        self._meter_only(conn)
        command = h.get("command")
        if command not in ("RI", "DS"):
            raise DsoError(f"fluke_settle_command takes RI or DS, not {command!r}")
        self._meter_op(conn, lambda link: link.settle_command(command))
        return _OK, b""

    def _op_fluke_resync(self, conn: _Conn, h: dict, payload: bytes):
        self._meter_only(conn)
        self._meter_op(conn, lambda link: link.resync())
        return _OK, b""

    def _op_fluke_power_off(self, conn: _Conn, h: dict, payload: bytes):
        self._meter_only(conn)
        self._meter_op(conn, lambda link: link.power_off(), powers_off=True)
        return _OK, b""

    # ---- OpenLCR ops -----------------------------------------------------------------
    @staticmethod
    def _check_lcr_cmd(op: str, cmd: object) -> str:
        if not isinstance(cmd, str) or not cmd.strip() or "\r" in cmd or "\n" in cmd:
            raise DsoError(f"{op}: cmd must be a single non-empty ASCII line, not {cmd!r}")
        return cmd.strip()

    @staticmethod
    def _check_lcr_timeout(op: str, timeout_s: object) -> float | None:
        if timeout_s is None:
            return None
        if not (type(timeout_s) in (int, float) and 0 < timeout_s <= _MAX_TIMEOUT_S):
            raise DsoError(f"{op}: timeout_s must be more than 0 and at most {_MAX_TIMEOUT_S}")
        return float(timeout_s)

    def _op_lcr_identity(self, conn: _Conn, h: dict, payload: bytes):
        self._lcr_only(conn)
        ident = self._meter_op(conn, lambda link: link.identity)
        value = ident.to_dict() if hasattr(ident, "to_dict") else str(ident)
        return {"ok": True, "identity": value}, b""

    def _op_lcr_query(self, conn: _Conn, h: dict, payload: bytes):
        self._lcr_only(conn)
        cmd = self._check_lcr_cmd("lcr_query", h.get("cmd"))
        timeout_s = self._check_lcr_timeout("lcr_query", h.get("timeout_s"))
        if "begin_marker" in h or "end_marker" in h:
            begin, end = h.get("begin_marker"), h.get("end_marker")
            if not isinstance(begin, str) or not begin or not isinstance(end, str) or not end:
                raise DsoError("lcr_query: begin_marker and end_marker must be non-empty strings")
            lines = self._meter_op(
                conn,
                lambda link: link.read_framed_block(cmd, begin, end, timeout_s=timeout_s or 10.0),
            )
            return {"ok": True, "lines": lines}, b""
        reply = self._meter_op(conn, lambda link: link.query(cmd, timeout_s=timeout_s))
        return {"ok": True, "reply": reply}, b""

    def _op_lcr_write(self, conn: _Conn, h: dict, payload: bytes):
        self._lcr_only(conn)
        cmd = self._check_lcr_cmd("lcr_write", h.get("cmd"))
        self._meter_op(conn, lambda link: link.write(cmd))
        return _OK, b""

    def _op_lcr_screen(self, conn: _Conn, h: dict, payload: bytes):
        self._lcr_only(conn)
        timeout_s = self._check_lcr_timeout("lcr_screen", h.get("timeout_s"))
        bmp = self._meter_op(conn, lambda link: link.read_screen_bmp(timeout_s=timeout_s or 10.0))
        return _OK, bmp

    # ---- generic SCPI slot ops (Phase 3A YAML profiles & plugin drivers) --------------
    @staticmethod
    def _scpi_slot_only(conn: _Conn) -> None:
        if conn.protocol < PROTOCOL:
            raise DsoError(f"SCPI slot op needs protocol {PROTOCOL}")
        if conn.slot is None:
            raise DsoError("SCPI slot op requires a configured instrument slot")
        from ..drivers.loader import REGISTRY

        if REGISTRY.get(conn.slot.config.model) is None:
            raise DsoError(
                f"SCPI slot op is only valid on SCPI profile/plugin slots, not {conn.slot.config.model!r}"
            )
        if conn.slot.engine is not None:
            raise DsoError(f"{conn.slot.config.id} is a protected supply or load: it is switched and set only "
                           "through its output engine (out_* operations)")
        if conn.slot.board is not None:
            raise DsoError(f"{conn.slot.config.id} is an I/O board: nothing is sent to it but what its description file "
                           "names, and that by its controller")

    def _op_scpi_write(self, conn: _Conn, h: dict, payload: bytes):
        self._scpi_slot_only(conn)
        cmd = self._check_lcr_cmd("scpi_write", h.get("cmd"))
        conn.slot.scpi_write(conn, cmd, started=lambda: conn.send({"started": True}))
        return _OK, b""

    def _op_scpi_on_release(self, conn: _Conn, h: dict, payload: bytes):
        self._scpi_slot_only(conn)
        cmd = None if h.get("cmd") is None else self._check_lcr_cmd("scpi_on_release", h["cmd"])
        conn.slot.send_on_release(conn.client, cmd)
        return _OK, b""

    def _op_scpi_on_leave(self, conn: _Conn, h: dict, payload: bytes):
        self._scpi_slot_only(conn)
        cmd = None if h.get("cmd") is None else self._check_lcr_cmd("scpi_on_leave", h["cmd"])
        conn.slot.send_on_leave(conn.client, cmd)
        return _OK, b""

    def _op_scpi_query(self, conn: _Conn, h: dict, payload: bytes):
        if conn.slot is not None and conn.slot.engine is not None:
            return self._op_out_query(conn, h, payload)
        self._scpi_slot_only(conn)
        cmd = self._check_lcr_cmd("scpi_query", h.get("cmd"))
        timeout_s = self._check_lcr_timeout("scpi_query", h.get("timeout_s"))

        def _do(link):
            prev = getattr(link, "timeout_ms", None)
            if timeout_s is not None and prev is not None:
                link.timeout_ms = int(timeout_s * 1000)
            try:
                return link.query(cmd)
            finally:
                if timeout_s is not None and prev is not None:
                    link.timeout_ms = prev

        reply = conn.slot.scpi_query(conn, cmd, _do, started=lambda: conn.send({"started": True}))
        return {"ok": True, "reply": reply}, b""

    def _op_scpi_query_binary(self, conn: _Conn, h: dict, payload: bytes):
        self._scpi_slot_only(conn)
        cmd = self._check_lcr_cmd("scpi_query_binary", h.get("cmd"))
        timeout_s = self._check_lcr_timeout("scpi_query_binary", h.get("timeout_s"))

        def _do(link):
            prev = getattr(link, "timeout_ms", None)
            if timeout_s is not None and prev is not None:
                link.timeout_ms = int(timeout_s * 1000)
            try:
                if hasattr(link, "query_binary"):
                    return link.query_binary(cmd)
                link.write(cmd)
                return link.read_raw()
            finally:
                if timeout_s is not None and prev is not None:
                    link.timeout_ms = prev

        raw = conn.slot.scpi_query(conn, cmd, _do, started=lambda: conn.send({"started": True}))
        return _OK, raw

    # ---- protected supplies and loads (`metrideck.outputs`) ---------------------------------------------
    @staticmethod
    def _engine_of(conn: _Conn):
        if conn.out_session is None or conn.slot is None or conn.slot.engine is None:
            raise DsoError("this connection is not to a protected supply or load")
        if conn.ended:
            raise DsoError("this session has ended")
        return conn.slot.engine

    @staticmethod
    def _auth(conn: _Conn, h: dict):
        """The decision's authorization. `"now"`: a script's call, decided when it was made: `decided_ago`
        seconds before it went out, counted back from when it arrived here; or, if earlier, `decided_at` (the
        program's own `time.perf_counter()`, this service's clock: see `_deadline`), which also counts the time it
        took to get here."""
        from ..outputs.engine import Auth

        epoch = h.get("epoch")
        if epoch == "now":
            ago = _finite(h.get("decided_ago"))
            if ago is None or ago < 0:
                raise DsoError("a decision \"now\" must say how long it waited (decided_ago): this program is "
                               "older than the service")
            at = _finite(h.get("decided_at"))
            if at is None:
                raise DsoError("a decision \"now\" must say when it was taken (decided_at): this program is older "
                               "than the service")
            if at > conn.received_at:
                raise DsoError("a decision \"now\" taken after it arrived cannot be this computer's (decided_at)")
            when = min(at, conn.received_at - min(ago, 3600.0))     # (the same clock: see `_deadline`)
            return conn.slot.engine.auth(conn.out_session, decided_at=when)
        if epoch is None:
            return None
        if isinstance(epoch, bool) or not isinstance(epoch, int):
            raise DsoError(f"the decision's epoch must be a whole number or \"now\", not {epoch!r}")
        return Auth(conn.out_session, epoch)

    @staticmethod
    def _deadline(conn: _Conn, h: dict) -> float:
        """Until when (`time.perf_counter()`) the program waits for the answer, read whole or not at all: when it
        was decided (`decided_at`), until when it is waited for (`deadline_at`), both on the program's own
        `time.perf_counter()`, and how long was left as it went out (`expires_in`). The service listens only on
        this computer, so that is this clock: a decision that lies ahead of its arrival, or a deadline before its
        decision, is not one this clock can give, and is refused. The deadline is the earlier of `deadline_at`
        and `expires_in` from the arrival (its way here counts), and never more than the engine is waited for."""
        left, at, decided = (_finite(h.get(k)) for k in ("expires_in", "deadline_at", "decided_at"))
        if left is None or at is None or decided is None:
            missing = [k for k, v in (("expires_in", left), ("deadline_at", at), ("decided_at", decided)) if v is None]
            raise DsoError(f"the request does not say, as a number, {' and '.join(missing)}: when it was decided and "
                           "until when it is waited for (a program older than the service, or one that is broken)")
        if decided > conn.received_at or at < decided:
            raise DsoError("the request's times cannot be this computer's: decided after it arrived, or waited for "
                           "until before it was decided")
        return min(at, conn.received_at + min(left, _ENGINE_WAIT_S))

    @staticmethod
    def _left(deadline: float, what: str) -> float:
        """How long the engine may take; a change whose time already ran out is refused before anything is done."""
        left = deadline - time.perf_counter()
        if left <= 0:
            raise ScopeTimeout(f"{what}: its time ran out before it arrived, so nothing was done")
        return left

    @staticmethod
    def _incarnation(engine, h: dict) -> None:
        """A decision taken on what an engine showed holds only for that engine (not one started since)."""
        inc = h.get("expected_incarnation")
        if not isinstance(inc, str) or not inc:
            raise DsoError("the request does not say which engine it was decided on (expected_incarnation)")
        if inc != engine.incarnation:
            raise StaleDecision(f"{engine.instrument_id}: the service was restarted since you looked: look again")

    @staticmethod
    def _number(h: dict, key: str) -> float | None:
        value = h.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key} must be a number, not {value!r}")
        try:
            return float(value)
        except OverflowError:
            raise ValueError(f"{key} is far out of range") from None

    @staticmethod
    def _switch(h: dict) -> bool | None:
        on = h.get("on")
        if on is not None and not isinstance(on, bool):
            raise ValueError(f"on must be true, false or null, not {on!r}")
        return on

    @staticmethod
    def _op_id(h: dict, key: str = "op_id", *, off: bool = False) -> str | None:
        """The request's own id, whole: a resend with it gets the first result. One that is not 1 to 64
        printable characters is refused, except for an OFF or a Safe State, which then go ahead without one
        (done again if resent: never mistaken for another)."""
        value = h.get(key)
        if value is None:
            return None
        if isinstance(value, str) and 0 < len(value) <= _OP_ID_MAX and value.isprintable() and value.isascii():
            return value
        if off:
            return None
        raise ValueError(f"{key} must be 1 to {_OP_ID_MAX} printable characters")

    def _op_out_view(self, conn: _Conn, h: dict, payload: bytes):
        from ..outputs.wire import to_wire

        return {"ok": True, "view": to_wire(self._engine_of(conn).view())}, b""

    def _op_out_status(self, conn: _Conn, h: dict, payload: bytes):
        from ..outputs.wire import to_wire

        engine = self._engine_of(conn)
        return {"ok": True, "view": to_wire(engine.status(conn.out_session, measure=h.get("measure") is not False))}, b""

    def _op_out_query(self, conn: _Conn, h: dict, payload: bytes):
        engine = self._engine_of(conn)
        cmd = self._check_lcr_cmd("out_query", h.get("cmd"))
        return {"ok": True, "reply": engine.query(conn.out_session, cmd)}, b""

    def _op_out_apply(self, conn: _Conn, h: dict, payload: bytes):
        from ..outputs.wire import to_wire

        engine = self._engine_of(conn)
        on = self._switch(h)
        refused, (auth, volts, amps, deadline) = self._settings_of(
            on, lambda: (self._auth(conn, h), self._number(h, "volts"), self._number(h, "amps"),
                         self._deadline(conn, h)), 4)
        # what an ON was decided on (an OFF ignores it)
        expect = {} if on is not True else {"expect_volts": self._number(h, "expect_volts"),
                                             "expect_amps": self._number(h, "expect_amps")}
        timeout = self._timeout(on, deadline, f"{engine.instrument_id} {h.get('channel', '')}")
        result = engine.apply(conn.out_session, auth, str(h.get("channel", "")), volts=volts, amps=amps, on=on,
                              op_id=self._op_id(h, off=on is False), renew=h.get("renew") is True,
                              timeout=timeout, deadline=deadline, decided_at=_finite(h.get("decided_at")), **expect)
        self._then_refuse(refused, result)
        return {"ok": True, "result": to_wire(result)}, b""

    @staticmethod
    def _settings_of(on: bool | None, read: Callable[[], tuple], n: int) -> tuple[Exception | None, tuple]:
        """What a change asks for, checked. For an OFF a request the service cannot take (a value that is not a
        number, a decision it cannot check, a time it cannot read) still switches off: nothing else is done,
        and the refusal is raised once the OFF is done (`_then_refuse`)."""
        try:
            return None, read()
        except (ValueError, DsoError, TypeError, OverflowError) as exc:
            if on is not False:
                raise
            return (exc if isinstance(exc, (ValueError, DsoError)) else ValueError(str(exc))), (None,) * n

    def _timeout(self, on: bool | None, deadline: float | None, what: str) -> float:
        """How long the engine is waited for. An OFF goes out whatever its time says (waited for until then, or
        not at all once it has passed); anything else whose time has passed is refused."""
        if on is False:
            return _ENGINE_WAIT_S if deadline is None else max(0.0, deadline - time.perf_counter())
        return self._left(deadline, what)

    @staticmethod
    def _then_refuse(refused: Exception | None, result: Any) -> None:
        """The refusal, once the OFF is done, saying what is known of that OFF."""
        from ..outputs.engine import off_outcome

        if refused is None:
            return
        cls = ValueError if isinstance(refused, ValueError) else DsoError
        raise cls(f"{refused} ({off_outcome(getattr(result, 'output', None))}; nothing else was changed)") \
            from refused

    def _op_out_apply_load(self, conn: _Conn, h: dict, payload: bytes):
        from ..outputs.wire import to_wire

        engine = self._engine_of(conn)
        on = self._switch(h)

        def read() -> tuple:
            mode, expected = h.get("mode"), h.get("expected_mode")
            for key, value in (("mode", mode), ("expected_mode", expected)):
                if value is not None and not isinstance(value, str):
                    raise ValueError(f"{key} must be a name, not {value!r}")
            return self._auth(conn, h), (mode, expected), self._number(h, "level"), self._deadline(conn, h)
        refused, (auth, modes, level, deadline) = self._settings_of(on, read, 4)
        mode, expected = modes or (None, None)
        expect = {} if on is not True else {"expect_level": self._number(h, "expect_level")}
        timeout = self._timeout(on, deadline, f"{engine.instrument_id} input")
        result = engine.apply_load(conn.out_session, auth, mode=mode, level=level, on=on, expected_mode=expected,
                                   op_id=self._op_id(h, off=on is False), renew=h.get("renew") is True,
                                   timeout=timeout, deadline=deadline, decided_at=_finite(h.get("decided_at")),
                                   **expect)
        self._then_refuse(refused, result)
        return {"ok": True, "result": to_wire(result)}, b""

    def _op_out_safe_state(self, conn: _Conn, h: dict, payload: bytes):
        from ..outputs.wire import to_wire

        engine = self._engine_of(conn)
        stop = engine.safe_state(conn.out_session, request_id=self._op_id(h, "request_id", off=True))
        return {"ok": True, "result": to_wire(stop), "view": to_wire(engine.view())}, b""

    def _power_off_of(self, pid: int) -> Callable[[], bool]:
        with self._state:
            return bench.power_off_of(pid, [slot.engine for slot in self._slots.values() if slot.engine is not None])

    def _op_bench_safe(self, conn: _Conn, h: dict, payload: bytes):
        """On any connection: every supply, load and I/O board, also one that is being removed."""
        with self._state:
            slots, unusable = dict(self._slots), dict(self._unusable)
            boards = {ident: slot.board for ident, slot in slots.items() if slot.board is not None}
        stop = bench.safe_bench({ident: slot.engine for ident, slot in slots.items() if slot.engine is not None}, boards,
                                by=conn.client.name, pid=conn.client.pid, timeout=bench.WITHIN_S)
        failed = {r.instrument for r in stop.results if r.outcome == "failed"}
        done = {r.instrument for r in stop.results} - failed
        changing = any(io.closed and ident not in done for ident, io in boards.items())
        if unusable:                    # (only now: a Safe State waits for no file)
            self._look_at_unusable_boards(_FILES_WAIT_S)
        if changing and self._reload_lock.acquire(timeout=_NEW_CONTROLLER_WAIT_S):
            self._reload_lock.release()                 # its changed description file has been taken over now
        if unusable or changing:
            with self._state:
                slots, unusable = dict(self._slots), dict(self._unusable)
            new = {ident: slot.board for ident, slot in slots.items()
                   if slot.board not in (None, boards.get(ident)) and ident not in done}
            stop = stop.without(new).and_also(bench.safe_bench({}, new, by=conn.client.name, pid=conn.client.pid,
                                                               timeout=bench.WITHIN_S))
        stop = stop.and_failed([*self._nobody_looks_after(slots.values()), *(
            bench.BenchResult(ident, "all outputs", "failed", f"it cannot be used: {why}") for ident, why in unusable.items())])
        return _OK, json.dumps(dataclasses.asdict(stop)).encode("utf-8")

    def _nobody_looks_after(self, slots: Iterable[InstrumentSlot]) -> list[bench.BenchResult]:
        """What is on record as switched on, by instruments that no slot has: nobody can switch it off."""
        try:
            left = self._supplies_left(slots) + self._boards.left
        except OSError as exc:
            log.error("the notes about supplies and loads cannot be read: %s", exc)
            return [bench.BenchResult("the service", "notes", "failed", f"what earlier instruments left on is not known: {exc}")]
        return [bench.BenchResult(f"{entry['model']} on {entry['endpoint']}", channel, "failed", bench.what_to_do(entry))
                for entry in left for channel in entry["outputs"]]

    def _supplies_left(self, slots: Iterable[InstrumentSlot]) -> list[dict]:
        """As `Boards.left`: supplies and loads that may still be on, and that no slot has."""
        here = {record_key(slot.config.model, slot.config.endpoint) for slot in slots}
        return [{"model": entry["model"], "endpoint": entry["endpoint"],
                 "outputs": sorted({r["channel"] for r in entry["records"]})}
                for key, entry in self._supply_records().entries().items() if key not in here and entry.get("records")]

    def _op_forget_left(self, conn: _Conn, h: dict, payload: bytes):
        """A person has looked at what nobody looks after any more: it is off. Only for what is not in the list, and for one
        `model` at a time: another instrument may have had the same port, or has it now."""
        endpoint, model = str(h.get("endpoint", "")).strip(), h.get("model")

        def there(other: object) -> bool:
            return str(other).strip().casefold() == endpoint.casefold()
        with self._reload_lock:                 # nothing is added or removed meanwhile
            with self._state:
                slots, unusable = list(self._slots.values()), dict(self._unusable)
                known = {**{c.id: c for c in self._wanted.values()}, **{slot.config.id: slot.config for slot in slots}}
            listed = {record_key(c.model, c.endpoint): ident for ident, c in known.items() if there(c.endpoint)}
            supplies, boards = ([e for e in left if there(e["endpoint"]) and model in (None, e["model"])]
                                for left in (self._supplies_left(slots), self._boards.left))
            for entry in supplies + boards:
                if (ident := listed.get(record_key(entry["model"], entry["endpoint"]))) in unusable:
                    raise DsoError(f"{launch.cannot_be_used(ident, unusable[ident])}. It is made safe then. To forget it, "
                                   "remove it first")
                if ident is not None:
                    raise DsoError(f"{endpoint} is in the instrument list, as {ident}: make that one safe instead")
            if not supplies and not boards and listed:
                raise DsoError(f"nothing is on record for {endpoint} but what is in the instrument list, as "
                               f"{', '.join(listed.values())}: make that one safe instead")
            if len(models := sorted({e["model"] for e in supplies + boards})) > 1:
                raise DsoError(f"more than one instrument has left something on at {endpoint}. Say which one you have looked "
                               "at: " + ", or ".join(f"--model {each}" for each in models))
            for store, left in ((self._supply_records(), supplies), (self._boards.notes(), boards)):
                for entry in left:
                    key = record_key(entry["model"], entry["endpoint"])
                    old = store.load(key) or {}
                    store.save_state(key, model=entry["model"], endpoint=entry["endpoint"], identity=None, records=[],
                                     latch=old.get("latch"))
                    log.warning("%s on %s: %s may have been on; %s (PID %s) says that somebody has looked", entry["model"],
                                entry["endpoint"], ", ".join(entry["outputs"]), conn.client.name, conn.client.pid)
        self._look_for_boards_left()
        self._changed()
        return {"ok": True, "forgotten": supplies + boards}, b""

    def _op_out_release(self, conn: _Conn, h: dict, payload: bytes):
        released, moved = self._engine_of(conn).release_control(conn.out_session)
        return {"ok": True, "released": released, "moved": None if moved is None else list(moved)}, b""

    def _op_out_keep(self, conn: _Conn, h: dict, payload: bytes):
        engine = self._engine_of(conn)
        with self._state:               # (either before its program is stopped, or not at all)
            if conn.next_session is not None:
                raise Interrupted("this program was stopped just now")
            conn.out_keep = h.get("keep") is True
            engine.set_keep_outputs_on(conn.out_session, conn.out_keep)
        return _OK, b""

    def _op_out_acknowledge_off(self, conn: _Conn, h: dict, payload: bytes):
        generation = h.get("generation")
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise DsoError("a confirmation must say which OFF it is about (generation)")
        engine = self._engine_of(conn)
        self._incarnation(engine, h)        # an OFF of another engine is another OFF, whatever its number
        deadline = self._deadline(conn, h)
        engine.acknowledge_off(conn.out_session, str(h.get("channel", "")), generation=generation,
                               timeout=self._left(deadline, f"{engine.instrument_id}: the confirmation"),
                               deadline=deadline)
        return _OK, b""

    def _op_out_rearm(self, conn: _Conn, h: dict, payload: bytes):
        from ..outputs.wire import to_wire

        engine = self._engine_of(conn)
        self._incarnation(engine, h)
        deadline = self._deadline(conn, h)
        self._left(deadline, f"{engine.instrument_id}: enabling it again")
        auth = engine.rearm(conn.out_session, int(h.get("revision", -1)), deadline=deadline)
        return {"ok": True, "auth": to_wire(auth)}, b""

    def _op_out_override(self, conn: _Conn, h: dict, payload: bytes):
        from ..outputs.wire import to_wire

        engine = self._engine_of(conn)
        self._incarnation(engine, h)
        deadline = self._deadline(conn, h)
        timeout = self._left(deadline, f"{engine.instrument_id}: the override")
        result = engine.override(conn.out_session, expected_controller=str(h.get("expected_controller")),
                                 expected_epoch=int(h.get("expected_epoch", -1)),
                                 expected_incarnation=engine.incarnation, timeout=timeout, deadline=deadline)
        return {"ok": True, "result": to_wire(result)}, b""

    def _op_out_told(self, conn: _Conn, h: dict, payload: bytes):
        """The program has received the answer that these outputs are ON (its `on`): only then are they left on
        when it ends (`OutputEngine.acknowledge_on`). An answer sent is not an answer received."""
        engine = self._engine_of(conn)
        on = h.get("on")
        if not isinstance(on, list) or not all(isinstance(x, list) and len(x) == 2 and isinstance(x[0], str)
                                               for x in on):
            raise DsoError("what a program was told is on must be a list of outputs, each with which ON it is (on)")
        engine.acknowledge_on(conn.out_session, [(ch, gen) for ch, gen in on])
        return _OK, b""

    def _op_out_end(self, conn: _Conn, h: dict, payload: bytes):
        """End the session: `clean` leaves what it switched on as it is; otherwise it is switched off, unless
        the client opted out. Then the client says bye."""
        from ..outputs.wire import to_wire

        engine = self._engine_of(conn)
        if conn.out_urgent:
            raise DsoError("the urgent connection ends nothing")
        conn.ends()
        results = engine.end_session(conn.out_session, clean=h.get("clean") is not False)
        return {"ok": True, "results": to_wire(results)}, b""

    # ---- stopping a program (see stopped.py) ------------------------------------------------------------
    @staticmethod
    def _pid_from_a_window(conn: _Conn, h: dict) -> int:
        if conn.client.kind != "gui":
            raise DsoError("only the MetriDeck window can stop a program, or allow it again")
        pid = h.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int):
            raise DsoError(f"which program? pid must be a whole number, not {pid!r}")
        return pid

    def _op_stop_program(self, conn: _Conn, h: dict, payload: bytes):
        """The one that controls `instrument` just now, by the session `controller` of the process `pid`, or nothing is
        done. Two windows may ask for it at once: both get the results."""
        pid, instrument, controller = self._pid_from_a_window(conn, h), h.get("instrument"), h.get("controller")
        if pid and pid == conn.client.pid:
            raise DsoError("that is this window itself")
        with self._state:
            if self._stopping:
                raise DsoError("the MetriDeck service is stopping")
            stop = next((s for s in self._stops.values() if (instrument, controller) in s[0]), None)
            if stop is None:
                its = next((c for c in self._conns if c.client.pid == pid and c.session == controller
                            and self._is_in_control(c, instrument)), None)
                if its is None:
                    raise StaleDecision(f"{instrument} is not controlled by that program any more: look again")
                had = self._take_sessions_locked(its)
                program = self._programs.stop(its.program, its.client.name)
                self._stops[program.pid] = lost, results = {(each.instrument, each.session) for each in had}, Future()
        if stop is not None:
            return _OK, stop[1].result()
        try:
            log.warning("%s (PID %s) was stopped by %s", program.name, pid, conn.client.name)
            self._changed()
            threading.Thread(target=self._until_it_has_ended, args=(program,), name="scope-service-stopped",
                             daemon=True).start()
            is_off = self._power_off_of(pid) if pid else lambda: True
            done = stopped.Stopping(program, stopped.take_away(had, is_off))
            for r in done.results:
                (log.error if r.outcome == "failed" else log.info)(
                    "%s %s after %s: %s %s", r.instrument, r.channel, program.name, r.outcome, r.detail)
            results.set_result(done.as_json())
        except Exception as exc:  # noqa: BLE001 - also for whoever waits for the same
            results.set_exception(exc)
        self._changed()
        return _OK, results.result()

    @staticmethod
    def _is_in_control(conn: _Conn, instrument: object) -> bool:
        if conn.slot is None or conn.slot.config.id != instrument or conn.session is None or conn.out_urgent:
            return False
        return (conn.io or conn.slot.engine).view().controller == conn.session

    def _take_sessions_locked(self, its: _Conn) -> list[stopped.Had]:
        """Stop the program of this connection. What it has of supplies, loads and boards, to be ended: each of its
        connections goes on with a new session, which has nothing. And what it has not switched off yet, or could not,
        although its connection is gone. `StaleDecision`, and nothing is stopped, if it has just closed this one."""
        had, program = [], its.program

        def why() -> str:
            return self._programs.stop(program, its.client.name).words
        for conn in (its, *(c for c in self._conns if c is not its and c.program == program)):
            of = conn.io or (conn.slot and conn.slot.engine)
            if of is None or conn.out_urgent or conn.io_urgent:
                continue
            old, c = conn.session, conn.client
            try:
                was_its = conn.gets(lambda conn=conn, of=of, c=c: (
                    self._boards.open_session(conn, of, conn.slot, c) if conn.io is not None else
                    of.open_session(c.name, pid=c.pid, keep_outputs_on=conn.out_keep)), why)
            except DsoError as exc:                 # it is closed: whoever did that has seen to its outputs
                log.info("%s: %s", conn.slot.config.id, exc)
                continue
            if not was_its:
                if conn is its:
                    raise StaleDecision(f"{conn.slot.config.id} was closed by {c.name} just now: look again")
                continue
            if conn.io is None:
                with contextlib.suppress(DsoError):
                    of.set_keep_outputs_on(old, False)
                for urgent in self._conns:              # (the one it has for a Safe State)
                    if urgent.out_urgent and urgent.slot is conn.slot and urgent.session == old:
                        urgent.gets(lambda conn=conn: conn.session, why)
            had.append(stopped.Had(conn.slot.config.id, of, old, conn.io is not None))
        had += self._ports.stop_program(program)
        taken = {(each.of, each.session) for each in had}
        for ident, slot in self._slots.items() if program > 0 else ():
            if (of := slot.board or slot.engine) is not None:
                had += [each for each in stopped.Had.by_its_process(ident, of, slot.board is not None, program)
                        if (of, each.session) not in taken]
        return had

    def _op_allow_program(self, conn: _Conn, h: dict, payload: bytes):
        pid = self._pid_from_a_window(conn, h)
        with self._state:
            self._programs.allow(pid)
            self._stops.pop(pid, None)
        self._changed()
        return _OK, b""

    def _still_runs(self, program: int) -> bool:
        if program > 0:
            return process_alive(program)
        return any(c.client.id == -program for c in list(self._conns))

    def _forget_ended_programs(self) -> None:
        if self._programs.forget_ended():
            with self._state:
                left = {program.pid for program in self._programs.all()}
                self._stops = {pid: stop for pid, stop in self._stops.items() if pid in left}
            self._changed()

    def _until_it_has_ended(self, program: stopped.StoppedProgram) -> None:
        while program in self._programs.all() and not self._stopped.wait(_ALIVE_EVERY_S):
            self._forget_ended_programs()

    def _op_reload_instruments(self, conn: _Conn, h: dict, payload: bytes):
        if conn.protocol < PROTOCOL:
            raise DsoError(f"reload_instruments needs protocol {PROTOCOL}")
        return {"ok": True, **self.reload_instruments()}, b""

    def why_not_stop(self) -> tuple[list[str], str]:
        """The other programs that are connected, except those that want to stop it too, and what `before_a_stop` says."""
        warning = self.before_a_stop()
        for seconds in (0.0, _SAYS_WHAT_IT_WANTS_S):    # (one that has only just connected may want the same)
            time.sleep(seconds)
            with self._state:
                others = [c.client for c in self._conns if c.client is not None and not c.wants_a_stop]
            if not others:
                break
        return [f"{o.name} (PID {o.pid})" for o in others], warning

    def _op_shutdown(self, conn: _Conn, h: dict, payload: bytes):
        """Stop the service (reply first). Refused while other clients are connected, or if there is something to know first
        (`before_a_stop`), unless `force`: the reply says that then."""
        conn.wants_a_stop = True
        others, warning = self.why_not_stop()
        if not h.get("force"):
            why = [f"clients connected: {', '.join(others)}"] if others else []
            if warning:
                why.append(f"{warning} To switch everything off first, in the right order: metrideck safe. To stop it all "
                           "the same: metrideck service --stop --force")
            if why:
                raise DsoError(". ".join(why))
        elif warning:
            log.warning("%s (PID %s) stops the service all the same. %s", conn.client.name, conn.client.pid, warning)
        conn.bye = True                      # the reply goes out, then this connection ends
        conn.stop_after = True
        return {"ok": True, "warning": warning}, b""
