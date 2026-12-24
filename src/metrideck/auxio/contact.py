"""Whether a board is there: since when it has not answered, and when it is tried again."""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

from ..errors import ExchangeFailed
from .journal import hms

_NEVER = float("-inf")
_OPEN_WITHIN_S = 10.0                   # a board that restarts when it is connected needs a few seconds
_AGAIN_S = 0.2                          # a connection that broke is tried again this often, until contact counts as lost
_RETRY_S = (1.0, 2.0, 5.0, 10.0, 30.0)  # and after that (the last one over and over)
_RETRY_AWAY_S = 2.0                     # but never later than this while an output may be away from its safe value


def steady() -> float:
    """Seconds on a clock that all programs of this PC share, and that goes on while it sleeps."""
    boot = getattr(time, "CLOCK_BOOTTIME", None)                # (Linux, whose other clocks stop meanwhile)
    return time.perf_counter() if boot is None else time.clock_gettime(boot)


def time_to_ask(patience: Callable[[], float]) -> float:
    """It is connected, and may have been given time to start: for so long it is asked who it is now."""
    if (within := min(patience(), _OPEN_WITHIN_S)) <= 0:
        raise ExchangeFailed("connecting has taken so long that its timer is to run out first", kind="lost", wanted="connect")
    return within


class Contact:
    """`up`: the connection is open. `last_good`: when the board answered last; None: closed, or lost. `alive_at`: when
    the last sign of life was sent.

    A new connection is only an attempt until every output is as it should be (`in_order`) and the board has answered
    something (`heard`). If it breaks before that, it never was one: a board that can say who it is, and nothing else, is
    out of reach. Nor does it start the time anew: `timeout_s` after the last answer before it, or since an output has said
    how it is (`learned`), nothing may keep the timer of the firmware going any more (`unsure`). `looked`: all have been
    looked at, or are being made safe, so from then on any answer counts again.

    `every_message`: the timer of its firmware starts again with each message. Then a board that hears, but cannot be
    heard, would never go safe while it is asked whether it is there. So once contact is lost with an output that was moved
    away from its safe value (`held`), nothing is sent to it until its timer has run out (`quiet_until`)."""

    def __init__(self, timeout_s: float, clock: Callable[[], float], *, every_message: bool = False) -> None:
        self.timeout, self._clock, self._every_message = timeout_s, clock, every_message
        self.up = False
        self.last_good: float | None = None
        self.lost_since: float | None = None
        self.next_try = self.alive_at = _NEVER
        self.in_order = self.heard = self.looked = False    # (on this connection)
        self._before: tuple[float | None, float | None] | None = None   # `last_good` and `lost_since`, while it is an attempt
        self._learned_at = _NEVER
        self._sent_at: float | None = None  # the last message that may have started its timer
        self._ran_out: float | None = None  # its timer has, then: it was left alone for long enough
        self._tries = 0
        self._timer_from = _NEVER

    @property
    def open(self) -> bool:
        return self.up and self.last_good is not None

    @property
    def good_at(self) -> float | None:
        """Since when nothing is sure, if nothing more comes."""
        return self.last_good if self._before is None or self._before[0] is None else max(self._before[0], self._learned_at)

    @property
    def state(self) -> Literal["open", "closed", "lost"]:
        return "lost" if self.lost_since is not None else "closed" if self.last_good is None else "open"

    def opened(self) -> None:
        self._before = self.last_good, self.lost_since
        self.up, self.last_good, self.lost_since = True, self._clock(), None
        self.in_order = self.heard = self.looked = False
        self.alive_at = self._timer_from = self._learned_at = _NEVER        # (it may have restarted)

    def learned(self) -> None:
        """An output has said how it is."""
        self._learned_at = self._clock()

    def is_in_order(self) -> None:
        self.in_order = self.up
        self._look_whether_it_counts()

    def _look_whether_it_counts(self) -> None:
        if self.in_order and self.heard:
            self._before, self._ran_out, self._tries = None, None, 0

    def sent(self, at: float, *, sign_of_life: bool = False) -> None:
        """It may have heard a message then."""
        if at > _NEVER and (sign_of_life or self._every_message):
            self._sent_at = at

    @property
    def long_enough(self) -> float:
        """After so many seconds without a message its timer has run out. (Its clock may be a little slow.)"""
        return 1.1 * self.timeout + 0.3

    def quiet_until(self, held: bool) -> float:
        """Until then nothing is sent to it."""
        if not held or not self._every_message or self.last_good is not None or self._ran_out is not None \
                or self._sent_at is None:
            return _NEVER
        return self._sent_at + self.long_enough

    def patience(self, held: bool) -> float:
        """It is connected again now: for so long it may be asked who it is. Before its timer has run out once, that is
        `timeout_s` in all, and nothing if connecting has taken that long."""
        if not held or not self._every_message:
            return float("inf")
        if self.last_good is not None:
            return self.timeout - (self._clock() - self.last_good)
        if self._sent_at is None:                       # (what an earlier service has left on)
            return self.timeout
        if self._ran_out is None:
            self._ran_out = self._sent_at + self.timeout
        return float("inf")

    def timer_started(self) -> None:
        """The board has confirmed the last sign of life."""
        self._timer_from = self.alive_at

    def timer_runs(self, part: float = 1.0) -> bool:
        """The timer of its firmware runs for certain: the last sign of life that the board confirmed is less than (this
        part of) `timeout_s` old."""
        return self._clock() - self._timer_from < part * self.timeout

    def answered(self) -> None:
        if self.last_good is not None:              # (not if somebody has just seen that it took too long)
            self.last_good, self.heard = self._clock(), True
            self._look_whether_it_counts()

    def unsure(self) -> bool:
        """For `timeout_s` it has not been known what its outputs do, also if there was a new connection since."""
        good = self.last_good if self.in_order or self.looked and self._every_message else self.good_at
        return good is not None and self._clock() - good >= self.timeout

    def overdue(self) -> bool:
        return self._every_message and self.unsure() or \
            self.last_good is not None and self._clock() - self.last_good >= self.timeout

    def broke(self, needed: bool, away: bool) -> None:
        """The connection is gone. That is nothing yet, if it comes back in time. `away`: as for `failed`; then it is tried
        again soon in any case, as the next one may last long enough for a safe value."""
        self.up = self.in_order = self.heard = False
        if self._before is not None:
            (self.last_good, self.lost_since), self._before = self._before, None
        self.failed(self._clock(), needed, away)
        if away:
            self.next_try = self._clock() + _AGAIN_S

    def lose(self, needed: bool) -> None:
        """No answer for too long. If nobody needs the board, it is just closed."""
        since = self._before[1] if self._before is not None and self._before[1] is not None else self.good_at
        self.last_good = self._before = None
        self.lost_since = since if needed else None
        self._tries, self.next_try = 0, self._clock() + (0.0 if self.up else _RETRY_S[0])

    def failed(self, started: float, needed: bool, away: bool) -> None:
        """There is no connection. `away`: an output may be away from its safe value."""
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
        self.last_good = self.lost_since = self._before = self._ran_out = None

    def time_of_day(self, at: float) -> float:
        return time.time() - (self._clock() - at)

    def words(self, held: list[str], goes_safe_by_itself: bool) -> str:
        """What a person should know while there is none. `held`: outputs that were away from their safe values."""
        if self.lost_since is None:
            return ""
        words = f"No contact since {hms(self.time_of_day(self.lost_since))}."
        if held and goes_safe_by_itself:
            sent_at = self.lost_since if self._sent_at is None else self._sent_at
            at, quiet = sent_at + self.timeout if self._ran_out is None else self._ran_out, self.quiet_until(True)
            if self._clock() < quiet:
                words += f" Nothing is sent to it until {hms(self.time_of_day(quiet))}, so that it goes safe by itself."
            elif self._clock() < at:
                words += f" The board should go safe by itself by {hms(self.time_of_day(at))}."
            else:
                words += f" The board should have gone safe by itself at {hms(self.time_of_day(at))}, not confirmed."
        elif held:
            words += f" These may still be on: {', '.join(held)}."
        return words
