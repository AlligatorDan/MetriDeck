"""The one place that talks to an I/O board, and that keeps its outputs safe.

One controller for each board, with one thread that does all the talking (`Worker`). In short:

* **One program controls the whole board**, from its first change until it ends. Others may read, and make it safe.
* **Safe State** comes before everything else and is locked until somebody enables the board again (`rearm`).
* **Safe is what the board has said twice in a row.** Until then an output is `owed`: its safe value is sent again.
* **Whatever is unclear starts from safe**: contact lost for `timeout_s`, an output that reads otherwise than it was set,
  a board that nobody has looked after on this connection. The program then loses control and is told why.
* **Nothing keeps the timer of the firmware going for an output that nobody is sure of** (`Watch`): if it cannot be made
  safe from here, for whatever reason, the board does it by itself.
* **Nothing but a safe value is ever sent twice.** If an answer is missing, reading the output decides.
* Before the first output leaves its safe value, a **note** on disk says so (`BoardNote`). A restarted service makes that
  board safe before anything else. Whoever asks for the change writes it, so a slow disk never holds up a safe value.

`_lock` guards what other threads may see and change; methods ending in `_locked` expect it to be held. Whatever talks to
the board (`Talk`, `Watch`) runs on the controller's thread (with `start=False`: on the caller's)."""
from __future__ import annotations

import contextlib
import itertools
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Mapping
from concurrent.futures import Future, wait
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import replace
from functools import partial
from typing import Any

from ..drivers.protocols import SafeStateResult
from ..errors import DsoError, ExchangeFailed, Interrupted, SafeStateError, VerificationFailed
from .access import Access, Session
from .contact import steady
from .journal import BoardNote, hms
from .loan import Loan
from .output import OutputState
from .profile import IoProfile, Output
from .typed import Typed
from .types import BoardLink, ErrorEntry, IoStop, IoView, Lock, Reading, SetResult, Value, shown, uncertain
from .watch import Watch
from .worker import is_true, pass_on

log = logging.getLogger(__name__)

BOARDS_FILE = "io-boards.json"          # the notes of all boards, in the service folder
_UNUSED_S = 30.0                        # nobody needs the board for this long: the connection is closed
_POWER_OFF_WITHIN_S = 2.0               # how long relays wait for supplies and loads at most
_ENDS_KEPT = 64                         # so many ends of programs are remembered, once they are over
_NEVER = float("-inf")


