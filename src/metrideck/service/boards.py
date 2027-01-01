"""I/O boards in the service: one controller for each (`auxio.controller`), and what programs ask of it (`io_*`).

A program that says hello to a board gets a session with its controller. However the connection ends, the controller is
told: after `io_end` that is an orderly end, otherwise the program has crashed and everything is made safe."""
from __future__ import annotations

import json
import logging
import math
import select
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..auxio.contact import steady
from ..auxio.controller import BOARDS_FILE, IoController
from ..auxio.files import as_it_is_now, text_now
from ..auxio.link import open_link
from ..auxio.messages import Message
from ..auxio.profile import IoProfile, fingerprint, io_profile_from_text
from ..auxio.stream import Stream, open_stream
from ..auxio.types import BoardLink
from ..auxio.wire import CAPABILITY, IO_VERSION
from ..errors import DsoError
from ..instruments.registry import InstrumentConfig
from ..outputs.records import ObligationStore, record_key
from ..outputs.wire import to_wire
from .broker import ClientInfo
from .protocol import MAX_PAYLOAD

if TYPE_CHECKING:
    from .slots import InstrumentSlot

log = logging.getLogger("metrideck.service")

_OK = {"ok": True}
_STOP_WITHIN_S = 5.0            # for each board, side by side, when the service stops; and longer for a slow one
_LONGEST_SILENCE_S = 3600.0


class UnusableBoard(ValueError):
    """The options it was added with do not fit its description file (any more)."""


