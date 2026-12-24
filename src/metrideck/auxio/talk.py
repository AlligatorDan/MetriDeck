"""What is said to an I/O board, and what is heard from it: connecting, questions, signs of life.

`IoController` decides what to do about it; everything here runs on its thread. The one rule kept here: before each
exchange (`_between`) somebody more urgent comes first, then contact, then the sign of life."""
from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

from ..errors import DsoError, ExchangeFailed, Interrupted
from .contact import Contact
from .journal import ErrorLog
from .output import OutputState
from .profile import Exchange, IoProfile
from .types import BoardLink, Reading
from .worker import Worker

_NEVER = float("-inf")


class Talk:
    def __init__(self, profile: IoProfile, connect: Callable[[], BoardLink], *, instrument_id: str,
                 clock: Callable[[], float], sleep: Callable[[float], None] = time.sleep, start: bool = True) -> None:
        self.profile, self.instrument_id = profile, instrument_id
        self._connect, self._clock = connect, clock
        self._lock = threading.RLock()
        self._contact = Contact(profile.settings.timeout_s, clock)
        self._signals = isinstance(profile.keepalive, Exchange)
        self._outs = {name: OutputState(spec) for name, spec in profile.outputs.items()}
        self._inputs: dict[str, Reading] = {}
        self._looked_after = False              # everything has been made safe since contact began, or set since
        self._as_it_was = False                 # and on this connection every output has said that it still is so
        self._link: BoardLink | None = None
        self._next_poll = self._safe_again_at = _NEVER
        self._silence = False                   # on purpose: `check_timer`
        self._errors = ErrorLog(instrument_id)
        self._failures = 0                      # so many exchanges have failed until now
        self._worker = Worker(instrument_id, self._periodic, clock=clock, sleep=sleep, start=start)

    # ---- what the controller decides -----------------------------------------------------------------------------
    def _periodic(self) -> float:
        raise NotImplementedError

    def _check_contact_locked(self) -> None:
        raise NotImplementedError

    def _needed_locked(self) -> bool:
        raise NotImplementedError

    def away(self) -> bool:
        raise NotImplementedError

    def _check_open(self) -> None:
        if self._worker.closing:
            raise self._worker.closed_error()

    # ---- looking -----------------------------------------------------------------------------------------------
    @property
    def _board(self) -> BoardLink:
        assert self._link is not None
        return self._link

    def _ask_for(self, names: Collection[str]) -> None:
        """Ask the board for these channels, or wait until it has printed one of them."""
        index = 0
        while index < len(self._board.polls):                   # (there may be more of them after a poll)
            if any(name in self._board.polls[index] for name in names):
                self._between()
                self._poll(index)
            index += 1
        until = self._clock() + self.profile.settings.stale_s
        while any(name in self._board.printed for name in names):
            self._between()
            heard = self._listen(min(0.1, max(0.0, until - self._clock())))
            if any(name in heard for name in names) or self._clock() >= until:
                break

    def _poll(self, index: int) -> None:
        heard: dict[str, Reading] = {}
        names = self._board.polls[index]
        try:
            heard = self._exchange(self._board.poll, index)
            self._take(heard)
        finally:
            self._not_heard(set(names) - set(heard))

    def _not_heard(self, names: Iterable[str]) -> None:
        with self._lock:
            for name in names:
                if name in self._outs and self._outs[name].unread_since is None:
                    self._outs[name].unread_since = self._clock()

    def _listen(self, seconds: float) -> dict[str, Reading]:
        heard = self._exchange(self._board.listen, seconds, contact=not self._can_be_asked)
        if heard:
            self._answered()
            self._take(heard)
        return heard

    def _look_at_everything(self) -> bool:
        """Every read once. One that fails does not stop the others; False then."""
        fine, index = True, 0
        while index < len(self._board.polls):                   # (there may be more of them after a poll)
            self._between()
            try:
                self._poll(index)
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
                fine = False
            index += 1
        if self._board.printed:
            self._between()
            self._not_heard(set(self._board.printed) - set(self._listen(0.0)))
        return fine

    def _read_until_clear(self, outs: Collection[OutputState]) -> None:
        """Until each has said the same twice in a row, or that is of no use."""
        failures = 0
        for _ in range(6):                              # (one that changes all the time is never clear)
            unclear = {o.name for o in outs if o.spec.readback and abs(o.safe_streak) < 2}
            if not unclear or failures == 2:
                break
            try:
                self._ask_for(unclear)
                failures += all(self._outs[name].safe_streak == 0 for name in unclear)      # nothing one could use
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
                failures += 1
                for name in unclear:
                    self._outs[name].trouble = f"cannot be read, so it is not known to be at {self._outs[name].safe}: " \
                                               f"{exc.why}"

    def _take(self, readings: Mapping[str, Reading]) -> None:
        with self._lock:
            for name, reading in readings.items():
                if name in self._outs:
                    self._outs[name].heard(reading)
                else:
                    self._inputs[name] = reading

    def _forget_the_outputs(self) -> None:
        with self._lock:
            for out in self._outs.values():
                out.forget_reading()

    # ---- contact -----------------------------------------------------------------------------------------------
    def _connected(self) -> None:
        """There is an open connection to the right board, or `ExchangeFailed`."""
        if self._contact.open:
            return
        self._disconnect()
        started = self._clock()
        try:
            with self._lock:
                self._check_open()
                self._link = self._connect()
            self._board.hurry, self._board.missed = lambda: self._worker.urgent, self._log
            self._board.open()
        except Exception as exc:
            with self._lock:
                self._check_contact_locked()
                self._contact.failed(started, self._needed_locked(), self.away())
            why = getattr(exc, "why", None) or str(exc) or type(exc).__name__
            if not self._worker.closing:
                self._errors.add("", "connect", why, sent=getattr(exc, "sent", ""), received=getattr(exc, "received", ""))
            raise ExchangeFailed(why, kind="lost", wanted="connect") from exc
        with self._lock:
            self._check_contact_locked()                # it may have taken too long
            self._contact.opened()
            for out in self._outs.values():
                out.resent.clear()
            self._forget_the_outputs()
            self._as_it_was = False
            self._next_poll = self._safe_again_at = _NEVER
        self._errors.over()

    def _disconnect(self) -> None:
        self._contact.up = False
        if self._link is not None:
            with contextlib.suppress(Exception):
                self._link.close()

    def _between(self) -> None:
        """Before each exchange: a Safe State comes first, then contact, then the sign of life."""
        self._check_open()
        if self._worker.urgent:
            raise Interrupted(f"{self.profile.display_name}: cut short, a Safe State or the end of a program came first")
        with self._lock:
            self._check_contact_locked()
        if not self._contact.open:
            raise ExchangeFailed("no contact with the board", kind="lost")
        if not self._silence and self._clock() >= self._next_sign_of_life():
            self._sign_of_life()

    @property
    def _can_be_asked(self) -> bool:
        """Only a board without outputs may be one that can be asked nothing at all, not even who it is."""
        return bool(self._board.polls or self.profile.identify or self._signals and self._looked_after)

    def _answered(self) -> None:
        """If it took too long (this PC has slept), contact was lost all the same."""
        with self._lock:
            self._check_contact_locked()
            self._contact.answered()

    def _exchange(self, what: Callable[..., Any], *args: Any, contact: bool = True) -> Any:
        """One exchange with the board. `contact`: if it does not fail, the board is there."""
        try:
            result = what(*args)
        except ExchangeFailed as exc:
            self._log(exc)
            if exc.kind == "refused":
                self._answered()
            elif exc.kind == "lost":
                with self._lock:
                    self._contact.broke()
            raise
        if contact:
            self._answered()
        return result

    def _log(self, exc: ExchangeFailed) -> None:
        self._failures += 1
        self._errors.add(exc.channel, exc.wanted, exc.why, sent=exc.sent, received=exc.received)

    def _pause(self, seconds: float, *, until: Callable[[], bool] = lambda: False) -> None:
        """Wait, with the signs of life going on. A Safe State cuts it short."""
        end = self._clock() + seconds
        while (left := end - self._clock()) > 1e-9 and not until():
            self._between()
            self._worker.wait(min(left, 0.05))

    # ---- the timer of its firmware -----------------------------------------------------------------------------
    def _next_sign_of_life(self) -> float:
        """Four times in `timeout_s` what the timer of its firmware waits for, but not before the board is looked after: it
        would start that timer on a board somebody only looks at. Without one, often enough to notice lost contact."""
        if self._signals and self._looked_after:
            return self._contact.alive_at + self._contact.timeout / 4 - 1e-6
        if not self._can_be_asked or self._contact.last_good is None:
            return float("inf")
        return self._contact.last_good + self._contact.timeout / (4 if self.profile.keepalive == "any" else 2) - 1e-6

    def _sign_of_life(self) -> None:
        try:
            if self._signals and self._looked_after:
                self._contact.alive_at = self._clock()
                self._exchange(self._board.keepalive, round(self._contact.timeout * 1000))
                self._contact.timer_started()
            elif self._board.polls:
                self._poll(0)
            else:
                self._exchange(self._board.ask_who)
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                raise

    def _start_its_timer(self, what: str) -> None:
        """Firmware goes safe by itself only while its timer runs: nothing leaves its safe value before the board has
        confirmed a sign of life."""
        for _attempt in range(2):
            self._between()
            if not self._signals or self._contact.timer_runs(0.5):
                return
            self._sign_of_life()
        if not self._contact.timer_runs(0.5):
            raise self._no_timer(what)

    def _no_timer(self, what: str) -> DsoError:
        return DsoError(f"{what} was not changed: the board does not confirm the sign of life, so its timer may not run")
