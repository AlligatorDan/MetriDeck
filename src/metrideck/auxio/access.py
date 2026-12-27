"""Who may change a board: one program at a time, and nobody while a Safe State has locked it."""
from __future__ import annotations

import itertools
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..errors import ControlDenied, ControlEnded, DsoError, SafeStateLatched, StaleDecision
from .journal import hms


@dataclass
class Session:
    """A program that has opened the board."""

    id: str
    name: str
    pid: int
    keep: bool                          # its outputs may stay as they are even if it ends badly
    only_safe: str = ""                 # why it can do no more than look and make safe
    ended: str = ""                     # why its control has been taken away
    over: bool = False                  # it has ended
    window: bool = False                # the MetriDeck window: there somebody can do something about it
    not_before: float = float("-inf")   # what it has decided before is not done any more
    on_wait: Callable[[], None] = lambda: None      # called now and then while a request of it is being worked on


class Access:
    """Not safe for threads by itself: the controller's lock guards it."""

    def __init__(self, instrument: str, board: str, prefix: str, latch: dict | None, clock: Callable[[], float],
                 is_away: Callable[[], list[str]] = lambda: []) -> None:
        """`is_away`: what is not at its safe value, in words."""
        self._instrument, self._board, self._prefix, self._clock = instrument, board, prefix, clock
        self._is_away = is_away
        self._ids = itertools.count(1)
        self.sessions: dict[str, Session] = {}
        self.controller: Session | None = None
        self.latch = latch
        # (starts anywhere, so that a number from before a restart of the service never fits a later Safe State)
        self.revision = int(latch["revision"]) if latch else secrets.randbelow(2 ** 48)
        self.why = ""                           # what the last program to lose control was told
        self.over = ""                          # why nothing is changed any more, by anybody
        self._changed_at = float("-inf")        # the last Safe State, `rearm` or end of a program's control: for everybody
        self._let_go: tuple[float, int] = (float("-inf"), 0)    # it was given up then: for all but this process (0: for all)

    def open(self, name: str, pid: int, keep: bool, only_safe: str = "", window: bool = False) -> Session:
        s = Session(f"{self._prefix}-{next(self._ids)}", name, pid, keep, only_safe, window=window)
        self.sessions[s.id] = s
        return s

    def session(self, ident: str) -> Session:
        s = self.sessions.get(ident)
        if s is None or s.over:
            raise DsoError(f"{self._instrument}: this program's connection to the board has ended")
        return s

    def check(self, s: Session, decided: float, *, soon: bool = False) -> None:
        """May this program change something, by a decision made then? `soon`: or once the program in control, which has
        ended, has been cleaned up after?"""
        self.session(s.id)
        c = self.controller
        if self.over:
            raise DsoError(f"{self._board}: nothing is changed any more: {self.over}")
        if s.only_safe:
            raise ControlDenied(f"{self._board} {s.only_safe}: it can only be looked at and made safe")
        if self.latch is not None:
            raise SafeStateLatched(f"{self._board}: locked by the Safe State of {self.latch['by']} at "
                                   f"{hms(self.latch['at'])}. Nothing is changed until the board is enabled again "
                                   "(rearm).", revision=self.revision)
        if s.ended:
            raise ControlEnded(f"{self._board}: this program is no longer in control: {s.ended}. Open the board again to "
                               "go on.")
        if c is not None and c is not s and not (soon and c.over):
            raise ControlDenied(self._controlled_by(c))
        let_go_at, by = self._let_go
        if decided < max(self._changed_at, s.not_before) or decided < let_go_at and not (by and by == s.pid):
            raise StaleDecision(f"{self._board}: this was decided before a Safe State or a change of control: look again")

    def _controlled_by(self, c: Session) -> str:
        if not c.window:
            return (f"{self._board} is controlled by {c.name}{f' (process {c.pid})' if c.pid else ''}. Others can read it and "
                    "make it safe.")
        away = self._is_away()
        return f"{self._instrument} is controlled by the {c.name} window" + (
            ", which is just changing something. Try again in a moment." if not away else
            f" ({', '.join(away)}). Set {'it to its safe value' if len(away) == 1 else 'them to their safe values'} there, or "
            "close the window.")

    def by_another(self, s: Session) -> bool:
        """Another program is in control. (One program may have several connections, and is known by its process.)"""
        c = self.controller
        return c is not None and c is not s and not (c.pid and c.pid == s.pid)

    def only_newer(self, s: Session) -> None:
        """What this program has asked for until now, by its other connections, is not done any more."""
        for other in self.sessions.values() if s.pid else ():
            if other is not s and other.pid == s.pid:
                other.not_before = self._clock()

    def grant(self, s: Session) -> bool:
        """False if it was in control already."""
        if self.controller is s:
            return False
        self.controller, self.why = s, ""
        return True

    def hand_over_port(self) -> None:
        """Discard decisions on either side of a loan. The same window may use its session again."""
        self._changed_at = self._clock()
        self.controller = None

    def end_control(self, why: str) -> None:
        self._changed_at = self._clock()
        if self.controller is not None:
            self.controller.ended, self.controller = why, None
            self.why = f"{why[0].upper()}{why[1:]}."

    def end(self, s: Session, *, clean: bool = True) -> None:
        """The program has ended by itself: nothing it still asks for is done. `close` follows, once its outputs are seen
        to; until then nobody else gets control. After a `clean` end the board is as this program knows it: if it opens the
        board again, what it has decided meanwhile still holds."""
        s.over = True
        if self.controller is not s:
            return
        if self._let_go[1] != s.pid:            # (that end counts for this process, too)
            self._changed_at = max(self._changed_at, self._let_go[0])
        self._let_go = self._clock(), s.pid if clean else 0

    def close(self, s: Session) -> None:
        self.sessions.pop(s.id, None)
        if self.controller is s:
            self.controller = None

    def words(self) -> str:
        """What a person should know about it."""
        if self.latch is None:
            return self.why
        return (f"Safe State by {self.latch['by']} at {hms(self.latch['at'])}: nothing is changed until the board is "
                "enabled again.")

    def lock(self, by: str) -> dict:
        """A Safe State: whoever was in control is not any more, and nobody else gets it before `rearm`."""
        self.revision += 1
        self.latch = {"revision": self.revision, "by": by, "at": time.time()}
        self.end_control(f"Safe State by {by} at {hms(self.latch['at'])}")
        return self.latch

    def rearm(self, s: Session, revision: int) -> None:
        if self.over:
            raise DsoError(f"{self._board}: nothing is changed any more: {self.over}")
        if revision != self.revision:
            raise StaleDecision(f"{self._board}: there has been another Safe State since: look again before you enable it")
        if self.latch is not None:              # (otherwise nothing changes for the program in control)
            self.latch, self._changed_at = None, self._clock()
        s.ended = self.why = ""
