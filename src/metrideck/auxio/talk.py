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
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

from ..errors import DsoError, ExchangeFailed, Interrupted
from .contact import Contact
from .journal import ErrorLog, hms
from .messages import Cause, Messages
from .output import OutputState
from .profile import Exchange, IoProfile
from .types import BoardLink, Module, Reading
from .worker import Worker

_NEVER = float("-inf")
_IS_IT_BACK_S = 1.0             # a silent module is asked this often (or a few times in `timeout_s`)
_CAUSES: dict[str, Cause] = {"set": "command", "run": "command", "make_safe": "command", "say": "typed",
                            "read_raw": "typed", "write_raw": "typed"}
DOUBTS_AT_MOST = 20             # so often in a row: far more than can be on their way
_LISTEN_EVERY_S = 0.5           # to a board that prints by itself: its lines must not pile up, however long `poll_s` is


class Talk:
    def __init__(self, profile: IoProfile, connect: Callable[[], BoardLink], *, instrument_id: str,
                 clock: Callable[[], float], sleep: Callable[[float], None] = time.sleep, start: bool = True) -> None:
        self.profile, self.instrument_id = profile, instrument_id
        self._connect, self._clock = connect, clock
        self._lock = threading.RLock()
        self._contact = Contact(profile.settings.timeout_s, clock, every_message=profile.keepalive == "any",
                                at_first_s=2 * profile.settings.reply_timeout_ms / 1000)
        self._signals = isinstance(profile.keepalive, Exchange)
        self._outs = {name: OutputState(spec) for name, spec in profile.outputs.items()}
        self._inputs: dict[str, Reading] = {}
        self._looked_after = False              # everything has been made safe since contact began, or set since
        self._link: BoardLink | None = None
        self.messages = Messages()
        self._cause: Cause = "routine"          # why it is being talked to just now
        self._leaving = False                   # the port is to be closed now: `let_go`
        self._next_poll = self._safe_again_at = self._listen_at = self._listening_since = _NEVER
        self._printed_at: dict[str, float] = {}
        self._silence = False                   # on purpose: `check_timer`
        self._errors = ErrorLog(instrument_id)
        self._failures = 0                      # so many exchanges have failed until now
        self._look_took = 0.0                   # s, to read everything once
        self._asked_at: dict[tuple[Module, tuple[str, ...]], float] = {}        # each of the `polls`
        self._answered_in: deque[float] = deque(maxlen=50)      # s, the last answers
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
        """Ask the board for these channels. What fails does not stop the others, unless there is no answer at all; it is
        raised at the end. If it can be asked for none of them, wait until it has printed one, but no longer than until
        `stale_s` after the last line about them; meanwhile the others are asked for as usual."""
        failure = self._poll_all(lambda index: any(name in self._board.polls[index] for name in names), stop_if_silent=True)
        if failure is not None:
            raise failure
        printed = [name for name in names if name in self._board.printed]
        if len(printed) < len(names):
            return
        until = max((self._printed_at.get(name, _NEVER) for name in printed), default=_NEVER)
        until = max(until, self._listening_since) + self._stale_s
        while printed:
            self._between()
            self._look_at_one()
            heard = self._listen(min(0.1, max(0.0, until - self._clock())))
            if any(name in heard for name in printed) or self._clock() >= until:
                break

    def _poll_all(self, wanted: Callable[[int], bool], *, stop_if_silent: bool = False,
                  a_round: bool = False) -> ExchangeFailed | None:
        """Each of the `polls` that is wanted, and the first failure. A module that needs no pause just now comes first. One
        of several that does not answer one of them is not asked for the others. `stop_if_silent`: nor is the only one.
        `a_round`: it may take long, so what cannot wait is done meanwhile (`_first_things_first`), and an output that
        `_matters` is asked for again at once, twice at most, also if it was a sign of life that could not read it; silent
        modules are left out, unless they come back before it is over."""
        failure: ExchangeFailed | None = None
        done: set[tuple[Module, tuple[str, ...]]] = set()       # (one that is split leaves two others in its place)
        again: Counter[tuple[Module, tuple[str, ...]]] = Counter()
        dead = [module for module in self._board.modules if a_round and module.silent]
        while True:
            if a_round:
                self._first_things_first()
                for module in [module for module in dead if not module.misses]:
                    dead.remove(module)
                    done = {each for each in done if each[0] is not module}
                more = {each for each in done if again[each] < 2 and each[0] not in dead and self._matters(each[1])}
                again.update(more)
                done -= more
            polls = [(self._board.module_of(n), names) for n, names in enumerate(self._board.polls)]
            left = [n for n, each in enumerate(polls) if each not in done and wanted(n)]
            if not left:
                return failure
            index = min(left, key=lambda n: (self._pause_of(polls[n][0]), not self._matters(polls[n][1])))
            module, names = polls[index]
            if module in dead:
                done.add(polls[index])
                continue
            try:
                self._between(module)
                if len(self._board.polls) != len(polls):        # (split by a sign of life)
                    continue
                done.add(polls[index])
                self._poll(index)
            except ExchangeFailed as exc:
                self._not_heard(names)
                failure = failure or exc
                if exc.kind == "lost":
                    raise
                done.add(polls[index])                  # (after a late answer, the next question only finds out about that)
                if a_round and again[polls[index]] < 2 and not module.silent and self._matters(names):
                    continue
                if exc.kind != "refused" and (module.one_of_several or stop_if_silent):
                    dead.append(module)

    def _matters(self, names: Iterable[str]) -> bool:
        """An output among them that is on, and could not be read, or read otherwise: that comes before the others."""
        return any(out.held and (out.differs or out.unread_since is not None or out.away_since is not None)
                   for name in names if (out := self._outs.get(name)))

    def _how_urgent(self, index: int) -> tuple[bool, bool, float]:
        """The first of these comes first: an output that is on and could not be read has `timeout_s`, one whose module was
        silent for a while has as long as it takes to look at all of them. Then what nobody has looked at for longest."""
        names = self._board.polls[index]
        unread = any(out.held and out.unread_since is not None for name in names if (out := self._outs.get(name)))
        return not unread, not self._matters(names), self._asked_at_last(index)

    def _may_be_gone(self, module: Module) -> bool:
        """Something of it is on, and it has not answered just once, or it has to be asked now if its answer is to come before
        `timeout_s` is over: whether it is still there cannot wait."""
        return module.one_of_several and self._held_locked(module) and (
            module.misses == 1 or module.tried < self._last_chance(module) <= self._clock())

    def _last_chance(self, module: Module) -> float:
        """To ask it, so that its answer still comes within `timeout_s` after the last one."""
        return _NEVER if module.reached is None else module.reached + self._contact.timeout - self.profile.pause_s \
            - self.profile.settings.reply_timeout_ms / 1000

    def _asked_at_last(self, index: int) -> float:
        """When this one of the `polls` was last read."""
        return self._asked_at.get((self._board.module_of(index), self._board.polls[index]), _NEVER)

    def _pause_of(self, module: Module) -> float:
        """Seconds until it may be sent something again."""
        return max(0.0, module.free_at - self._clock())

    def _poll(self, index: int, *, again: bool = True) -> None:
        """One of the `polls`. An answer that may belong to another question counts for nothing: this one is asked `again` until
        there is none any more, each time after whatever comes first."""
        polls, module = self._board.polls, self._board.module_of(index)
        try:
            for _ in range(DOUBTS_AT_MOST):
                self._asked_at[module, polls[index]] = self._clock()
                heard = self._exchange(self._board.poll, index)
                if not self._board.doubtful:
                    break
                heard = {}
                if not again:                               # (a sign of life; there is one, and that was the question)
                    return
                self._between(module)
                if self._board.polls != polls:              # (split by a sign of life: whoever wants it asks for the parts)
                    return
        except ExchangeFailed:
            self._not_heard(polls[index])
            raise
        self._take(heard)
        if len(self._board.polls) == len(polls):            # (else nothing has been asked yet: see `ModbusLink.poll`)
            self._not_heard(set(polls[index]) - set(heard))

    def _not_heard(self, names: Iterable[str], since: float | None = None) -> None:
        with self._lock:
            for name in names:
                if name in self._outs and self._outs[name].unread_since is None:
                    self._outs[name].unread_since = self._clock() if since is None else since
                    if self._outs[name].held:                   # (in the next round it comes first)
                        self._next_poll = min(self._next_poll, self._clock() + self._contact.timeout / 4)

    def _listen(self, seconds: float) -> dict[str, Reading]:
        """What it has printed. Only now can it be said that a line is late: it may have come, and nobody has looked. (After a
        typed line it is asked who it is first: if it does not say so, nothing has been heard.)"""
        heard, stale_s = {}, self._stale_s
        try:
            heard = self._exchange(self._board.listen, seconds, contact=not self._can_be_asked)
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                raise
        self._listen_at = self._clock() + min(_LISTEN_EVERY_S, stale_s / 3)
        if heard:                                               # (it may have been waiting for somebody to look)
            came = {name: self._clock() if reading.at is None else reading.at for name, reading in heard.items()}
            self._answered(max(came.values()))
            self._take(heard)
            self._printed_at.update(came)
        for name in self._board.printed:
            if self._clock() - (last := max(self._printed_at.get(name, _NEVER), self._listening_since)) >= stale_s:
                self._not_heard([name], last)
        return heard

    @property
    def _stale_s(self) -> float:
        return self.profile.settings.stale_s

    def _old_since(self, reading: Reading | None) -> float | None:
        """It no longer counts since then: nobody has looked for longer than it takes to look at everything twice. (What the
        board prints: `stale_s`.)"""
        if reading is None or reading.at is None:
            return None
        oldest = self._stale_s
        if self._link is None or reading.channel not in self._link.printed:
            oldest = max(oldest, 2 * self.profile.settings.poll_s, 2 * self._look_took, 2 * self._look_takes)
        return reading.at + oldest if self._clock() > reading.at + oldest else None

    @property
    def _look_takes(self) -> float:
        """Seconds at least to read everything once: known before that has been done for the first time."""
        polls = Counter(self._board.module_of(n) for n in range(len(self._board.polls))) if self._link is not None else {}
        return max(polls.values(), default=0) * self.profile.pause_s

    def _look_at_everything(self) -> bool:
        """Every read once, except of silent modules. One that fails does not stop the others; False then."""
        begun = self._clock()
        fine = self._poll_all(lambda _index: True, a_round=True) is None
        took = self._clock() - begun            # (one that was cut short says only that it takes no less)
        self._look_took = took if fine else max(took, self._look_took)
        if self._board.printed:
            self._between()
            self._listen(0.0)
        return fine

    def _read_until_clear(self, outs: Collection[OutputState]) -> None:
        """Until each has said the same twice in a row, or that is of no use, as with one on a silent module."""
        failures = 0
        for _ in range(6 + 2 * len(outs)):              # (one that changes all the time is never clear)
            unclear = {o.name for o in outs if o.spec.readback and abs(o.safe_streak) < 2
                       and not self._board.module(o.name).silent}
            if not unclear or failures == 3:
                break
            unclear = {name for name in unclear if name not in self._board.printed} or unclear
            before = {name: abs(self._outs[name].safe_streak) for name in unclear}
            try:
                self._ask_for(unclear)
                failures += all(abs(self._outs[name].safe_streak) <= n for name, n in before.items())   # nothing new
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
                failures += 1
                for out in (self._outs[name] for name in unclear):
                    if out.unread_since is not None or self._board.module(out.name).misses:
                        out.trouble = f"cannot be read, so it is not known to be at {out.safe}: {exc.why}"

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
        with self._lock:
            self._check_contact_locked()
            if started < (quiet := self._contact.quiet_until(self._held_locked())):
                raise ExchangeFailed(f"no contact with the board. {self._nothing_until(quiet)}", kind="lost",
                                     wanted="connect")
            rested, lost = self._contact.state == "closed", self._contact.last_good is None
        try:
            with self._lock:
                self._check_open()
                if self._leaving:
                    raise ExchangeFailed("it is being disconnected", kind="lost")
                before, self._link = self._link, self._connect()
                self._link.trace = self._keep
                if before is not None:
                    self._link.goes_on(before, after_a_rest=rested)
                for module in self._link.modules if lost else ():
                    module.reached = None               # (contact with all of them begins anew)
            self._board.hurry, self._board.missed = lambda: self._worker.urgent, self._log
            self._board.may_repeat = lambda: not (self._worker.urgent or self._contact.overdue())
            self._cause = "connect"
            try:
                self._board.open(self._patience)
            finally:
                self._cause = "routine"
                self._contact.sent(self._board.sent_at)
        except Interrupted:
            raise
        except Exception as exc:
            with self._lock:
                self._check_contact_locked()
                self._contact.failed(started, self._needed_locked())
            why = getattr(exc, "why", None) or str(exc) or type(exc).__name__
            if not (self._worker.closing or self._leaving):
                self._errors.add("", "connect", why, sent=getattr(exc, "sent", ""), received=getattr(exc, "received", ""))
                self.messages.add("!", why, "connect", "connect")
            raise ExchangeFailed(why, kind="lost", wanted="connect") from exc
        with self._lock:
            self._check_contact_locked()                # (it may have taken too long: then everything is made safe)
            self._contact.opened()
            self._board.is_there = self._answered
            self._listening_since = self._clock()
            self._asked_at.clear()
            for out in self._outs.values():
                out.returned.clear()
                out.let_go = out.let_go or self._contact.rested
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
        each of the others), until it may be sent something again. If it may, a silent one does not hold it up; and none that
        has not answered holds up a safe value. If it is to be left alone (`quiet_until`), that is a failure at once."""
        while True:
            done = retry = False
            for left in range(len(self._board.modules) + int(self._signals), -1, -1):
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
                asks = ready and not safe_value and self._long_unanswered(module)
                besides = None if asks else module
                due = self._due_for_a_sign(besides=besides, ready=ready, safe_value=safe_value)
                ahead = module is not None and not safe_value and self._sign_would_be_late(due)
                if not left or done or self._silence or due == float("inf") or (
                        self._clock() < due and not asks and not ahead):
                    break
                retry = self._sign_of_life(besides=besides) == "retry" and not safe_value and not retry
                done = self._signals and not retry
            if module is None or not (pause := self._pause_of(module)):
                return
            self._worker.wait(min(pause, 0.05))

    def _long_unanswered(self, module: Module) -> bool:
        """The last command got no reply, or was to get none, and the board has said nothing for so long that two more of
        them, and then a question, would use up `timeout_s`."""
        quiet_since, timeout, s = self._contact.last_good, self._contact.timeout, self.profile.settings
        longest = min(timeout / 2, timeout - 2 * self.profile.pause_s - s.reply_timeout_ms / 1000)
        is_sent_at = max(self._clock(), module.sent_at + self.profile.pause_s)
        return quiet_since is not None and is_sent_at - quiet_since >= longest - 1e-6 and \
            module.reached is not None and module.sent_at > module.reached

    @property
    def _can_be_asked(self) -> bool:
        """Only a board without outputs may be one that can be asked nothing at all, not even who it is."""
        return bool(self._board.polls or self.profile.identify or self._signals and self._looked_after)

    def _answered(self, at: float | None = None) -> None:
        """If it took too long (this PC has slept), contact was lost all the same. `at`: when that was, if not just now."""
        with self._lock:
            if at is None or self._contact.overdue(at):
                self._check_contact_locked()
            self._contact.answered(at)

    def _exchange(self, what: Callable[..., Any], *args: Any, contact: bool = False) -> Any:
        """One exchange with the board. If it answers, it is there. `contact`: even without an answer."""
        self._cause = _CAUSES.get(getattr(what, "__name__", ""), "routine")
        were_silent = {module: module.silent for module in self._board.modules}
        replies = sum(module.replies for module in self._board.modules)
        try:
            result = what(*args)
        except ExchangeFailed as exc:
            self._log(exc)
            if exc.kind == "lost":
                with self._lock:
                    self._doubt_what_nobody_has_heard_locked()
                    self._contact.broke(self._needed_locked(), self.away())
                    self._check_contact_locked()
            raise
        finally:
            self._cause = "routine"
            self._contact.sent(self._board.sent_at)
            for module, was_silent in were_silent.items():
                if module.silent is not was_silent:
                    self._silent_or_back(module)
            if sum(module.replies for module in self._board.modules) != replies:
                self._answered_in.append(self._clock() - self._board.sent_at)
        if contact:
            self._answered()
        return result

    def _doubt_what_nobody_has_heard_locked(self) -> None:
        """The connection is gone, or contact is lost. A safe value that gets no reply, and that cannot be read back, may have
        been sent into nothing, unless something that was sent after it has been answered: it is sent again."""
        for out in self._outs.values() if self._link is not None else ():
            reached = self._board.module(out.name).reached
            if not out.spec.readback and out.accepted and out.spec.exchange is not None and out.spec.exchange.reply is None \
                    and (reached is None or reached < out.sent_at):
                out.held = out.owed = True

    @property
    def _a_round_s(self) -> float:
        """So long it takes to set every output, and to read it twice, if the board answers as it has lately; and one question
        without an answer, with the one after it that looks whether it is still there."""
        s, polls = self.profile.settings, 0 if self._link is None else len(self._link.polls)
        settles = max((out.spec.settle_ms / 1000 for out in self._outs.values()), default=0.0)
        a_message = self.profile.pause_s + max(self._answered_in, default=s.reply_timeout_ms / 1000)
        return 2 * (len(self._outs) + 2 * polls) * a_message + settles + 2 * s.reply_timeout_ms / 1000  # (2: signs of life)

    def _silent_or_back(self, module: Module) -> None:
        """Look at everything soon, and if it is back, at once: it may have started anew."""
        for out in self._outs.values():
            if out.spec.readback and self._board.module(out.name) is module and out.away_since is None:
                out.away_since = self._clock()
        self._next_poll = min(self._next_poll, self._clock() + (self._contact.timeout / 4 if module.silent else 0.0))

    def _log(self, exc: ExchangeFailed) -> None:
        self._failures += 1
        self._errors.add(exc.channel, exc.wanted, exc.why, sent=exc.sent, received=exc.received)
        self.messages.add("!", exc.why, self._cause, exc.wanted)

    def _keep(self, way: str, text: str) -> None:
        self.messages.add(way, text, self._cause, self._board.about)

    def _pause(self, seconds: float, *, until: Callable[[], bool] = lambda: False, looks: bool = False) -> None:
        """Wait, with the signs of life going on. A Safe State cuts it short. `looks`: an output needs that time, and meanwhile
        everything is read as usual, but one thing after the other, and what the board prints is taken in."""
        end = self._clock() + seconds
        while (left := end - self._clock()) > 1e-9 and not until():
            self._between()
            if looks and self._board.printed and self._clock() >= self._listen_at:
                self._listen(0.0)
            elif not looks or not self._look_at_one():
                self._worker.wait(min(left, 0.05))

    def _look_at_one(self) -> bool:
        """What nobody has looked at for the longest time. False if it is too soon for that, or its module needs a pause."""
        due = [n for n in range(len(self._board.polls)) if not self._board.module_of(n).silent
               and not self._pause_of(self._board.module_of(n)) and self._clock() - self._asked_at_last(n) >= self.profile.settings.poll_s]
        if not due:
            return False
        try:
            self._poll(min(due, key=self._asked_at_last))
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                raise
        return True

    # ---- the timer of its firmware -----------------------------------------------------------------------------
    def _due_for_a_sign(self, *, besides: Module | None = None, ready: bool = False, safe_value: bool = False) -> float:
        """Four times in `timeout_s` what the timer of its firmware waits for, but not before the board is looked after: it
        would start that timer on a board somebody only looks at; nor before it has answered something on this connection
        (unless it prints how its outputs are: its next line may take a while). Without one, often enough to notice lost
        contact. `besides`: a module that is sent something now anyway, as soon as it is `ready`; it may be a safe value."""
        if self._signals and self._looked_after:
            may = self._contact.heard or self._contact.in_order or any(name in self._outs for name in self._board.printed)
            return self._contact.alive_at + self._contact.timeout / 4 - 1e-6 if may else float("inf")
        if not self._can_be_asked or self._contact.last_good is None:
            return float("inf")
        return min((self._ask_again_at(m) for m in self._board.modules if m is not besides and not (
            m.one_of_several and m.misses and (safe_value or ready and not self._may_be_gone(m)))), default=float("inf"))

    def _ask_again_at(self, module: Module) -> float:
        """When this module has to be asked something, if nobody wants anything else of it: earlier if its last message was
        not answered. What a board prints by itself says that it is there, but does nothing for its timer: that waits for a
        message from here."""
        timeout, pause, waits = self._contact.timeout, self.profile.pause_s, self.profile.settings.reply_timeout_ms / 1000
        if module.silent:
            again = module.tried + min(_IS_IT_BACK_S, timeout / 2, max(timeout / 4, 4 * waits))
            if module.tried < (last := self._last_chance(module)):
                again = min(again, last)
            return max(again, module.free_at)
        timer = self.profile.keepalive == "any"
        only_heard = module.reached is None or self._board.printed and not timer
        reached = self._contact.last_good or 0.0 if only_heard else module.reached
        soon = timer or module.reached is not None and module.sent_at > module.reached
        # If one is lost, two more have to fit in, with their pauses, and the turn of another module between them.
        often = timeout / 4 if soon else max(timeout / 4, min(timeout / 2 - pause, timeout - 3 * waits - 2 * pause))
        return max(reached + often - 1e-6, module.free_at)

    def _sign_would_be_late(self, due: float) -> bool:
        """Sending another message now would push the next sign of life past `due` (`timeout_s / 4`)."""
        if not (self._signals and self._looked_after) or due == float("inf"):
            return False
        now = self._clock()
        if self._board.sent_at <= self._contact.alive_at and (
                self._contact.last_good is None or now <= self._contact.last_good + 1e-6):
            return False
        starts = max(now, self._board.sent_at + self.profile.pause_s)
        step = max(self.profile.pause_s, self._answered_in[-1] if self._answered_in else 0.0)
        return starts + min(step, self._contact.timeout / 4) > due + 2e-6

    def _sign_of_life(self, besides: Module | None = None) -> str:
        try:
            if self._signals and self._looked_after:
                self._contact.alive_at = self._clock()
                try:
                    self._exchange(self._board.keepalive, round(self._contact.timeout * 1000))
                finally:
                    self._contact.sent(self._board.sent_at, sign_of_life=True)
                self._contact.alive_at = max(self._contact.alive_at, self._board.sent_at)
                self._contact.timer_started()
            elif self._board.polls:
                others = [m for m in self._board.modules if m is not besides]
                due = [m for m in others if self._clock() >= self._ask_again_at(m)] or others
                module = min(due, key=lambda m: (m.misses, self._ask_again_at(m)))      # (the healthy ones first)
                its_own = [n for n in range(len(self._board.polls)) if self._board.module_of(n) is module]
                self._poll(min(its_own, key=self._how_urgent), again=False)
            else:
                self._exchange(self._board.ask_who)
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                raise
            return "retry" if self._signals and self._looked_after and exc.kind != "refused" else ""
        return ""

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
        return DsoError(f"{what} was not {'changed' if what in self._outs else 'sent'}: the board does not confirm the sign of "
                        "life, so its timer may not run")
