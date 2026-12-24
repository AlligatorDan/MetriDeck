"""Whether a board is there: since when it has not answered, and when it is tried again."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

from .journal import hms

_NEVER = float("-inf")
_AGAIN_S = 0.2                          # a connection that broke is tried again this often, until contact counts as lost
_RETRY_S = (1.0, 2.0, 5.0, 10.0, 30.0)  # and after that (the last one over and over)
_RETRY_AWAY_S = 2.0                     # but never later than this while an output may be away from its safe value


def steady() -> float:
    """Seconds on a clock that all programs of this PC share, and that goes on while it sleeps."""
    boot = getattr(time, "CLOCK_BOOTTIME", None)                # (Linux, whose other clocks stop meanwhile)
    return time.perf_counter() if boot is None else time.clock_gettime(boot)


class Contact:
    """`up`: the connection is open. `last_good`: when the board answered last; None: closed, or lost. `alive_at`: when
    the last sign of life was sent."""

    def __init__(self, timeout_s: float, clock: Callable[[], float]) -> None:
        self.timeout, self._clock = timeout_s, clock
        self.up = False
        self.last_good: float | None = None
        self.lost_since: float | None = None
        self.next_try = self.alive_at = _NEVER
        self._tries = 0
        self._timer_from = _NEVER

    @property
    def open(self) -> bool:
        return self.up and self.last_good is not None

    @property
    def state(self) -> Literal["open", "closed", "lost"]:
        return "lost" if self.lost_since is not None else "closed" if self.last_good is None else "open"

    def opened(self) -> None:
        self.up, self.last_good, self.lost_since, self._tries = True, self._clock(), None, 0
        self.alive_at = self._timer_from = _NEVER       # (it may have restarted)

    def timer_started(self) -> None:
        """The board has confirmed the last sign of life."""
        self._timer_from = self.alive_at

    def timer_runs(self, part: float = 1.0) -> bool:
        """The timer of its firmware runs for certain: the last sign of life that the board confirmed is less than (this
        part of) `timeout_s` old."""
        return self._clock() - self._timer_from < part * self.timeout

    def answered(self) -> None:
        if self.last_good is not None:              # (not if somebody has just seen that it took too long)
            self.last_good = self._clock()

    def overdue(self) -> bool:
        return self.last_good is not None and self._clock() - self.last_good >= self.timeout

    def broke(self) -> None:
        """The connection is gone. That is nothing yet, if it comes back in time."""
        self.up, self.next_try = False, self._clock() + _AGAIN_S

    def lose(self, needed: bool) -> None:
        """No answer for too long. If nobody needs the board, it is just closed."""
        since, self.last_good = self.last_good, None
        self.lost_since = since if needed else None
        self._tries, self.next_try = 0, self._clock() + (0.0 if self.up else _RETRY_S[0])

    def failed(self, started: float, needed: bool, away: bool) -> None:
        """It could not be opened. `away`: an output may be away from its safe value."""
        if self.last_good is not None:
            self.next_try = self._clock() + _AGAIN_S
            return
        if self.lost_since is None and needed:
            self.lost_since = started
        self._tries += 1
        wait = _RETRY_S[min(self._tries, len(_RETRY_S) - 1)]
        self.next_try = self._clock() + (min(wait, _RETRY_AWAY_S) if away else wait)

    def try_now(self) -> None:
        self.next_try = _NEVER

    def closed(self) -> None:
        """On purpose: nobody needs it."""
        self.last_good = self.lost_since = None

    def time_of_day(self, at: float) -> float:
        return time.time() - (self._clock() - at)

    def words(self, held: list[str], goes_safe_by_itself: bool) -> str:
        """What a person should know while there is none. `held`: outputs that were away from their safe values."""
        if self.lost_since is None:
            return ""
        words = f"No contact since {hms(self.time_of_day(self.lost_since))}."
        if held and goes_safe_by_itself:
            at = hms(self.time_of_day(self.lost_since + self.timeout))
            words += f" The board should have gone safe by itself at {at}, not confirmed."
        elif held:
            words += f" These may still be on: {', '.join(held)}."
        return words
