"""What a person types for a board in the MetriDeck window: it is sent as it is, and the safety rules hold all the same.

Nobody knows what such a line does. So from the moment it goes out, every output may be away from its safe value because of
this program, and that is on disk before. Afterwards the board has to say who it is, so that no earlier answer is taken for
a later one, and then how every output is, until two answers agree: that counts as what was asked for. An output that was
safe, and says that it is, is safe. One that was not, and says now that it is, is told so once more before that counts
(`Watch._compare`). One that cannot report itself is unknown until it is made safe."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..errors import ExchangeFailed, Interrupted
from .profile import IoProfile
from .types import uncertain

if TYPE_CHECKING:
    from .controller import IoController

log = logging.getLogger(__name__)

LONGEST = 1000                  # characters of one line
_THE_LINE = "the line"
_TRIES = 3


class Typed:
    def __init__(self, io: IoController) -> None:
        self._io = io
        self.serial = 0         # of the last line, for `IoController.acknowledge`: the window knows of what it has done

    def line(self, session: str, text: str, *, decided_at: float | None = None) -> list[str]:
        """Send it, once, and say what has come within `reply_timeout_ms`. What the outputs do then is in the view."""
        io, sent = self._io, []
        _check(text, io.profile)
        s, decided = io._may_change(session, decided_at)

        def last_moment() -> None:
            with io._lock:
                io._check_last_moment_locked(s, decided, _THE_LINE)
                for out in io._outs.values():
                    out.may_be_anything(s, io._clock())
                io._contact.forget_its_timer()
            sent.append(True)

        def work() -> list[str]:
            io._take_control(s, decided)
            io._start_its_timer(_THE_LINE)
            try:
                said = io._exchange(io._board.say, text, last_moment)
            except ExchangeFailed as exc:
                raise uncertain(exc) if sent else exc from exc
            try:
                self._look()
            except (Interrupted, ExchangeFailed):       # (then the view says that nobody knows, until the next round)
                io._next_poll = float("-inf")
            with io._lock:
                self.serial = next(io._serials)
                for out in (o for o in io._outs.values() if o.held and o.by is s):
                    out.serial = self.serial
            return said
        try:
            with io._note.on_record(io._outs, f"{_THE_LINE} was not sent"):
                return io._call(s, work)
        finally:
            if sent:
                log.info("%s: %s typed %r", io.instrument_id, s.name, text)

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
        io._compare()


def _check(text: str, profile: IoProfile) -> None:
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
