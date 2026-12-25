"""The one place that talks to an I/O board, and that keeps its outputs safe.

One controller for each board, with one thread that does all the talking (`Worker`). In short:

* **One program controls the whole board**, from its first change until it ends. Others may read, and make it safe.
* **Safe State** comes before everything else and is locked until somebody enables the board again (`rearm`).
* **Safe is what the board has said twice in a row.** Until then an output is `owed`: its safe value is sent again.
* **Whatever is unclear starts from safe**: contact lost for `timeout_s`, an output that reads otherwise than it was set,
  a board that nobody has looked after on this connection. The program then loses control and is told why.
* **Nothing but a safe value is ever sent twice.** If an answer is missing, reading the output decides.
* Before the first output leaves its safe value, a **note** on disk says so (`BoardNote`). A restarted service makes that
  board safe before anything else. Whoever asks for the change writes it, so a slow disk never holds up a safe value.

`_lock` guards what other threads may see and change; methods ending in `_locked` expect it to be held. Whatever talks to
the board (`Talk`) runs on the controller's thread (with `start=False`: on the caller's)."""
from __future__ import annotations

import contextlib
import itertools
import logging
import secrets
import time
from collections import Counter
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
from .output import OutputState
from .profile import IoProfile, Output
from .talk import Talk
from .types import BoardLink, ErrorEntry, IoStop, IoView, Module, Reading, SetResult, Value, shown, uncertain
from .worker import is_true

log = logging.getLogger(__name__)

BOARDS_FILE = "io-boards.json"          # the notes of all boards, in the service folder
_UNUSED_S = 30.0                        # nobody needs the board for this long: the connection is closed
_POWER_OFF_WITHIN_S = 2.0               # how long relays wait for supplies and loads at most
_NEVER = float("-inf")