def left_by_the_last_service(folder: Path) -> list[dict]:
    """While no service runs: what may be away from its safe value, by the notes of the last one, as in `Boards.left`. It
    only reads them. `OSError` or `ValueError`: they cannot be read."""
    try:
        notes = json.loads((folder / BOARDS_FILE).read_text("utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(notes, dict):
        raise ValueError("they are damaged")
    return [_left(entry) for entry in notes.values() if isinstance(entry, dict) and entry.get("records")]


def _left(entry: dict) -> dict:
    return {"model": entry.get("model"), "endpoint": entry.get("endpoint"),
            "outputs": sorted({name for record in entry["records"] for name in record.get("outputs", ())})}


class Boards:
    def __init__(self, folder: Callable[[], Path], open_board: Callable[[InstrumentConfig], Stream] | None,
                 power_off_of: Callable[[int], Callable[[], bool]], on_change: Callable[[], None],
                 listed: Callable[[], Iterable[tuple[str, str]]] = lambda: ()) -> None:
        """`folder`: where the notes about the boards are kept. `open_board`: instead of the real connection (tests).
        `power_off_of`: tells of a program, by its process id, whether its supplies and loads are off. `on_change`: a board
        is not as it was. `listed`: model and endpoint of every board, which are locked if the notes are damaged."""
        self._listed = listed
        self._folder, self._open_board, self._power_off_of = folder, open_board, power_off_of
        self._on_change = _Aside(on_change)
        self._notes: ObligationStore | None = None
        self.ops = {
            "io_view": self._view, "io_refresh": self._refresh, "io_read": self._read, "io_errors": self._errors,
            "io_set": self._set, "io_told": self._told, "io_run": self._run, "io_check_timer": self._check_timer,
            "io_all_safe": self._all_safe, "io_safe_state": self._safe_state, "io_rearm": self._rearm,
            "io_end": self._end, "io_describe": self._describe, "io_watch": self._watch, "io_let_go": self._let_go,
            "io_line": self._line, "io_registers": self._registers, "io_write_register": self._write_register,
        }
        self.left: list[dict] = []          # notes of boards that nobody looks after: see `look_for_what_is_left`

    # ---- controllers -------------------------------------------------------------------------------------------
    def controller(self, config: InstrumentConfig) -> IoController | None:
        """The controller of a board (None for any other instrument). It knows what the last one left on record. If its
        file has changed since an output was left away from its safe value, the old description counts until it is safe:
        the new one may not even have that output. Raises `UnusableBoard`."""
        from ..drivers.loader import REGISTRY

        registration = REGISTRY.get(config.model)
        if registration is None or registration.io is None:
            return None
        profile = registration.io
        try:
            profile = as_it_is_now(profile)
        except ValueError as exc:
            log.error("%s: its description file cannot be used any more, so what it said before counts: %s", config.id, exc)
        left = self.notes().load(record_key(config.model, config.endpoint)) or {}
        for text in {r["text"] for r in left.get("records", ()) if isinstance(r.get("text"), str)} - {profile.text}:
            try:
                old = io_profile_from_text(text, source=profile.source)
                old.with_options(config.options_dict)
            except ValueError as exc:                           # (written by another version, or added with other options)
                log.error("%s: the description on record cannot be used (%s)", config.id, exc)
            else:
                profile = old
                log.warning("%s: its description file has changed while something was away from its safe value. That counts "
                            "once everything is safe", config.id)
        try:
            profile = profile.with_options(config.options_dict)
        except ValueError as exc:
            raise UnusableBoard(str(exc)) from exc
        return self._controller(config, profile)

    @staticmethod
    def why_unusable(config: InstrumentConfig) -> str:
        """What is wrong with a board that could not be used, by what its description file says now. Empty: nothing any
        more."""
        from ..drivers.loader import REGISTRY

        registration = REGISTRY.get(config.model)
        if registration is None or registration.io is None:
            return "its description file cannot be read"
        try:
            as_it_is_now(registration.io).with_options(config.options_dict)
        except ValueError as exc:
            return str(exc)
        return ""

    def notes(self) -> ObligationStore:
        if self._notes is None:
            self._notes = ObligationStore(self._folder(), BOARDS_FILE, self._listed)
        return self._notes

    def look_for_what_is_left(self, boards: Iterable[InstrumentConfig], unusable: Iterable[InstrumentConfig] = ()) -> None:
        """Outputs that may be away from their safe values on a board that is not among these: its description file cannot
        be read, or it is no longer in the instrument list. Nobody can switch them then, so at least it is said. One that
        is `unusable` is named (`listed`): it is still in the list, and is made safe once that is corrected."""
        known, before = {record_key(c.model, c.endpoint) for c in boards}, self.left
        listed = {record_key(c.model, c.endpoint): c.id for c in unusable}
        self.left = [{**_left(entry), **({"listed": listed[key]} if key in listed else {})}
                     for key, entry in self.notes().entries().items() if key not in known and entry.get("records")]
        for board in self.left:
            if board not in before:
                log.error("%s on %s: %s may not be at the safe value, and nobody looks after that board: its description file "
                          "cannot be read, or it is not in the instrument list any more", board["model"], board["endpoint"],
                          ", ".join(board["outputs"]))

    def _controller(self, config: InstrumentConfig, profile: IoProfile, latch: dict | None = None) -> IoController:
        notes, key = self.notes(), record_key(config.model, config.endpoint)

        def connect() -> BoardLink:
            return open_link(profile, lambda: open_stream(profile, config.endpoint) if self._open_board is None
                             else self._open_board(config))

        def write(records: list[dict], latch: dict | None) -> None:
            notes.save_state(key, model=config.model, endpoint=config.endpoint, identity=None, latch=latch,
                             records=[{**r, "text": profile.text} for r in records])
        return IoController(profile, connect, instrument_id=config.id, on_state=write, inherited=notes.load(key),
                            latch=latch, on_change=self._on_change)

    @staticmethod
    def what_its_file_says(slot: InstrumentSlot) -> str:
        """Now. Empty if it is gone."""
        return text_now(slot.board.profile) or ""

    def after_a_change_of_its_file(self, slot: InstrumentSlot, text: str, *, only_looks: bool = False) -> IoController | None:
        """The description file is looked at whenever a program opens the board. If `text`, what it says now, is something
        else than before, a new controller for it, which the caller puts in the place of the old one, now closed. While a
        program uses the board, or something is away from its safe value, the old description stays in force, and the view
        says so. Only if the board cannot be reached, the new one may be what it takes, as long as it still has what may be
        on. A file with a mistake is an error for whoever wants to change something; for a program that `only_looks`, or makes
        safe, the old description goes on counting, as it does for `metrideck safe`. With the reload lock held."""
        io = slot.board
        if not text or fingerprint(text) == io.profile.fingerprint:
            io.remark = ""
            return None
        io.remark = "Its description file has changed: that counts once no program uses the board and everything is safe."
        if not io.free():
            return None
        try:
            profile = io_profile_from_text(text, source=io.profile.source).with_options(slot.config.options_dict)
            if profile.id != slot.config.model:
                raise ValueError(f"{profile.source} describes {profile.id!r} now, and no longer {slot.config.model!r}, which "
                                 f"{slot.config.id} is: change it back, or remove the instrument and add it again")
        except ValueError as exc:
            io.remark = f"Its description file cannot be used, so what it said before counts: {exc}"
            if only_looks:
                return None
            raise DsoError(str(exc)) from exc
        if not io.on_record() <= set(profile.outputs) or not io.close(only_if_free=True):
            return None                                         # (or somebody has just opened it)
        latch = io.latch                                        # (only now: there may have been a Safe State until then)
        from ..drivers.loader import REGISTRY

        REGISTRY.reload()
        log.info("%s: its description file has changed, and is read again", slot.config.id)
        return self._controller(slot.config, profile, latch)

    @staticmethod
    def make_all_safe_and_close(ios: Iterable[IoController], why: str, *, power_off: Callable[[], bool]) -> None:
        """Side by side, and not longer than `_STOP_WITHIN_S`: what is not safe by then is on record. `power_off`: see
        `IoController.safe_state`. (A slow board: setting everything, and reading it twice, takes its file's time.)"""
        until = time.monotonic() + _STOP_WITHIN_S
        threads = [(io, threading.Thread(target=make_safe_and_close, args=(io, why, power_off), daemon=True)) for io in ios]
        for io, _thread in threads:
            io.nothing_more(why)
        for _io, thread in threads:
            thread.start()
        for io, thread in threads:
            thread.join(max(0.0, until + 3 * io.profile.takes_its_time_s - time.monotonic()))
            if thread.is_alive():
                log.error("%s: the service stops before the board has been made safe", io.instrument_id)
                io.close()

    # ---- programs ----------------------------------------------------------------------------------------------
    def hello(self, conn: Any, slot: InstrumentSlot, c: ClientInfo, h: dict) -> dict:
        """A program opens the board: what the answer says besides the usual."""
        if h.get("aux_io") != IO_VERSION:
            raise DsoError(f"{slot.config.id} is an I/O board, used through {CAPABILITY}, which this program does not "
                           "speak: update it to the MetriDeck version of the running service")
        conn.io_urgent, conn.io_looks = bool(h.get("io_urgent")), h.get("io_looks") is True
        conn.io, conn.io_session = slot.board, self.open_session(conn, slot.board, slot, c)
        return {"features": [CAPABILITY], "session": conn.io_session, "view": to_wire(slot.board.view())}

    def open_session(self, conn: Any, io: IoController, slot: InstrumentSlot, c: ClientInfo) -> str:
        def on_wait() -> None:
            if _has_gone(conn):
                self.gone(conn)
        only_safe = "was removed from the instrument list, or changed there" if slot.retiring else \
            "was opened only to look at it" if conn.io_looks else ""
        return io.open_session(c.name, pid=c.pid, on_wait=on_wait, keep_outputs_on=c.keep_outputs_on, window=c.kind == "gui",
                               only_safe=only_safe)

    def gone(self, conn: Any) -> None:
        """Its connection has ended. Without `io_end` before, the program has crashed. (If somebody stops it just then, that
        is what ends its session: also what it wanted to be left on goes safe.)"""
        if not conn.goes():
            return
        try:
            if conn.io_urgent:                                  # it was there for one Safe State
                conn.io.end_session(conn.io_session, clean=True)
                return
            log.info("%s (PID %s) ended without closing %s", conn.client.name, conn.client.pid, conn.io.instrument_id)
            for r in conn.io.end_session(conn.io_session, clean=False, power_off=self._power_off_of(conn.client.pid)):
                log.info("%s %s after %s: %s %s", conn.io.instrument_id, r.channel, conn.client.name, r.outcome, r.detail)
        except DsoError as exc:                                 # the service is stopping, and has made it safe
            log.info("%s: %s", conn.io.instrument_id, exc)

    # ---- what they ask: each gets the connection, the request and its payload ----------------------------------
    @staticmethod
    def _of(conn: Any) -> tuple[IoController, str]:
        if conn.io is None:
            raise DsoError("this connection is not to an I/O board")
        if conn.ended:
            raise DsoError("this program has closed the board")
        return conn.io, conn.io_session

    def _view(self, conn: Any, _h: dict, _payload: bytes):
        io, _session = self._of(conn)
        return {"ok": True, "view": to_wire(io.view())}, b""

    def _watch(self, conn: Any, h: dict, _payload: bytes):
        """The view, and the messages after that number, as many as fit into one answer: the others come with the next."""
        io, _session = self._of(conn)
        messages, missed = io.messages.after(_whole(h, "after"))
        return {"ok": True, "view": to_wire(io.view()), "missed": missed}, _what_fits(messages)

    def _describe(self, conn: Any, _h: dict, _payload: bytes):
        """The description that is in force: its file may say something else by now."""
        io, _session = self._of(conn)
        return ({"ok": True, "source": io.profile.source, "options": conn.slot.config.options_dict},
                io.profile.text.encode("utf-8"))

    def _refresh(self, conn: Any, _h: dict, _payload: bytes):
        io, session = self._of(conn)
        return {"ok": True, "view": to_wire(io.refresh(session))}, b""

    def _read(self, conn: Any, h: dict, _payload: bytes):
        io, session = self._of(conn)
        return {"ok": True, "reading": to_wire(io.read(session, _word(h, "channel")))}, b""

    def _errors(self, conn: Any, _h: dict, _payload: bytes):
        io, _session = self._of(conn)
        return _OK, json.dumps(to_wire(io.errors())).encode("utf-8")        # (too much for a header)

    def _set(self, conn: Any, h: dict, _payload: bytes):
        io, session = self._of(conn)
        result = io.set(session, _word(h, "output"), h.get("value"), decided_at=_decided(h))
        return {"ok": True, "result": to_wire(result)}, b""

    def _told(self, conn: Any, h: dict, _payload: bytes):
        """The program has the answer to that `io_set`. That an answer was sent does not say that it arrived."""
        io, session = self._of(conn)
        io.acknowledge(session, _whole(h, "serial"))
        return _OK, b""

    def _run(self, conn: Any, h: dict, _payload: bytes):
        io, session = self._of(conn)
        params = h.get("params")
        if not isinstance(params, dict):
            raise DsoError("the parameters of an action are names with values (params)")
        return {"ok": True, "values": io.run(session, _word(h, "action"), params, decided_at=_decided(h))}, b""

    def _line(self, conn: Any, h: dict, _payload: bytes):
        """What a person has typed. No script gets this: it would get around what the board's file allows."""
        io, session = self._from_the_window(conn, "lines are typed")
        said = io.typed.line(session, _word(h, "text"), decided_at=_decided(h))
        return {"ok": True, "serial": io.typed.serial, "view": to_wire(io.view())}, _what_fits(said)

    def _from_the_window(self, conn: Any, what: str) -> tuple[IoController, str]:
        of = self._of(conn)
        if conn.client.kind != "gui":
            raise DsoError(f"{what} in the MetriDeck window only")
        return of

    def _registers(self, conn: Any, h: dict, _payload: bytes):
        """What stands in a Modbus module, by numbers. Anybody may look."""
        io, session = self._of(conn)
        words = io.typed.registers(session, _whole(h, "device"), _word(h, "table"), _whole(h, "address"), _whole(h, "count"))
        return {"ok": True}, json.dumps(words).encode("utf-8")

    def _write_register(self, conn: Any, h: dict, _payload: bytes):
        """The same goes for this as for a line: see `_line`."""
        io, session = self._from_the_window(conn, "registers are written by hand")
        io.typed.write_register(session, _whole(h, "device"), _word(h, "table"), _whole(h, "address"), _words(h),
                                decided_at=_decided(h))
        return {"ok": True, "serial": io.typed.serial, "view": to_wire(io.view())}, b""

    def _check_timer(self, conn: Any, h: dict, _payload: bytes):
        io, session = self._of(conn)
        seconds = _number(h, "seconds")
        if seconds is None or not 0 < seconds <= _LONGEST_SILENCE_S:
            raise DsoError(f"the silence must be more than 0 and at most {_LONGEST_SILENCE_S:.0f} seconds")
        readings = io.check_timer(session, seconds, decided_at=_decided(h))
        return {"ok": True, "readings": {name: to_wire(r) for name, r in readings.items()}}, b""

    def _all_safe(self, conn: Any, h: dict, _payload: bytes):
        io, session = self._of(conn)
        return {"ok": True, "results": to_wire(io.all_safe(session, unless_another=h.get("unless_another") is True))}, b""

    def _safe_state(self, conn: Any, _h: dict, _payload: bytes):
        io, _session = self._of(conn)
        return {"ok": True, "result": to_wire(io.safe_state(conn.client.name))}, b""

    def _rearm(self, conn: Any, h: dict, _payload: bytes):
        io, session = self._of(conn)
        io.rearm(session, _whole(h, "revision"))
        return _OK, b""

    def _let_go(self, conn: Any, _h: dict, _payload: bytes):
        io, session = self._of(conn)
        io.let_go(session)
        conn.goes()
        return _OK, b""

    def _end(self, conn: Any, h: dict, _payload: bytes):
        """The program has ended by itself: well (`clean`), or because of an error."""
        io, session = self._of(conn)
        conn.ends()
        results = io.end_session(session, clean=h.get("clean") is not False, power_off=self._power_off_of(conn.client.pid))
        return {"ok": True, "results": to_wire(results)}, b""


class _Aside:
    """Calls it on a thread of its own, one at a time, once for all that has come until then: whoever looks after a board
    never waits for a lock of the service."""

    def __init__(self, what: Callable[[], None]) -> None:
        self._what, self._lock, self._is_new, self._runs = what, threading.Lock(), False, False

    def __call__(self) -> None:
        with self._lock:
            self._is_new, runs, self._runs = True, self._runs, True
        if not runs:
            threading.Thread(target=self._run, name="scope-service-io-change", daemon=True).start()

    def _run(self) -> None:
        while True:
            with self._lock:
                self._is_new, self._runs = False, self._is_new
                if not self._runs:
                    return
            try:
                self._what()
            except Exception:  # noqa: BLE001 - the next change is told all the same
                log.exception("a change of an I/O board could not be told")


def _what_fits(messages: Iterable[Message | str]) -> bytes:
    """As many as half of the longest answer holds. (One message, or line, is never as long as that.)"""
    parts, left = [], MAX_PAYLOAD // 2 - 2
    for message in messages:
        part = json.dumps(to_wire(message)).encode("utf-8")
        left -= len(part) + 1
        if left < 0:
            break
        parts.append(part)
    return b"[" + b",".join(parts) + b"]"


def make_safe_and_close(io: IoController, why: str, power_off: Callable[[], bool] | None = None) -> None:
    try:
        failed = [r for r in io.make_safe_and_close(why, power_off=power_off) if r.outcome == "failed"]
    except DsoError as exc:                                     # it was closed already
        log.info("%s: %s", io.instrument_id, exc)
        return
    for r in failed:
        log.error("%s: %s %s (%s)", io.instrument_id, r.channel, r.detail, why)


def _has_gone(conn: Any) -> bool:
    """Called by the connection's own thread while it waits for the board: nobody else reads the socket meanwhile. What
    the program has sent ahead is kept for later."""
    try:
        while select.select([conn.sock], [], [], 0)[0]:
            data = conn.sock.recv(65536)
            if not data:
                return True
            conn.prebuf += data
        return False
    except (OSError, ValueError):
        return True


def _number(h: dict, key: str) -> float | None:
    value = h.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _whole(h: dict, key: str) -> int:
    value = h.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DsoError(f"{key} must be a whole number, not {value!r}")
    return value


def _word(h: dict, key: str) -> str:
    value = h.get(key)
    if not isinstance(value, str):
        raise DsoError(f"which {key}?")
    return value


def _words(h: dict) -> list[int]:
    words = h.get("words")
    if not isinstance(words, list) or not all(isinstance(word, int) and not isinstance(word, bool) for word in words):
        raise DsoError("what is to be written is a list of whole numbers (words)")
    return words


def _decided(h: dict) -> float:
    """When the program decided this, on the clock that all programs of this PC share; never later than now."""
    at = _number(h, "decided_at")
    if at is None:
        raise DsoError("the request does not say when it was decided (decided_at)")
    return min(at, steady())
