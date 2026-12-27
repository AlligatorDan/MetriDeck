"""What a person sends to a board by hand in the MetriDeck window: a line as it is, or registers by their numbers. The safety
rules hold all the same.

Nobody knows what such a command does. So from the moment it goes out, every output may be away from its safe value because of
this program, and that is on disk before. Afterwards the board has to say who it is, so that no earlier answer is taken for
a later one, and then how every output is, until two answers agree: that counts as what was asked for. An output that was
safe, and says that it is, is safe. One that was not, and says now that it is, is told so once more before that counts
(`Watch._compare`). One that cannot report itself is unknown until it is made safe.

Reading registers changes nothing: anybody may, at any time."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..errors import ExchangeFailed, Interrupted
from .address import Table
from .modbus import IN_DOUBT
from .profile import IoProfile
from .registers import check_place, check_words
from .talk import DOUBTS_AT_MOST
from .types import uncertain

if TYPE_CHECKING:
    from .controller import IoController

log = logging.getLogger(__name__)

LONGEST = 1000                  # characters of one line
_TRIES = 3


class Typed:
    def __init__(self, io: IoController) -> None:
        self._io = io
        self.serial = 0         # of the last command, for `IoController.acknowledge`: the window knows of what it has done

    def line(self, session: str, text: str, *, decided_at: float | None = None) -> list[str]:
        """Send it, once, and say what has come within `reply_timeout_ms`. What the outputs do then is in the view."""
        io = self._io
        check_line(text, io.profile)
        return self._send(session, decided_at, "the line", "was not sent", repr(text), lambda: io._start_its_timer("the line"),
                          lambda last_moment: io._exchange(io._board.say, text, last_moment))

    def registers(self, session: str, device: int, table: Table, address: int, count: int) -> list[int]:
        """What stands there, asked once, unless the answer may belong to another question. The module need not be in the file:
        if it does not answer, that is no fault of the others."""
        io = self._io
        check_place(io.profile, device, table, address, count)
        s = io._session(session)

        def work() -> list[int]:
            io._get_ready()
            for _ in range(DOUBTS_AT_MOST):
                io._between(io._board.module_at(device))
                words = io._exchange(io._board.read_raw, device, table, address, count)
                if not io._board.doubtful:
                    return words
            raise ExchangeFailed(IN_DOUBT, kind="garbled", wanted=f"read {table} {address}")
        return io._call(s, work)

    def write_register(self, session: str, device: int, table: Table, address: int, words: list[int], *,
                       decided_at: float | None = None) -> None:
        """One coil, or one value in one register or two. What the outputs do then is in the view."""
        io = self._io
        check_place(io.profile, device, table, address, max(1, len(words)))
        check_words(table, words)
        self._send(session, decided_at, "the register", "was not written", f"{table} {address} = {words}, device {device}",
                   lambda: io._between(io._board.module_at(device)),
                   lambda last_moment: io._exchange(io._board.write_raw, device, table, address, words, last_moment))

    def _send(self, session: str, decided_at: float | None, what: str, not_done: str, in_the_log: str, ready: Callable[[], None],
              send: Callable[[Callable[[], None]], Any]) -> Any:
        io, sent = self._io, []
        s, decided = io._may_change(session, decided_at)

        def last_moment() -> None:
            with io._lock:
                io._check_last_moment_locked(s, decided, what)
                for out in io._outs.values():
                    out.may_be_anything(s, io._clock())
                io._contact.forget_its_timer()
            sent.append(True)

        def work() -> Any:
            io._take_control(s, decided)
            ready()
            said = failure = None
            try:
                said = send(last_moment)
            except ExchangeFailed as exc:
                if not sent or exc.kind == "lost":
                    raise uncertain(exc) if sent else exc from exc
                failure = exc
            try:
                self._look()
            except (Interrupted, ExchangeFailed):       # (then the view says that nobody knows, until the next round)
                io._next_poll = float("-inf")
            if failure is not None:
                raise failure if failure.kind == "refused" else uncertain(failure) from failure
            with io._lock:
                self.serial = next(io._serials)
                for out in (o for o in io._outs.values() if o.held and o.by is s):
                    out.serial = self.serial
            return said
        try:
            with io._note.on_record(io._outs, f"{what} {not_done}"):
                return io._call(s, work)
        finally:
            if sent:
                log.info("%s: %s typed %s", io.instrument_id, s.name, in_the_log)

    def _look(self) -> None:
        """How is every output now?"""
        io = self._io
        try:
            for attempt in range(_TRIES):
                io._between()
                try:
                    io._exchange(io._board.get_in_step)
                    break
                except ExchangeFailed as exc:
                    if exc.kind == "lost" or attempt == _TRIES - 1:
                        raise
        finally:
            io._listening_since = io._clock()           # (nobody has looked at what it has printed since the command)
        outs = [out for out in io._outs.values() if out.spec.readback]
        settles = max((out.spec.settle_ms / 1000 for out in outs), default=0.0)
        with io._lock:
            for out in outs:
                out.moves_until = io._clock() + out.spec.settle_ms / 1000
        io._pause(settles, looks=True)
        for _ in range(_TRIES):
            io._read_until_clear(outs)
            others = [out for out in outs if out.differs and not out.silent]
            if not others:
                break
            with io._lock:                      # (one of the two answers was wrong, or it is still on its way)
                for out in others:
                    out.is_so_then()
        with io._lock:
            for out in outs:                    # (one that changes all the time is as it was last, if it has said anything)
                out.is_new = out.is_new and out.silent
        io._compare()


def check_line(text: str, profile: IoProfile) -> None:
    """Whether it can be sent to such a board at all."""
    if profile.connection.startswith("modbus"):
        raise ValueError(f"{profile.display_name} speaks Modbus: it has registers, and no lines")
    if not text.strip():
        raise ValueError("there is nothing to send")
    if "\n" in text or "\r" in text:
        raise ValueError("one line at a time: this is more than one")
    if len(text) > LONGEST:
        raise ValueError(f"{len(text)} characters are too long for one line: at most {LONGEST}")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"the character {text[exc.start]!a} cannot be sent") from None