class IoController(Talk):
    def __init__(self, profile: IoProfile, connect: Callable[[], BoardLink], *, instrument_id: str,
                 on_state: Callable[[list[dict], dict | None], None] | None = None, inherited: dict | None = None,
                 latch: dict | None = None, clock: Callable[[], float] = steady,
                 sleep: Callable[[float], None] = time.sleep, start: bool = True) -> None:
        """`on_state(records, latch)` writes the note and the lock to disk; `inherited`: what it had written before the
        service was restarted. `latch`: the lock of the controller before this one, which may not be on disk.
        `start=False`: no thread, the caller calls `run_due()`."""
        super().__init__(profile, connect, instrument_id=instrument_id, clock=clock, sleep=sleep, start=start)
        self._incarnation = secrets.token_hex(4)
        self._seq, self._serials = itertools.count(1), itertools.count(1)
        self._unused_since = clock()
        self.remark = ""                        # what the service adds to the view's note
        self._note = BoardNote(instrument_id, self._to_note, on_state, inherited, clock, threads=start)
        self._access = Access(instrument_id, profile.display_name, self._incarnation, latch or self._note.latch, clock)
        self._about_to: Counter[str] = Counter()        # outputs somebody is about to move away from safe
        self._only_looks = False                        # `check_timer`: nothing is changed until everything has been read
        self._wait_for_nothing = False                  # a Safe State has been asked for that waits for no supply
        for out in self._outs.values() if self._note.records else ():
            out.owed, out.held = True, out.name in self._note.outputs
        self._worker.begin()

    # ---- programs ----------------------------------------------------------------------------------------------
    def open_session(self, name: str, *, pid: int = 0, keep_outputs_on: bool = False, only_safe: str = "",
                     on_wait: Callable[[], None] = lambda: None) -> str:
        """`only_safe`: why this program can do no more than look and make safe. `on_wait` is called about every 0.1 s while
        a request of this program is being worked on: whoever finds that the program is gone meanwhile ends its session
        there and then."""
        with self._lock:
            self._check_open()
            s = self._access.open(name, pid, keep_outputs_on, only_safe)
            s.on_wait = on_wait
        self._worker.due_now()
        return s.id

    def end_session(self, session: str, *, clean: bool,
                    power_off: Callable[[], bool] | None = None) -> list[SafeStateResult]:
        """A program ends. What was made safe because of that: after an abnormal end the whole board, unless it was
        opened with `keep_outputs_on`; otherwise only what the program was never told of. `power_off`: as for
        `safe_state`, about this program's own supplies and loads. If they are still on, the answer comes at once: a
        script closes them only after the board."""
        with self._lock:
            s = self._access.sessions.get(session)
            if s is None or s.over:
                return []
            self._access.end(s)
            urgent = not clean and self._access.controller is s
            held = any(o.held for o in self._outs.values())     # (from here on it cannot add to them)
        waits = urgent and held and not s.keep and power_off is not None and not is_true(power_off)
        with self._note.saved_afterwards():
            done = self._worker.submit(lambda: self._end(s, clean, power_off if waits else None), urgent=urgent)
            if not waits:
                return done.result()
            done.add_done_callback(partial(self._say_what_failed, s.name))
            return [SafeStateResult(name, "unconfirmed", "goes safe once this program's supplies and loads are off, "
                                    f"{_POWER_OFF_WITHIN_S:g} s later at most") for name in self._outs]

    def _say_what_failed(self, name: str, done: Future) -> None:
        """Nobody waits for this answer any more."""
        try:
            failed = [f"{r.channel} {r.detail}" for r in done.result() if r.outcome == "failed"]
        except DsoError as exc:                 # the service is stopping, and has made it safe
            log.info("%s: %s", self.instrument_id, exc)
        else:
            if failed:
                log.error("%s: after %s: %s", self.instrument_id, name, "; ".join(failed))

    def _call(self, s: Session, work: Callable[[], Any]) -> Any:
        """`work` for this program, on the controller's thread."""
        s.on_wait()                             # (it may have died while the note was written)
        done = self._worker.submit(work)
        while not wait([done], 0.1).done:
            s.on_wait()
        return done.result()

    def _end(self, s: Session, clean: bool, power_off: Callable[[], bool] | None = None) -> list[SafeStateResult]:
        with self._lock:
            held = [o for o in self._outs.values() if o.held]
            if clean or s.keep:
                outs = held = [o for o in held if o.by is s and not o.told]
            else:
                outs = list(self._outs.values())
            in_control = self._access.controller is s
        results = self._make_safe(outs, power_off=power_off) if in_control and held else []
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
        """Asks for everything. It does not fail: what is wrong is in the view."""
        s = self._session(session)

        def work() -> IoView:
            asked = self._clock()
            with contextlib.suppress(DsoError):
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
            c, lost_since = self._access.controller, self._contact.lost_since
            return IoView(
                instrument=self.instrument_id, model=self.profile.id, incarnation=self._incarnation, seq=next(self._seq),
                latched=self._access.latch is not None, stop_revision=self._access.revision,
                controller=c.id if c else None,
                controller_name=c.name if c else None, controller_pid=c.pid if c else 0,
                contact=self._contact.state, lost_since=lost_since and self._contact.time_of_day(lost_since),
                goes_safe_by_itself=self.profile.goes_safe_by_itself, timeout_s=self._contact.timeout,
                outputs=tuple(o.view(self._reading(o.name)) for o in self._outs.values()),
                inputs=tuple(self._reading(name) for name in self.profile.inputs), actions=tuple(self.profile.actions),
                last_error=self._errors.last, error_count=self._errors.count, note=self._words_locked())

    def _reading(self, name: str) -> Reading:
        """The last reading of a channel, as long as it is not too old."""
        out = self._outs.get(name)
        reading = out.reading if out is not None else self._inputs.get(name)
        if reading is None or reading.at is None:
            return Reading(name, None, self.profile.channel(name).unit)
        oldest = self.profile.settings.stale_s
        if self._link is None or name not in self._link.printed:
            oldest = max(oldest, 2 * self.profile.settings.poll_s, 2 * self._look_took)
        if self._contact.last_good is None or self._clock() - reading.at > oldest:
            return replace(reading, value=None, fault="stale")
        return reading

    def _words_locked(self) -> str:
        """What a person should know."""
        lost = self._contact.words([o.name for o in self._outs.values() if o.held], self.profile.goes_safe_by_itself)
        trouble = [f"{o.name} {o.trouble}." for o in self._outs.values() if o.owed and o.trouble and not lost]
        silent = []
        for module in (m for m in self._board.modules if m.silent) if self._contact.open else ():
            silent.append(f"{self._since(module)}.")
            if module.left_alone(self._clock()):
                silent.append(f"{self._nothing_until(module.quiet_until or 0.0)}.")
        return " ".join(filter(None, (lost, *silent, *trouble, self._access.words(), self.remark)))

    def _since(self, module: Module) -> str:
        return f"The module with device id {module.device} does not answer since " \
               f"{hms(self._contact.time_of_day(module.reached or 0.0))}"

    def errors(self) -> list[ErrorEntry]:
        """The last 100, the newest last."""
        return self._errors.entries()

    def away(self) -> bool:
        """An output is, or may be, away from its safe value, and MetriDeck answers for it."""
        return bool(self.what_is_away())

    def what_is_away(self) -> list[str]:
        with self._lock:
            return [o.name for o in self._outs.values() if o.held or o.owed]

    def free(self) -> bool:
        """No program uses it, and everything is safe, or it is out of reach: another description may take over."""
        with self._lock:
            return not self._needed_locked() or not self._access.sessions and self._contact.state == "lost"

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
        with self._note.saved_afterwards():
            if wanted == spec.safe:
                return self._call(s, lambda: self._set_safe(s, out, decided))
            with self._lock:
                self._about_to[output] += 1
            try:
                try:
                    self._note.save()
                except OSError as exc:
                    raise DsoError(f"{output} was not changed: the note that it is away from its safe value cannot be "
                                   f"written to disk ({exc})") from exc
                return self._call(s, lambda: self._set(s, out, wanted, decided))
            finally:
                with self._lock:
                    self._about_to[output] -= 1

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
        spec, before, sent, failures = out.spec, out.expected, [], self._failures

        def last_moment() -> None:
            with self._lock:
                self._check_last_moment_locked(s, decided, out.name)
                out.held, out.owed, out.expected, out.by, out.told, out.accepted = True, False, value, s, False, False
                out.resent.clear()
            sent.append(True)
        failure = self._send([out], self._board.set, out.name, value, last_moment)
        if failure is not None and not sent:
            raise failure
        refused = failure is not None and failure.kind == "refused"
        if refused:
            out.expected = before
        if not spec.readback:
            if failure is not None:
                raise failure if refused else uncertain(failure)
            self._check_it_still_counts(out, value)
            return self._set_result(s, out)
        try:
            self._pause(spec.settle_ms / 1000)
            reading = self._read_back(out, value, failures)
        except ExchangeFailed as exc:
            raise failure if refused else uncertain(failure or exc) from exc
        if not refused and spec.same(reading.value, value):
            self._check_it_still_counts(out, value)
            return self._set_result(s, out)
        with self._lock:                        # this is how it is, then: from here on it is expected to stay so
            out.expected, out.differs = reading.value, 0
            out.settle()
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

    def all_safe(self, session: str) -> list[SafeStateResult]:
        """Every output to its safe value, without a lock. If another program is in control, that is only to be had as a
        Safe State: otherwise it would be a way to take the board over."""
        s = self._session(session)

        def work() -> list[SafeStateResult]:
            if self._controlled_by_another(s):
                return list(self.safe_state(s.name).results)
            return self._make_safe(self._outs.values())
        if self._controlled_by_another(s):                      # (at once, whatever that one is doing)
            return work()
        with self._note.saved_afterwards():
            return self._call(s, work)

    def _controlled_by_another(self, s: Session) -> bool:
        with self._lock:
            return self._access.controller not in (None, s)

    def check_timer(self, session: str, seconds: float) -> dict[str, Reading]:
        """Say nothing at all to the board for so long, and then what every channel reads: has its firmware gone safe by
        itself? An output only has a value if it has said the same twice in a row since. Everything is made safe
        afterwards. A Safe State cuts it short."""
        s, decided = self._may_change(session, None)

        def work() -> dict[str, Reading]:
            self._take_control(s, decided)
            self._between()
            self._silence = True
            try:
                self._pause(seconds)
            finally:
                with self._lock:                # no sign of life before the outputs have been read
                    self._silence, self._contact.alive_at = False, self._clock()
                    self._contact.answered()
                    for module in self._board.modules:
                        if module.reached is not None:
                            module.reached = self._clock()
            try:
                while self._board.printed and self._listen(0.0):
                    pass                        # what it has printed meanwhile
                self._inputs.clear()
                self._forget_the_outputs()
                self._only_looks = True         # (else what is made safe would seem to have done it by itself)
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

        def work() -> list[SafeStateResult]:
            self._wait_for_nothing = False
            return self._make_safe(self._outs.values(), power_off=power_off)
        done = None
        if lost:
            self._worker.due_now()
        else:
            done = self._worker.submit(work, urgent=True)
        try:
            self._note.save()      # (meanwhile the board is being made safe)
        except OSError as exc:
            log.error("%s: the lock of a Safe State cannot be written to disk: %s", self.instrument_id, exc)
            stop = replace(stop, record_error=str(exc))
        with self._note.saved_afterwards():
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

    def nothing_more(self, why: str) -> None:
        """From now on nothing is changed for any program, nor is the board enabled again."""
        with self._lock:
            self._access.over = why

    def make_safe_and_close(self, why: str, *, power_off: Callable[[], bool] | None = None) -> list[SafeStateResult]:
        """The service stops, or the instrument is removed: also what programs have left on on purpose goes safe.
        `power_off`: as for `safe_state`."""
        self.nothing_more(why)                  # (else another program could switch something on again before `close`)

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
            self._looked_after = True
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
                self._pause(_POWER_OFF_WITHIN_S, until=lambda: self._worker.urgent or self._wait_for_nothing
                            or is_true(power_off))
                todo = [o for o in outs if o.spec.when != "now"]
            if everything and self.profile.safe is not None and not any(o.breaks for o in outs):
                self._make_go_safe(todo, self._board.make_safe)
                self._confirm(outs)
                todo = [o for o in outs if o.owed]
            for _attempt in range(2):
                if self._send_safe(todo, automatic):
                    self._confirm(outs)
                todo = [o for o in outs if o.owed and not self._board.module(o.name).silent]
            if everything and not any(o.owed for o in outs):
                self._looked_after = True
        except Interrupted:
            why = "something more urgent came first"
        except DsoError as exc:                         # contact is gone, or it is being closed
            why = f"no contact with the board ({getattr(exc, 'why', exc)})"
        with self._lock:
            return [out.result(why) for out in outs]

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
            self._make_go_safe([out], self._board.set, out.name, out.spec.safe)
            out.sent_at = self._clock()
            if automatic and not module.silent:
                out.resent.append(self._clock())
        return sent

    def _make_go_safe(self, outs: list[OutputState], what: Callable[..., Any], *args: Any) -> None:
        """One command that sets these to their safe values."""
        try:
            self._between(self._board.module(outs[0].name) if outs else None, safe_value=True)
            failure = self._send(outs, what, *args)
            for out in outs:
                out.breaks = out.breaks + 1 if failure is not None and failure.kind == "lost" else 0
        except ExchangeFailed as exc:
            failure = exc
        if failure is not None and failure.kind == "lost":
            raise failure
        with self._lock:
            for out in outs:
                out.expected, out.accepted = out.spec.safe, failure is None
                if failure is not None:
                    out.trouble = f"was not set to {out.safe}: {failure.why}"

    def _send(self, outs: list[OutputState], what: Callable[..., Any], *args: Any) -> ExchangeFailed | None:
        """A command that changes these outputs. What was read before it no longer counts."""
        failure = None
        try:
            self._exchange(what, *args)
        except ExchangeFailed as exc:
            failure = exc
        if self._contact.up and any(o.name in self._board.printed for o in outs):
            self._listen(0.0)
        with self._lock:
            for out in outs:
                out.safe_streak = out.differs = 0
        return failure

    def _confirm(self, outs: list[OutputState]) -> None:
        """Look whether they are safe now; those that are are done. One that was, and is not any more, is owed again."""
        waiting = [o for o in outs if o.owed and not self._board.module(o.name).silent]
        self._pause(max((o.spec.settle_ms for o in waiting), default=0) / 1000)
        self._read_until_clear(waiting)
        with self._lock:
            for out in outs:
                if out.safe_streak <= -2:
                    out.owed = out.held = True
                    if out.accepted:
                        self._does_not_stay(out)
                out.settle()

    def _does_not_stay(self, out: OutputState) -> None:
        out.does_not_stay()
        self._errors.add(out.name, f"{out.name} = {out.safe}", f"{out.name} {out.trouble}")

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

    def _upset(self, why: str) -> bool:
        """Something is not as it was set, and nobody knows what else is not: start again from safe."""
        self._errors.add("", "", why)
        with self._lock:
            self._contact.looked = True
            self._access.end_control(f"{why}, so everything is made safe ({hms(time.time())})")
        self._make_safe_by_itself(self._outs.values())
        return True

    # ---- looking -----------------------------------------------------------------------------------------------
    def _compare(self) -> bool:
        """Is every output still as it was set? One reply may be wrong, two in a row are not. True if not, and everything
        has been made safe because of that."""
        for out in self._outs.values() if self._looked_after else ():
            if not out.spec.readback or out.owed:
                continue
            printed = out.name in self._board.printed
            unread = out.reading.at if printed and out.reading is not None else out.unread_since    # (a line may come late)
            if out.differs == 1:
                if not printed:                                 # (else the next line will say it)
                    self._next_poll = self._clock()
            elif out.differs and not out.held:                  # it was safe, and is not any more
                with self._lock:
                    out.owed, out.held, self._safe_again_at = True, True, _NEVER
                    self._does_not_stay(out)
            elif out.differs:
                return self._upset(f"the output {out.name} reads {out.says()} although it was set to {out.with_unit(out.expected)}")
            elif out.held and unread is not None and self._clock() - unread >= (
                    self.profile.settings.stale_s if printed else self._contact.timeout):
                return self._upset(f"the output {out.name} cannot be read any more")
        return False

    def _look_whether_all_is_as_it_was(self) -> None:
        """After an interruption, however short: the board may have restarted. Unless every output says that it still is as
        it was set, everything is made safe."""
        if blind := [f"{o.name} is still {o.with_unit(o.expected)}" for o in self._outs.values()
                     if o.held and not o.owed and not o.spec.readback]:
            self._upset(f"after an interruption nobody knows whether {' and '.join(blind)}")
            return
        unclear = {o.name for o in self._outs.values() if o.spec.readback}
        until, tries = self._clock() + self.profile.settings.stale_s, 0
        while unclear and tries < 4 and self._clock() < until:
            tries += 1
            try:
                self._ask_for(unclear)
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
            if self._compare():
                return
            unclear = {name for name in unclear if self._outs[name].differs or self._outs[name].silent}
            if all(self._board.module(name).silent for name in unclear):
                unclear = {name for name in unclear if self._outs[name].held}       # (the others were safe)
                break
        if unclear:
            self._upset(f"after an interruption {', '.join(sorted(unclear))} cannot be read")

    # ---- contact -----------------------------------------------------------------------------------------------
    def _get_ready(self) -> None:
        """Connected, and in order: after an interruption everything is still as it was set, or has been made safe. (If that
        is to be done anyway, nothing is read first.)"""
        with self._lock:
            self._check_contact_locked()
        self._connected()
        if not self._contact.in_order and self._looked_after and not all(o.owed for o in self._outs.values()):
            self._look_whether_all_is_as_it_was()
        self._contact.looked = True
        if any(o.owed for o in self._outs.values()):
            self._make_owed_safe()
        with self._lock:
            if not self._worker.urgent:             # (else that comes first, and then this once more)
                self._contact.is_in_order()

    def _needed_locked(self) -> bool:
        return bool(self._access.sessions) or self.away()

    def _next_try_locked(self) -> float:
        return max(self._contact.next_try, self._contact.quiet_until(self._held_locked()))

    def _check_contact_locked(self) -> None:
        """No answer for `timeout_s`: contact is lost, whoever notices it first."""
        if self._silence or not self._contact.overdue():
            self._check_modules_locked()
            return
        if self._contact.up and not self._can_be_asked:
            self._contact.answered()                    # nobody can tell
            return
        if self._held_locked():
            for out in self._outs.values():
                out.owed = True
        at = hms(self._contact.time_of_day(self._contact.good_at or 0.0))
        self._access.end_control(f"contact with the board was lost at {at}")
        self._looked_after = False
        self._forget_the_outputs()
        self._contact.lose(self._needed_locked())

    def _check_modules_locked(self) -> None:
        """The same for one of several modules on a cable: if nobody knows what an output on it does, everything is made
        safe, on the others too. (With nothing on there, it is only a fault.)"""
        if self._silence or not self._contact.open:
            return
        for module in self._board.modules if self.profile.keepalive == "any" else ():
            if module.cut_off(self._clock(), self._contact.timeout) and self._held_locked(module):
                module.leave_alone(self._contact.long_enough)
        for out in self._outs.values():
            module = self._board.module(out.name)
            if out.held and not out.owed and module.cut_off(self._clock(), self._contact.timeout):
                since = self._since(module)
                why = f"the output {out.name} is out of reach: {since[0].lower()}{since[1:]}"
                self._errors.add("", "", why)
                self._access.end_control(f"{why}, so everything is made safe")
                for each in self._outs.values():
                    each.owed = True
                self._safe_again_at = _NEVER
                return

    # ---- what is due -------------------------------------------------------------------------------------------
    def run_due(self) -> float:
        """The periodic work that is due; how many seconds until there is more."""
        return self._worker.call(self._periodic)

    def _periodic(self) -> float:
        try:
            self._do_what_is_due()
        except (Interrupted, ExchangeFailed):
            pass
        except DsoError:
            if not self._worker.closing:
                raise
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
                self._contact.closed()
                self._looked_after = False
                self._forget_the_outputs()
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
        elif self._board.printed and self._clock() >= self._listen_at - 1e-6:
            self._listen(0.0)
        self._first_things_first()

    def _first_things_first(self) -> None:
        """Is every output still as it was set? And what is to be safe is made so, before anything else is read."""
        if self._only_looks:
            return
        self._compare()
        if any(o.owed for o in self._outs.values()):
            self._make_owed_safe()

    # ---- the note on disk --------------------------------------------------------------------------------------
    def _to_note(self) -> tuple[set[str], dict | None]:
        with self._lock:
            held = {o.name for o in self._outs.values() if o.held} | {n for n, count in self._about_to.items() if count}
            return held or {o.name for o in self._outs.values() if o.owed}, self._access.latch