class IoController(Watch):
    def __init__(self, profile: IoProfile, connect: Callable[[], BoardLink], *, instrument_id: str,
                 on_state: Callable[[list[dict], dict | None], None] | None = None, inherited: dict | None = None,
                 latch: dict | None = None, on_change: Callable[[], None] | None = None,
                 clock: Callable[[], float] = steady, sleep: Callable[[float], None] = time.sleep,
                 start: bool = True) -> None:
        """`on_state(records, latch)` writes the note and the lock to disk; `inherited`: what it had written before the
        service was restarted. `latch`: the lock of the controller before this one, which may not be on disk.
        `on_change()` hears that contact, control, the lock or the state of an output has changed; it is not to wait for
        anything. `start=False`: no thread, the caller calls `run_due()`."""
        super().__init__(profile, connect, instrument_id=instrument_id, clock=clock, sleep=sleep, start=start)
        self._incarnation = secrets.token_hex(4)
        self._seq, self._serials = itertools.count(1), itertools.count(1)
        self._unused_since = clock()
        self.remark = ""                        # what the service adds to the view's note
        self._note = BoardNote(instrument_id, self._to_note, on_state, inherited, clock, threads=start)
        self._access = Access(instrument_id, profile.display_name, self._incarnation, latch or self._note.latch, clock,
                              lambda: [o.in_words() for o in self._outs.values() if o.held or o.owed])
        self._ends: OrderedDict[str, Future] = OrderedDict()    # by session, for whoever asks again
        self.typed = Typed(self)                        # what a person types in the MetriDeck window
        self.loan = Loan(self)                          # that window has the port for itself
        self._wait_for_nothing = False                  # a Safe State has been asked for that waits for no supply
        for out in self._outs.values() if self._note.records else ():
            out.owed, out.held = True, out.name in self._note.outputs
            out.found_on, out.by_hand = out.held, self._note.by_hand
        self._on_change, self._told = on_change, self._what_counts_locked()
        self._worker.begin()

    # ---- programs ----------------------------------------------------------------------------------------------
    def open_session(self, name: str, *, pid: int = 0, keep_outputs_on: bool = False, only_safe: str = "",
                     on_wait: Callable[[], None] = lambda: None, window: bool = False) -> str:
        """`only_safe`: why this program can do no more than look and make safe. `on_wait` is called about every 0.1 s while
        a request of this program is being worked on: whoever finds that the program is gone meanwhile ends its session
        there and then. `window`: it is the MetriDeck window."""
        with self._lock:
            self._check_open()
            s = self._access.open(name, pid, keep_outputs_on, only_safe, window)
            s.on_wait = on_wait
        self._worker.due_now()
        return s.id

    def end_session(self, session: str, *, clean: bool, power_off: Callable[[], bool] | None = None,
                    even_if_kept: bool = False) -> list[SafeStateResult]:
        """A program ends. What was made safe because of that: after an abnormal end the whole board, unless it was
        opened with `keep_outputs_on`; otherwise only what the program was never told of. `power_off`: as for
        `safe_state`, about this program's own supplies and loads. If they are still on, the answer comes at once: a
        script closes them only after the board. `even_if_kept`: a person ends it, so the whole board goes safe in any case,
        and the answer says what has become of it. It ends once: asked again, also while that is under way, this waits for
        that end and says the same."""
        with self._lock:
            s, again = self._access.sessions.get(session), self._ends.get(session)
            if again is None:
                if s is None:
                    return []
                s.keep = s.keep and not even_if_kept
                self._access.end(s, clean=clean)
                if not self._answers_for_locked(s):     # (then it waits for nobody else's work)
                    self._access.close(s)
                    self._unused_since = self._clock()
                    self._worker.due_now()
                    return []
                done = self._ends[session] = Future()
                for old in [ident for ident, end in self._ends.items() if end.done()][:max(0, len(self._ends) - _ENDS_KEPT)]:
                    del self._ends[old]
                held = any(o.held for o in self._outs.values())     # (from here on it cannot add to them)
        if again is not None:
            return list(again.result())
        waits = not clean and held and not s.keep and power_off is not None and not is_true(power_off)
        with self._note.saved_afterwards():
            try:
                self._worker.submit(lambda: self._end(s, clean, power_off if waits else None), urgent=not clean) \
                    .add_done_callback(partial(pass_on, done))
            except DsoError as exc:                 # it is closed
                done.set_exception(exc)
            if not waits or even_if_kept:
                return done.result()
            done.add_done_callback(partial(self._say_what_failed, s.name))
            return [SafeStateResult(name, "unconfirmed", "goes safe once this program's supplies and loads are off, "
                                    f"{_POWER_OFF_WITHIN_S:g} s later at most") for name in self._outs]

    def _answers_for_locked(self, s: Session) -> bool:
        """The whole board, while it is in control; and once that was taken from it, what it had moved away from safe."""
        c = self._access.controller
        return c is s or c is None and any(o.held and o.by is s for o in self._outs.values())

    def answering(self, pid: int) -> list[str]:
        """The sessions of this process that answer for something, also those that are ending or have ended."""
        with self._lock:
            those = (self._access.controller, *(o.by for o in self._outs.values() if o.held))
            return list(dict.fromkeys(s.id for s in those if s is not None and s.pid == pid))

    def let_go(self, session: str) -> None:
        """This program is done with the board, and its port is closed now, not only after a while: somebody wants to put
        other firmware on it. Not while something is, or may be, away from its safe value, or another program uses it: then
        nothing has changed."""
        s = self._session(session)

        def it_ends() -> None:
            self._access.end(s)
            self._access.close(s)
        self.close_the_port(lambda: self._check_nobody_needs_it_locked(s), it_ends)

    def _check_nobody_needs_it_locked(self, s: Session) -> None:
        away, others = self.what_is_away(), sorted({o.name for o in self._access.sessions.values() if o is not s})
        if away or others:
            raise DsoError(f"{self.instrument_id} stays connected: " + (f"{', '.join(others)} uses it" if not away else
                           f"{away[0]} is not at its safe value" if len(away) == 1 else
                           f"{', '.join(away)} are not at their safe values"))

    def _say_what_failed(self, name: str, done: Future) -> None:
        """Nobody waits for this answer any more."""
        try:
            failed = [f"{r.channel} {r.detail}" for r in done.result() if r.outcome == "failed"]
        except DsoError as exc:                 # the service is stopping, and has made it safe
            log.info("%s: %s", self.instrument_id, exc)
        else:
            if failed:
                log.error("%s: after %s: %s", self.instrument_id, name, "; ".join(failed))

    def _call(self, s: Session, work: Callable[[], Any], *, urgent: bool = False) -> Any:
        """`work` for this program, on the controller's thread."""
        s.on_wait()                             # (it may have died while the note was written)
        done = self._worker.submit(work, urgent=urgent)
        while not wait([done], 0.1).done:
            s.on_wait()
        return done.result()

    def _end(self, s: Session, clean: bool, power_off: Callable[[], bool] | None = None) -> list[SafeStateResult]:
        with self._lock:
            held = [o for o in self._outs.values() if o.held]
            if clean or s.keep:                 # (what is owed goes safe in any case, and whoever ends badly is told so)
                outs = held = [o for o in held if o.by is s and (not o.told or o.owed and not clean)]
            else:
                outs = list(self._outs.values())
            answers = self._access.controller is s or not clean and self._answers_for_locked(s)
        results = self._make_safe(outs, power_off=power_off) if answers and held else []
        with self._lock:
            self._access.close(s)
            self._unused_since = self._clock()
        return results

    def acknowledge(self, session: str, serial: int) -> None:
        """The program has the answer to that `set`, so a clean end may leave the output as it is."""
        with self._lock:
            for out in self._outs.values():
                if out.serial == serial and out.by is not None and out.by.id == session:
                    out.told = True

    # ---- reading -----------------------------------------------------------------------------------------------
    def read(self, session: str, channel: str) -> Reading:
        """What a channel says now: the board is asked."""
        spec = self.profile.channel(channel)
        if isinstance(spec, Output) and not spec.readback:
            raise DsoError(f"{channel} cannot report itself (its file says `readback: none`)")
        s = self._session(session)

        def work() -> Reading:
            self._get_ready()
            if channel in self._board.printed:
                self._between()
                self._listen(0.0)
            if channel not in self._board.printed or self._reading(channel).value is None:
                try:
                    self._ask_for({channel})
                except ExchangeFailed as exc:
                    if exc.kind in ("lost", "refused"):
                        raise
                    self._ask_for({channel})            # one lost answer to a question is nothing
            with self._lock:
                return self._reading(channel).asked_for()
        return self._call(s, work)

    def refresh(self, session: str) -> IoView:
        """Asks for everything. It does not fail: what is wrong is in the view. A board that restarts when it is connected
        may be waited for once: if that was going on when this was asked for, and has failed, that is the answer, and the next
        try is made after it."""
        s, since = self._session(session), self._clock()

        def work() -> IoView:
            asked = self._clock()
            with contextlib.suppress(DsoError):
                with self._lock:
                    if self._contact.failed_since(since):
                        self._contact.try_now()
                        raise ExchangeFailed("it has just been tried", kind="lost", wanted="connect")
                self._get_ready()
                fine = self._look_at_everything()
                if any(o.safe_streak == 1 and not o.held for o in self._outs.values()) or \
                        not fine and len(self._board.modules) > 1:
                    self._look_at_everything()          # safe only counts after the second time
            view, printed = self.view(), () if self._link is None else self._link.printed
            return replace(view, inputs=tuple(r.asked_for(_NEVER if r.channel in printed else asked) for r in view.inputs))
        return self._call(s, work)

    def view(self) -> IoView:
        """What is known right now; it never waits for the board."""
        with self._lock:
            self._check_contact_locked()
            c, lost_since, latch = self._access.controller, self._contact.lost_since, self._access.latch
            return IoView(
                instrument=self.instrument_id, model=self.profile.id, incarnation=self._incarnation, seq=next(self._seq),
                latched=latch is not None, stop_revision=self._access.revision,
                controller=c.id if c else None,
                controller_name=c.name if c else None, controller_pid=c.pid if c else 0,
                contact=self._contact.state, lost_since=lost_since and self._contact.time_of_day(lost_since),
                goes_safe_by_itself=self.profile.goes_safe_by_itself, timeout_s=self._contact.timeout,
                outputs=tuple(o.view(self._reading(o.name)) for o in self._outs.values()),
                inputs=tuple(self._reading(name) for name in self.profile.inputs), actions=tuple(self.profile.actions),
                last_error=self._errors.last, error_count=self._errors.count, note=self._words_locked(),
                lock=latch and Lock(latch["by"], latch["at"]))

    def _reading(self, name: str) -> Reading:
        """The last reading of a channel, as long as it is not too old."""
        out = self._outs.get(name)
        reading = out.reading if out is not None else self._inputs.get(name)
        if reading is None or reading.at is None:
            return Reading(name, None, self.profile.channel(name).unit)
        if self._contact.last_good is None or self._old_since(reading) is not None or \
                out is not None and out.unread_since is not None and self._clock() - out.unread_since >= self._contact.timeout:
            return replace(reading, value=None, fault="stale")
        return reading

    def _what_counts_locked(self) -> tuple:
        """What others hear of at once, unlike a new reading."""
        c = self._access.controller
        return (self._contact.state, self._access.latch is not None, self._access.revision, c and c.id, self._words_locked(),
                *(o.view(self._reading(o.name)).state for o in self._outs.values()))

    def _tell_of_a_change(self) -> None:
        if self._on_change is not None:
            with self._lock:
                now, before = self._what_counts_locked(), self._told
                self._told = now
            if now != before:
                self._on_change()

    def _words_locked(self) -> str:
        """What a person should know."""
        held = [o for o in self._outs.values() if o.held]
        its_timer_runs = self.profile.goes_safe_by_itself and not (self._signals and any(o.by_hand for o in held))
        lost = self._contact.words([o.name for o in held], its_timer_runs)
        trouble = [f"{o.name} {o.trouble}." for o in self._outs.values() if o.owed and o.trouble and not lost]
        silent = []
        for module in (m for m in self._board.modules if m.silent) if self._contact.open else ():
            silent.append(f"{self._since(module)}.")
            if module.left_alone(self._clock()):
                silent.append(f"{self._nothing_until(module.quiet_until or 0.0)}.")
        return " ".join(filter(None, (self.loan.words(), lost, *silent, *trouble, self._access.words(), self.remark)))

    def errors(self) -> list[ErrorEntry]:
        """The last 100, the newest last."""
        return self._errors.entries()

    def away(self) -> bool:
        """An output is, or may be, away from its safe value, and MetriDeck answers for it."""
        return bool(self.what_is_away())

    def what_is_away(self, session: str | None = None) -> list[str]:
        """`session`: only what this program answers for."""
        with self._lock:
            c = self._access.controller
            return [o.name for o in self._outs.values() if (o.held or o.owed) and (
                session is None or c is not None and c.id == session or c is None and o.by is not None and o.by.id == session)]

    def free(self) -> bool:
        """No program uses it, and everything is safe, or it is out of reach: another description may take over."""
        with self._lock:
            return not self.loan.to and (
                not self._needed_locked() or not self._access.sessions and self._contact.state == "lost")

    @property
    def closed(self) -> bool:
        """It does nothing any more: the board may have another controller by now."""
        return self._worker.closing

    def on_record(self) -> set[str]:
        """The outputs that may be away from their safe values, by the note on disk."""
        return self._note.outputs

    @property
    def latch(self) -> dict | None:
        return self._access.latch

    # ---- changing ----------------------------------------------------------------------------------------------
    def set(self, session: str, output: str, value: object, *, decided_at: float | None = None) -> SetResult:
        """Set an output, and say what the board then reads back. `decided_at`: when the program decided that, on this
        controller's clock (default: now)."""
        spec = self.profile.channel(output)
        if not isinstance(spec, Output):
            raise ValueError(f"{output} is an input: it can only be read")
        wanted, out = spec.wanted(value), self._outs[output]
        s, decided = self._may_change(session, decided_at)
        if wanted == spec.safe:
            with self._note.saved_soon():
                return self._call(s, lambda: self._set_safe(s, out, decided))
        with self._note.on_record([output], f"{output} was not changed"):
            return self._call(s, lambda: self._set(s, out, wanted, decided))

    def _set_safe(self, s: Session, out: OutputState, decided: float) -> SetResult:
        try:
            self._take_control(s, decided)
        except ExchangeFailed:
            out.owed = True                     # it goes out as soon as there is contact
            raise
        result = self._make_safe([out])[0]
        if result.outcome == "failed":
            raise VerificationFailed(f"{out.name} {result.detail}")
        return self._set_result(s, out)

    def _set(self, s: Session, out: OutputState, value: Value, decided: float) -> SetResult:
        self._take_control(s, decided)
        self._start_its_timer(out.name)
        spec, before, was_safe, sent, failures = out.spec, out.expected, out.told_safe, [], self._failures

        def last_moment() -> None:
            with self._lock:
                self._check_last_moment_locked(s, decided, out.name)
                out.held, out.owed, out.expected, out.by, out.told = True, False, value, s, False
                out.accepted = out.told_safe = out.typed = out.is_new = False
                out.moves_until = self._clock() + spec.settle_ms / 1000
                out.returned.clear()
            sent.append(True)
        failure = self._send([out], self._board.set, out.name, value, last_moment, sent=sent)
        if failure is not None and not sent:
            raise failure
        refused = failure is not None and failure.kind == "refused"
        if refused:
            out.expected, out.told_safe = before, was_safe
        if not spec.readback:
            if failure is not None:
                raise failure if refused else uncertain(failure)
            self._check_it_still_counts(out, value)
            return self._set_result(s, out)
        try:
            self._pause(spec.settle_ms / 1000, looks=True)
            reading = self._read_back(out, value, failures)
        except ExchangeFailed as exc:
            raise failure if refused else uncertain(failure or exc) from exc
        if not refused and spec.same(reading.value, value):
            self._check_it_still_counts(out, value)
            return self._set_result(s, out)
        with self._lock:                        # this is how it is, then: from here on it is expected to stay so
            if reading.value is not None:       # (a fault says nothing about how it is: `_compare` sees to that)
                out.expected, out.differs = reading.value, 0
            out.settle()
            says_safe = out.held and reading.value is not None and spec.same(reading.value, spec.safe)
        if says_safe:
            self._make_safe([out])
        if refused:
            raise failure
        why = f"was set to {out.with_unit(value)}, but still reads {reading}"
        self._errors.add(out.name, f"{out.name} = {shown(value)}", f"{out.name} {why}")
        raise VerificationFailed(f"{out.name} {why}")

    def _set_result(self, s: Session, out: OutputState) -> SetResult:
        with self._lock:
            out.by, out.told, out.serial = s, False, next(self._serials)
            view = self.view()
            return SetResult(out.serial, view.output(out.name), view)

    def _check_it_still_counts(self, out: OutputState, value: Value) -> None:
        """What the board has said may be a moment old: this PC may have slept, or the board's timer has run out."""
        why = "contact with the board was lost right after that" if not self._contact.open else \
            "control has ended right after that" if out.owed else \
            "the board does not confirm the sign of life" if self._signals and not self._contact.timer_runs() else ""
        if why:
            raise uncertain(ExchangeFailed(f"{why}, so it may have gone safe since", kind="no reply", channel=out.name,
                                           wanted=f"{out.name} = {shown(value)}"))

    def _read_back(self, out: OutputState, value: Value, failures: int) -> Reading:
        """What the output reads after it was set. One reply may be wrong: it takes two that agree to say that it failed, or
        that it worked although something has not been answered since there were so many `failures`: the command itself, or
        a question after it (the board may have restarted)."""
        last: Reading | None = None
        for attempt in range(4):
            before = out.reading
            try:
                self._ask_for({out.name})
            except ExchangeFailed as exc:
                if exc.kind == "lost" or attempt:
                    raise
                continue
            reading = out.reading
            if reading is None or reading is before:
                raise ExchangeFailed(f"the board has printed nothing about {out.name} since", wanted=f"read {out.name}")
            if last is not None and last.value == reading.value or \
                    self._failures == failures and out.spec.same(reading.value, value):
                return reading
            last = reading
        assert last is not None
        return last

    def run(self, session: str, action: str, params: Mapping[str, object], *,
            decided_at: float | None = None) -> dict[str, str]:
        """Carry out an action, and what the board answered. It is never sent a second time by itself."""
        wanted = self.profile.action(action).wanted(params)
        s, decided = self._may_change(session, decided_at)

        def work() -> dict[str, str]:
            self._take_control(s, decided)
            self._start_its_timer(action)
            sent = []

            def last_moment() -> None:
                with self._lock:
                    self._check_last_moment_locked(s, decided, action)
                sent.append(True)
            try:
                return self._exchange(self._board.run, action, wanted, last_moment)
            except ExchangeFailed as exc:
                raise exc if exc.kind == "refused" or not sent else uncertain(exc) from exc
        return self._call(s, work)

    def all_safe(self, session: str, *, unless_another: bool = False) -> list[SafeStateResult]:
        """Every output to its safe value, without a lock. What this program has asked for by another connection until now
        is not done any more, and does not hold it up. If another program is in control, that is only to be had as a Safe
        State: otherwise it would be a way to take the board over. (Or `unless_another`: nothing is done then.)"""
        s = self._session(session)
        self.loan.end(f"{s.name} needs the port")

        def work() -> list[SafeStateResult]:
            if self._access.by_another(s):
                return [] if unless_another else list(self.safe_state(s.name).results)
            return self._make_safe(self._outs.values())
        if self._access.by_another(s):          # (at once, whatever that one is doing)
            return work()
        with self._lock:
            self._access.only_newer(s)
            urgent = self._access.controller not in (None, s)
        with self._note.saved_afterwards():
            return self._call(s, work, urgent=urgent)

    def check_timer(self, session: str, seconds: float, *, decided_at: float | None = None) -> dict[str, Reading]:
        """Say nothing at all to the board for so long, and then what every channel reads: has its firmware gone safe by
        itself? An output only has a value if it has said the same twice in a row since. Everything is made safe
        afterwards. A Safe State cuts it short."""
        s, decided = self._may_change(session, decided_at)

        def work() -> dict[str, Reading]:
            self._take_control(s, decided)
            self._between()
            self._silence = True
            try:
                self._pause(seconds)
                # Ignore the deliberate gap while draining old messages too. A concurrent view must not
                # end control or make the outputs safe before we see what the firmware did.
                self._only_looks = True
            finally:
                with self._lock:                # no sign of life before the outputs have been read
                    self._silence = False
                    self._contact.forget_its_timer()
                    self._contact.alive_at = self._clock()
                    self._forget_the_outputs()
                    self._contact.answered()
                    for module in self._board.modules:
                        if module.reached is not None:
                            module.reached = self._clock()
            try:
                while self._board.printed and self._listen(0.0):
                    pass                        # what it has printed meanwhile
                self._inputs.clear()
                self._forget_the_outputs()
                self._look_at_everything()
                self._read_until_clear(self._outs.values())
                with self._lock:
                    unclear = {o.name for o in self._outs.values() if abs(o.safe_streak) < 2}
                    return {name: (Reading(name, None, self.profile.channel(name).unit) if name in unclear
                                   else self._reading(name)).asked_for()
                            for name in (*self._outs, *self.profile.inputs)}
            finally:
                self._only_looks = False
                self._make_safe(self._outs.values())
        with self._note.saved_afterwards():
            return self._call(s, work)

    # ---- Safe State --------------------------------------------------------------------------------------------
    def safe_state(self, by: str, *, power_off: Callable[[], bool] | None = None) -> IoStop:
        """Everything to its safe value, ahead of whatever else is going on, and locked until `rearm`. `power_off`:
        outputs marked `after_power` wait until it is true, 2 s at most; without it nothing waits, not even what is waiting
        already because a program has failed. Without contact it says so at once, and is done as soon as the board
        answers."""
        with self._lock:
            self._check_open()
            self._check_contact_locked()
            latch = self._access.lock(by)
            stop = IoStop(latch["revision"], (), by, latch["at"])
            for out in self._outs.values():
                out.owed = True
            self._safe_again_at, lost = _NEVER, self._contact.state == "lost"
            if lost:
                self._contact.try_now()
            elif power_off is None:
                self._wait_for_nothing = True
        self.loan.end(f"the Safe State of {by} needs the port")

        def work() -> list[SafeStateResult]:
            self._wait_for_nothing = False
            return self._make_safe(self._outs.values(), power_off=power_off)
        done = None
        if lost:
            self._worker.due_now()
        else:
            done = self._worker.submit(work, urgent=True)
        try:
            self._note.save_soon()      # (meanwhile the board is being made safe)
        except OSError as exc:
            log.error("%s: the lock of a Safe State cannot be written to disk: %s", self.instrument_id, exc)
            stop = replace(stop, record_error=str(exc))
        self._tell_of_a_change()
        with self._note.saved_soon():
            while done is not None and not lost:
                try:
                    return replace(stop, results=tuple(done.result(timeout=0.05)))
                except FutureTimeout:
                    with self._lock:
                        self._check_contact_locked()
                        lost = self._contact.state == "lost" and not done.done()
            why = "no contact with the board: it is sent as soon as the board answers"
            return replace(stop, results=tuple(SafeStateResult(name, "failed", why) for name in self._outs))

    def rearm(self, session: str, revision: int) -> None:
        """Enable the board again after that very Safe State. A program that had lost control may go on, too."""
        with self._lock:
            self._access.rearm(self._session(session), revision)
        with self._note.saved_afterwards():
            self._worker.due_now()
        self._tell_of_a_change()

    def nothing_more(self, why: str) -> None:
        """From now on nothing is changed for any program, nor is the board enabled again."""
        with self._lock:
            self._access.over = why

    def make_safe_and_close(self, why: str, *, power_off: Callable[[], bool] | None = None) -> list[SafeStateResult]:
        """The service stops, or the instrument is removed: also what programs have left on on purpose goes safe.
        `power_off`: as for `safe_state`."""
        self.nothing_more(why)                  # (else another program could switch something on again before `close`)
        self.loan.end(why)                     # wait for this port only after all boards have refused new work

        def work() -> list[SafeStateResult]:
            with self._lock:
                self._access.end_control(why)
                if not self.away():
                    return []
            with contextlib.suppress(DsoError):
                self._connected()
            return self._make_safe(self._outs.values(), power_off=power_off)
        try:
            with self._note.saved_afterwards():
                return self._worker.call(work, urgent=True)
        finally:
            self.close()

    def close(self, *, only_if_free: bool = False) -> bool:
        """Without making anything safe. Returns soon, also if the board does not answer. `only_if_free`: False, and
        nothing is done, unless it is `free`."""
        with self._lock:
            if only_if_free and not self.free():
                return False
            self._worker.closing, link = True, self._link
        if link is not None:
            link.give_up()
        self._worker.close()
        self._disconnect()
        self._note.close()
        self._errors.over()
        return True

    # ---- who may -----------------------------------------------------------------------------------------------
    def _session(self, session: str) -> Session:
        with self._lock:
            self._check_open()
            return self._access.session(session)

    def _may_change(self, session: str, decided_at: float | None) -> tuple[Session, float]:
        """Refuses at once what is not allowed anyway. (It is looked at again when its turn comes.)"""
        decided = self._clock() if decided_at is None else decided_at
        with self._lock:
            s = self._session(session)
            self._check_allowed_locked(s, decided, soon=True)
        return s, decided

    def _check_allowed_locked(self, s: Session, decided: float, *, soon: bool = False) -> None:
        """May this program change something, by a decision made then? (`soon`: see `Access.check`)"""
        self._check_open()
        self._check_contact_locked()
        self._access.check(s, decided, soon=soon)

    def _check_last_moment_locked(self, s: Session, decided: float, what: str) -> None:
        """Right before the command goes out: a Safe State, or the end of the program, may have come meanwhile."""
        self._check_allowed_locked(s, decided)
        if self._signals and not self._contact.timer_runs():
            raise self._no_timer(what)

    def _take_control(self, s: Session, decided: float) -> None:
        """This program is, or now gets, in control of a board that is in order."""
        with self._lock:
            self._check_allowed_locked(s, decided)
        self._get_ready()
        with self._lock:
            self._check_allowed_locked(s, decided)
            new = self._access.grant(s)
            outs = [o for o in self._outs.values() if o.owed or not self._looked_after]
        failed = [r for r in self._make_safe(outs) if r.outcome == "failed"] if outs else []
        if not self._outs:
            self._is_looked_after()
        if failed:
            with self._lock:
                if new and self._access.controller is s:
                    self._access.controller = None
            raise SafeStateError(f"{self.profile.display_name} has to be safe before anything is changed, but " +
                                 "; ".join(f"{r.channel} {r.detail}" for r in failed), failed)

    # ---- making safe -------------------------------------------------------------------------------------------
    def _make_safe(self, outs: Iterable[OutputState], *, power_off: Callable[[], bool] | None = None,
                   automatic: bool = False) -> list[SafeStateResult]:
        """Set these outputs to their safe values, until each has said so twice in a row. What does not work stays
        `owed`, and is tried again by itself (`automatic`: only so often). Does not raise: the results say it."""
        outs = list(outs)
        everything, why = len(outs) == len(self._outs), ""
        with self._lock:
            for out in outs:
                out.owed, out.accepted, out.safe_streak = True, False, 0
        try:
            if self._contact.state == "lost":
                raise ExchangeFailed("it is sent as soon as the board answers", kind="lost")
            self._connected()
            todo = outs
            if power_off is not None and any(o.spec.when != "now" for o in outs) and not is_true(power_off):
                self._send_safe([o for o in outs if o.spec.when == "now"], automatic)
                todo = [o for o in outs if o.spec.when != "now"]
                try:
                    for out in todo:
                        out.waits = True
                    self._pause(_POWER_OFF_WITHIN_S, until=lambda: self._worker.urgent or self._wait_for_nothing
                                or is_true(power_off))
                finally:
                    for out in todo:
                        out.waits = False
            if everything and self.profile.safe is not None and not any(o.breaks for o in outs):
                self._make_go_safe(todo, self._board.make_safe)
                self._confirm(outs)
                todo = [o for o in outs if o.owed]
            for _attempt in range(2):
                if self._send_safe(todo, automatic):
                    self._confirm(outs)
                todo = [o for o in outs if o.owed and not self._board.module(o.name).silent]
            self._from_safe = self._from_safe or everything
            if self._from_safe and not any(o.owed for o in self._outs.values()):
                self._is_looked_after()
        except Interrupted:
            why = "something more urgent came first"
        except DsoError as exc:                         # contact is gone, or it is being closed
            why = f"no contact with the board ({getattr(exc, 'why', exc)})"
        with self._lock:
            return [out.result(why) for out in outs]

    def _is_looked_after(self) -> None:
        """From now on it gets signs of life. (If it could be asked nothing before, `timeout_s` begins only now.)"""
        with self._lock:
            if self._contact.open and not self._can_be_asked:
                self._contact.answered()
            self._looked_after = True

    def _send_safe(self, outs: Iterable[OutputState], automatic: bool) -> bool:
        """Send each its safe value; False if there was nothing to send. One at which the connection broke last time comes
        after the others. Else modules that answer come first, then those that need no pause just now, then what is away from
        safe. A module that does not answer gets only one of them each time, in turn: it may hear, all the same."""
        left = [o for o in outs if not (automatic and o.wait_to_send(self._clock()))]
        sent, tried = bool(left), []

        def order(out: OutputState) -> tuple:
            module = self._board.module(out.name)
            return out.breaks, module.misses, self._pause_of(module), out.sent_at if module.silent else 0.0, not out.held
        while left:
            out = min(left, key=order)
            left.remove(out)
            module = self._board.module(out.name)
            if module.silent and module in tried:
                out.trouble = f"was not set to {out.safe}: {self._why_not(module)}"
                continue
            tried.append(module)
            replies = module.replies
            self._make_go_safe([out], self._board.set, out.name, out.spec.safe)
            out.sent_at = self._clock()
            if out.accepted and module.replies == replies:
                self._between(safe_value=True)  # (if none of them is answered, a question is due now and then)
        return sent

    def _make_go_safe(self, outs: list[OutputState], what: Callable[..., Any], *args: Any) -> None:
        """One command that sets these to their safe values."""
        try:
            self._between(self._board.module(outs[0].name) if outs else None, safe_value=True)
            failure = self._send(outs, what, *args)
            is_lost = failure is not None and failure.kind == "lost"
            for out in outs:
                out.breaks, out.told_safe = out.breaks + 1 if is_lost else 0, not is_lost
        except ExchangeFailed as exc:
            failure = exc
        if failure is not None and failure.kind == "lost":
            raise failure
        with self._lock:
            for out in outs:
                out.expected, out.accepted = out.spec.safe, failure is None
                if failure is not None:
                    out.trouble = f"was not set to {out.safe}: {failure.why}"

    def _send(self, outs: list[OutputState], what: Callable[..., Any], *args: Any,
              sent: Collection[bool] = (True,)) -> ExchangeFailed | None:
        """A command that changes these outputs. What was read before it no longer counts, if it was `sent` at all."""
        failure = None
        try:
            self._exchange(what, *args)
        except ExchangeFailed as exc:
            failure = exc
        if self._contact.up and any(o.name in self._board.printed for o in outs):
            self._listen(0.0)
        with self._lock:
            for out in outs if sent else ():
                out.safe_streak = out.differs = 0
                out.moves_until = self._clock() + out.spec.settle_ms / 1000
        return failure

    def _confirm(self, outs: list[OutputState]) -> None:
        """Look whether they are safe now; those that are are done. One that was, and is not any more, is owed again."""
        waiting = [o for o in outs if o.owed and not self._board.module(o.name).silent]
        self._pause(max((o.spec.settle_ms for o in waiting), default=0) / 1000, looks=True)
        with self._lock:
            for out in (o for o in waiting if not o.spec.readback):
                out.settle()
        self._read_until_clear(waiting)
        with self._lock:
            for out in outs:
                if out.safe_streak <= -2:
                    out.owed = out.held = True
                    if out.accepted:
                        self._does_not_stay(out)
                out.settle()

    def _make_owed_safe(self) -> None:
        if self._clock() >= self._safe_again_at:
            self._make_safe_by_itself([o for o in self._outs.values() if o.owed])
            self._safe_again_at = self._clock() + 1.0

    def _make_safe_by_itself(self, outs: Collection[OutputState]) -> None:
        now = self._clock()
        for out in outs:
            if left := out.wait_to_send(now):
                out.does_not_stay(sent_again=hms(self._contact.time_of_day(now + left)))
        self._make_safe([o for o in outs if not o.wait_to_send(now)], automatic=True)

    # ---- contact -----------------------------------------------------------------------------------------------
    def _connected(self) -> None:
        self.loan.check()
        super()._connected()

    def _get_ready(self) -> None:
        """Connected, and in order: after an interruption everything is still as it was set, or has been made safe. (If that
        is to be done anyway, nothing is read first.)"""
        with self._lock:
            self._check_contact_locked()
        self._connected()
        if not self._contact.in_order and self._looked_after and not all(o.owed for o in self._outs.values()):
            self._look_whether_all_is_as_it_was()
        if any(o.owed for o in self._outs.values()):
            self._make_owed_safe()
        with self._lock:
            if not self._worker.urgent:             # (else that comes first, and then this once more)
                self._contact.is_in_order()

    def _needed_locked(self) -> bool:
        return not self.loan.to and (bool(self._access.sessions) or self.away())

    def _next_try_locked(self) -> float:
        return max(self._contact.try_at(self.away()), self._contact.quiet_until(self._held_locked()))

    # ---- what is due -------------------------------------------------------------------------------------------
    def run_due(self) -> float:
        """The periodic work that is due; how many seconds until there is more."""
        return self._worker.call(self._periodic)

    def _periodic(self) -> float:
        self._tell_of_a_change()                # (what was just done; and below what has happened by itself)
        try:
            self._do_what_is_due()
        except (Interrupted, ExchangeFailed):
            pass
        except DsoError:
            if not self._worker.closing:
                raise
        self._tell_of_a_change()
        with self._lock:
            if self._worker.urgent:
                return 0.0
            if not self._contact.up:
                needed = self._needed_locked() or self._contact.last_good is not None
                return max(0.0, self._next_try_locked() - self._clock()) if needed else 3600.0
            due = [self._next_poll, self._due_for_a_sign()]
            if self._board.printed:
                due.append(self._listen_at)
            if not self._needed_locked():
                due.append(self._unused_since + _UNUSED_S)
            if any(o.owed for o in self._outs.values()):
                due.append(self._safe_again_at)
            return max(0.0, min(due) - self._clock())

    def _do_what_is_due(self) -> None:
        self._note.catch_up()
        with self._lock:
            self._check_contact_locked()
            if not self._needed_locked() and (self._contact.last_good is None or
                                              self._clock() - self._unused_since >= _UNUSED_S):
                self._close_locked()
            wanted = self._needed_locked() or self._contact.last_good is not None
        if self._contact.up and not self._contact.open:
            self._disconnect()
        if not wanted or not self._contact.up and self._clock() < self._next_try_locked():
            return
        self._get_ready()
        self._between()
        if self._clock() >= self._next_poll - 1e-6:
            self._next_poll = self._clock() + self.profile.settings.poll_s
            if not self._look_at_everything():
                self._next_poll = min(self._next_poll, self._clock() + self._contact.timeout / 4)
            elif self._board.is_behind:
                if not self._board.polls:
                    self._sign_of_life()        # (it can only be asked who it is)
                self._next_poll = self._clock()
        elif self._board.printed and self._clock() >= self._listen_at - 1e-6:
            self._listen(0.0)
        self._first_things_first()

    # ---- the note on disk --------------------------------------------------------------------------------------
    def _to_note(self) -> tuple[set[str], dict | None, bool]:
        with self._lock:
            held = {o.name for o in self._outs.values() if o.held} | self._note.about_to
            return held or {o.name for o in self._outs.values() if o.owed}, self._access.latch, \
                any(o.by_hand for o in self._outs.values())
