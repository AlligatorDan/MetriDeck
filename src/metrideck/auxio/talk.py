"""What is said to an I/O board, and what is heard from it: connecting, questions, signs of life.

`IoController` decides what to do about it; everything here runs on its thread. Two rules are kept here:

* Before each exchange (`_between`) somebody more urgent comes first, then contact, then the signs of life. If the module
  it is with needs a pause first (`min_poll_ms`), the others are looked after meanwhile.
* If there are several modules on one cable, one that is dead takes no other with it: contact is lost when none of them
  answers. One that is `silent` is asked once a second whether it is back, and nothing else; but if its timer has
  something to switch off, it is left alone first until that has run out."""
from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

from ..errors import DsoError, ExchangeFailed, Interrupted
from .contact import Contact
from .journal import ErrorLog, hms
from .output import OutputState
from .profile import Exchange, IoProfile
from .types import BoardLink, Module, Reading
from .worker import Worker

_NEVER = float("-inf")
_IS_IT_BACK_S = 1.0             # a silent module is asked this often
_LISTEN_EVERY_S = 0.5           # to a board that prints by itself: its lines must not pile up, however long `poll_s` is


class Talk:
    def __init__(self, profile: IoProfile, connect: Callable[[], BoardLink], *, instrument_id: str,
                 clock: Callable[[], float], sleep: Callable[[float], None] = time.sleep, start: bool = True) -> None:
        self.profile, self.instrument_id = profile, instrument_id
        self._connect, self._clock = connect, clock
        self._lock = threading.RLock()
        self._contact = Contact(profile.settings.timeout_s, clock, every_message=profile.keepalive == "any")
        self._signals = isinstance(profile.keepalive, Exchange)
        self._outs = {name: OutputState(spec) for name, spec in profile.outputs.items()}
        self._inputs: dict[str, Reading] = {}
        self._looked_after = False              # everything has been made safe since contact began, or set since
        self._link: BoardLink | None = None
        self._next_poll = self._safe_again_at = self._listen_at = self._listening_since = _NEVER
        self._printed_at: dict[str, float] = {}
        self._silence = False                   # on purpose: `check_timer`
        self._errors = ErrorLog(instrument_id)
        self._failures = 0                      # so many exchanges have failed until now
        self._look_took = 0.0                   # s, to read everything once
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

    def _first_things_first(self) -> None:
        raise NotImplementedError

    def _held_locked(self, by: Module | None = None) -> bool:
        """An output (of this module) was moved away from its safe value, and is not known to be back."""
        return any(o.held and (by is None or self._board.module(o.name) is by) for o in self._outs.values())

    def _check_open(self) -> None:
        if self._worker.closing:
            raise self._worker.closed_error()

    # ---- looking -----------------------------------------------------------------------------------------------
    @property
    def _board(self) -> BoardLink:
        assert self._link is not None
        return self._link

    def _ask_for(self, names: Collection[str]) -> None:
        """Ask the board for these channels, or wait until it has printed one of them, but no longer than until `stale_s`
        after the last line about them. What fails does not stop the others, unless there is no answer at all; it is raised
        at the end."""
        failure = self._poll_all(lambda index: any(name in self._board.polls[index] for name in names), stop_if_silent=True)
        if failure is not None:
            raise failure
        printed = [name for name in names if name in self._board.printed]
        until = max((self._printed_at.get(name, _NEVER) for name in printed), default=_NEVER)
        until = max(until, self._listening_since) + self.profile.settings.stale_s
        while printed:
            self._between()
            heard = self._listen(min(0.1, max(0.0, until - self._clock())))
            if any(name in heard for name in printed) or self._clock() >= until:
                break

    def _poll_all(self, wanted: Callable[[int], bool], *, stop_if_silent: bool = False,
                  a_round: bool = False) -> ExchangeFailed | None:
        """Each of the `polls` that is wanted, and the first failure. A module that needs no pause just now comes first. One
        of several that does not answer one of them is not asked for the others. `stop_if_silent`: nor is the only one.
        `a_round`: it may take long, so what cannot wait is done meanwhile (`_first_things_first`); silent modules are left
        out, unless they come back before it is over."""
        def all_wanted(of: Module | None = None) -> list[int]:
            return [n for n in range(len(self._board.polls)) if wanted(n) and of in (None, self._board.module_of(n))]
        left, known, failure = all_wanted(), len(self._board.polls), None
        dead = [module for module in self._board.modules if a_round and module.silent]
        while left:
            if a_round:
                self._first_things_first()
                for module in [module for module in dead if not module.misses]:
                    dead.remove(module)
                    left = sorted({*left, *all_wanted(module)})
            if len(self._board.polls) != known:                 # (split by a sign of life: begin again)
                left, known = all_wanted(), len(self._board.polls)
            index = min(left, key=lambda n: self._pause_of(self._board.module_of(n)))
            module, names = self._board.module_of(index), self._board.polls[index]
            if module in dead:
                self._not_heard(names)
                left.remove(index)
                continue
            try:
                self._between(module)
                if len(self._board.polls) != known:
                    continue
                left.remove(index)
                self._poll(index)
            except ExchangeFailed as exc:
                self._not_heard(names)
                failure = failure or exc
                if exc.kind == "lost":
                    raise
                if exc.kind != "refused" and (module.one_of_several or stop_if_silent):
                    dead.append(module)
            if more := len(self._board.polls) - known:          # there are two in its place now, still to be read
                left = [n + more if n > index else n for n in left]
                left += [n for n in range(index, index + more + 1) if wanted(n)]
                known += more
        return failure

    def _pause_of(self, module: Module) -> float:
        """Seconds until it may be sent something again."""
        return max(0.0, module.free_at - self._clock())

    def _poll(self, index: int) -> None:
        names, known = self._board.polls[index], len(self._board.polls)
        heard: dict[str, Reading] = {}
        try:
            heard = self._exchange(self._board.poll, index)
        finally:
            if len(self._board.polls) == known:         # (else it was only split: each half is still to be asked)
                self._not_heard(set(names) - set(heard))
        self._take(heard)

    def _not_heard(self, names: Iterable[str]) -> None:
        with self._lock:
            for name in names:
                if name in self._outs and self._outs[name].unread_since is None:
                    self._outs[name].unread_since = self._clock()

    def _listen(self, seconds: float) -> dict[str, Reading]:
        heard = self._exchange(self._board.listen, seconds, contact=not self._can_be_asked)
        self._listen_at = self._clock() + _LISTEN_EVERY_S
        if heard:
            self._answered()
            self._take(heard)
            self._printed_at.update(dict.fromkeys(heard, self._clock()))
        return heard

    def _look_at_everything(self) -> bool:
        """Every read once, except of silent modules. One that fails does not stop the others; False then."""
        begun = self._clock()
        fine = self._poll_all(lambda _index: True, a_round=True) is None
        self._look_took = self._clock() - begun
        if self._board.printed:
            self._between()
            self._not_heard(set(self._board.printed) - set(self._listen(0.0)))
        return fine

    def _read_until_clear(self, outs: Collection[OutputState]) -> None:
        """Until each has said the same twice in a row, or that is of no use, as with one on a silent module."""
        failures = 0
        for _ in range(6):                              # (one that changes all the time is never clear)
            unclear = {o.name for o in outs if o.spec.readback and abs(o.safe_streak) < 2
                       and not self._board.module(o.name).silent}
            if not unclear or failures == 2:
                break
            try:
                self._ask_for(unclear)
                failures += all(self._outs[name].safe_streak == 0 for name in unclear)      # nothing one could use
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
                failures += 1
                for out in (self._outs[name] for name in unclear):
                    if out.unread_since is not None:
                        out.trouble = f"cannot be read, so it is not known to be at {out.safe}: {exc.why}"

    def _take(self, readings: Mapping[str, Reading]) -> None:
        with self._lock:
            for name, reading in readings.items():
                if name in self._outs:
                    self._outs[name].heard(reading)
                    self._contact.learned()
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
        with self._lock:
            self._check_contact_locked()
            if started < (quiet := self._contact.quiet_until(self._held_locked())):
                raise ExchangeFailed(f"no contact with the board. {self._nothing_until(quiet)}", kind="lost",
                                     wanted="connect")
            rested, lost = self._contact.state == "closed", self._contact.last_good is None
        try:
            with self._lock:
                self._check_open()
                before, self._link = self._link, self._connect()
                if before is not None:
                    self._link.goes_on(before, after_a_rest=rested)
                for module in self._link.modules if lost else ():
                    module.reached = None               # (contact with all of them begins anew)
            self._board.hurry, self._board.missed = lambda: self._worker.urgent, self._log
            self._board.may_repeat = lambda: not (self._worker.urgent or self._contact.overdue())
            try:
                self._board.open(self._patience)
            finally:
                self._contact.sent(self._board.sent_at)
        except Interrupted:
            raise
        except Exception as exc:
            with self._lock:
                self._check_contact_locked()
                self._contact.failed(started, self._needed_locked(), self.away())
            why = getattr(exc, "why", None) or str(exc) or type(exc).__name__
            if not self._worker.closing:
                self._errors.add("", "connect", why, sent=getattr(exc, "sent", ""), received=getattr(exc, "received", ""))
            raise ExchangeFailed(why, kind="lost", wanted="connect") from exc
        with self._lock:
            self._check_contact_locked()                # it may have taken too long: then it is left alone first
            if not lost and started < self._contact.quiet_until(self._held_locked()):
                raise ExchangeFailed("no contact with the board", kind="lost", wanted="connect")
            self._contact.opened()
            self._listening_since = self._clock()
            for out in self._outs.values():
                out.resent.clear()
            self._forget_the_outputs()
            self._next_poll = self._safe_again_at = _NEVER
        self._errors.over()

    def _patience(self) -> float:
        with self._lock:
            return self._contact.patience(self._held_locked())

    def _nothing_until(self, quiet: float) -> str:
        return f"Nothing is sent to it until {hms(self._contact.time_of_day(quiet))}, so that it goes safe by itself"

    def _why_not(self, module: Module) -> str:
        """Why it is not sent something now, although it should be."""
        until = module.quiet_until if module.left_alone(self._clock()) else None
        return f"the module with device id {module.device} does not answer" + \
            (f". {self._nothing_until(until)}" if until is not None else "")

    def _disconnect(self) -> None:
        self._contact.up = False
        if self._link is not None:
            with contextlib.suppress(Exception):
                self._link.close()

    def _between(self, module: Module | None = None, *, safe_value: bool = False) -> None:
        """Before each exchange, with this `module`: a Safe State comes first, then contact, then the signs of life (one for
        each of the others), until it may be sent something again. If it may, one that may be dead does not hold it up; and
        never a safe value. If it is to be left alone (`quiet_until`), that is a failure at once."""
        while True:
            for left in range(len(self._board.modules), -1, -1):
                self._check_open()
                if self._worker.urgent:
                    raise Interrupted(f"{self.profile.display_name}: cut short, a Safe State or the end of a program came "
                                      "first")
                with self._lock:
                    self._check_contact_locked()
                if not self._contact.open:
                    raise ExchangeFailed("no contact with the board", kind="lost")
                if module is not None and module.left_alone(self._clock()):
                    raise ExchangeFailed(self._why_not(module))
                ready = module is not None and not module.misses and not self._pause_of(module)
                due = self._due_for_a_sign(besides=module, only_healthy=safe_value or ready)
                if not left or self._silence or self._clock() < due:
                    break
                self._sign_of_life(besides=module)
            if module is None or not (pause := self._pause_of(module)):
                return
            self._worker.wait(min(pause, 0.05))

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
        were_silent = {module: module.silent for module in self._board.modules}
        try:
            result = what(*args)
        except ExchangeFailed as exc:
            self._log(exc)
            if exc.kind == "refused":
                self._answered()
            elif exc.kind == "lost":
                with self._lock:
                    self._contact.broke(self._needed_locked(), self.away())
                    self._check_contact_locked()
            raise
        finally:
            self._contact.sent(self._board.sent_at)
            for module, was_silent in were_silent.items():
                if module.silent is not was_silent:
                    self._silent_or_back(module)
        if contact:
            self._answered()
        return result

    def _silent_or_back(self, module: Module) -> None:
        """Look at everything soon, and if it is back, at once."""
        self._next_poll = min(self._next_poll, self._clock() + (self._contact.timeout / 4 if module.silent else 0.0))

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
    def _due_for_a_sign(self, *, besides: Module | None = None, only_healthy: bool = False) -> float:
        """Four times in `timeout_s` what the timer of its firmware waits for, but not before the board is looked after: it
        would start that timer on a board somebody only looks at; nor before it has answered something on this connection
        (unless it prints how its outputs are: its next line may take a while). Without one, often enough to notice lost
        contact. `besides`: a module that is sent something now anyway."""
        if self._signals and self._looked_after:
            may = self._contact.heard or self._contact.in_order or any(name in self._outs for name in self._board.printed)
            return self._contact.alive_at + self._contact.timeout / 4 - 1e-6 if may and not self._contact.unsure() \
                else float("inf")
        if not self._can_be_asked or self._contact.last_good is None:
            return float("inf")
        return min((self._ask_again_at(m) for m in self._board.modules
                    if m is not besides and not (only_healthy and m.one_of_several and m.misses)), default=float("inf"))

    def _ask_again_at(self, module: Module) -> float:
        """When this module has to be asked something, if nobody wants anything else of it. What a board prints by itself says
        that it is there, but does nothing for its timer: that waits for a message from here."""
        if module.silent:
            return max(module.tried + _IS_IT_BACK_S, module.free_at)
        timer = self.profile.keepalive == "any"
        only_heard = module.reached is None or self._board.printed and not timer
        reached = self._contact.last_good or 0.0 if only_heard else module.reached
        return max(reached + self._contact.timeout / (4 if timer else 2) - 1e-6, module.free_at)

    def _sign_of_life(self, besides: Module | None = None) -> None:
        try:
            if self._signals and self._looked_after:
                self._contact.alive_at = self._clock()
                try:
                    self._exchange(self._board.keepalive, round(self._contact.timeout * 1000))
                finally:
                    self._contact.sent(self._board.sent_at, sign_of_life=True)
                self._contact.timer_started()
            elif self._board.polls:
                others = [m for m in self._board.modules if m is not besides]
                due = [m for m in others if self._clock() >= self._ask_again_at(m)] or others
                module = min(due, key=lambda m: (m.misses, self._ask_again_at(m)))      # (the healthy ones first)
                self._poll(next(i for i in range(len(self._board.polls)) if self._board.module_of(i) is module))
            else:
                self._exchange(self._board.ask_who)
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                raise

    def _start_its_timer(self, what: str) -> None:
        """Firmware goes safe by itself only while its timer runs: nothing leaves its safe value before the board has
        confirmed a sign of life."""
        for _attempt in range(2):
            self._between(self._board.module(what))
            if not self._signals or self._contact.timer_runs(0.5):
                return
            self._sign_of_life()
        if not self._contact.timer_runs(0.5):
            raise self._no_timer(what)

    def _no_timer(self, what: str) -> DsoError:
        return DsoError(f"{what} was not changed: the board does not confirm the sign of life, so its timer may not run")
