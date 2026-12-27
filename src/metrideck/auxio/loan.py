"""A board's port in other hands: a person uses it as a terminal, because the board does not do what its file says.

Meanwhile MetriDeck asks the board nothing. Nobody knows what is typed there, so from the first line on every output may be away
from its safe value, and that is on disk before it is sent. Once the port is back, it is as if an earlier service had left the
board so: as soon as it says who it is, everything is made safe. Whoever has to make it safe takes the port back (`end`)."""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ..errors import DsoError
from .journal import hms

if TYPE_CHECKING:
    from ..drivers.protocols import SafeStateResult
    from .controller import IoController


class Loan:
    def __init__(self, io: IoController) -> None:
        self._io = io
        self.to = ""                                    # who has it. Guarded, as the rest, by the controller's lock
        self._give_back: Callable[[str], None] | None = None

    def begin(self, to: str, give_back: Callable[[str], None], *, pid: int = 0,
              cancelled: Callable[[], str] = lambda: "") -> None:
        """`give_back(why)` closes the port, and returns once that is done. Refused, and nothing has changed, while a program
        uses the board, a Safe State locks it, or MetriDeck has something to make safe there."""
        io = self._io

        def now_it_has_it() -> None:
            if why := cancelled():
                raise DsoError(why)
            self.to, self._give_back = to, give_back
            io._access.hand_over_port()
            for out in io._outs.values():
                out.trouble = ""
        io.close_the_port(lambda: self._check_locked(pid), now_it_has_it)

    def _check_locked(self, pid: int) -> None:
        io, latch = self._io, self._io.latch
        if self.to:
            raise DsoError(f"{io.instrument_id}: its port is open as a terminal already")
        if io._access.over:
            raise DsoError(f"{io.instrument_id}: {io._access.over}")
        if latch is not None:
            raise DsoError(f"{io.instrument_id} is locked by the Safe State of {latch['by']} at {hms(latch['at'])}: enable it "
                           "again first")
        if others := sorted({s.name for s in io._access.sessions.values() if not s.window}):
            raise DsoError(f"{io.instrument_id} is in use by {', '.join(others)}")
        controller = io._access.controller
        if controller is not None and controller.pid != pid:
            raise DsoError(f"{io.instrument_id} is controlled by {controller.name} (process {controller.pid})")
        away = [out for out in io._outs.values() if out.held or out.owed]
        # (what a person has typed here is made safe as soon as the board says who it is; and to find out why it does not, that
        # person has to get at it again)
        if away and (io._contact.state == "open" or not all(out.by_hand for out in away)):
            raise DsoError(f"MetriDeck needs the port to make {', '.join(out.name for out in away)} safe")

    def check(self) -> None:
        """Whoever wants something of the board hears where its port is."""
        if self.to:
            raise DsoError(f"{self._io.instrument_id} cannot be used just now: {self.to} has its port open as a terminal")

    def words(self) -> str:
        return f"{self.to[0].upper()}{self.to[1:]} has its port open as a terminal." if self.to else ""

    def before_typing(self, *, of: Callable[[str], None] | None = None) -> None:
        """Every output may be away from its safe value from now on. Raises if that cannot be put on record: then nothing is to
        be sent."""
        io = self._io
        with io._lock:
            if io._access.over:
                raise DsoError(f"not sent: {io._access.over}")
            if of is not None and self._give_back != of:
                raise DsoError("not sent: the terminal no longer has this port")
            for out in io._outs.values() if self.to else ():        # (else somebody has just taken the port back)
                out.held = out.owed = out.by_hand = out.told = True
                out.accepted = out.told_safe = False
                out.expected = out.by = None
        with io._note.on_record((), f"{io.instrument_id}: not sent"):
            pass

    def end(self, why: str, *, of: Callable[[str], None] | None = None) -> None:
        """Whoever has the port loses it. `of`: only if it is still that one."""
        io, give_back = self._io, self._give_back
        if give_back is None or of not in (None, give_back):
            return
        give_back(why)                                  # (without the lock: that takes a moment)
        with io._lock:
            if self._give_back is not give_back:        # (somebody else has done the same)
                return
            self.to, self._give_back = "", None
            io._access.hand_over_port()
            io._contact.begins_anew()
            for out in io._outs.values():
                out.unsure_since, out.let_go, out.found_on = None, False, out.held
        io._worker.due_now()

    def stop(self, of: Callable[[str], None], power_off: Callable[[], bool]) -> list[SafeStateResult]:
        """Stop the borrowing window. Hand back and make safe in one turn, before automatic retries or a new loan."""
        io = self._io

        def work() -> list[SafeStateResult]:
            if self._give_back != of:
                return []
            self.end("the window was stopped", of=of)
            return io._make_safe(io._outs.values(), power_off=power_off) if io.away() else []
        with io._note.saved_afterwards():
            return io._worker.call(work, urgent=True)
