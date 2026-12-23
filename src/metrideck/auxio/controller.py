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
the board runs on the controller's thread (with `start=False`: on the caller's)."""
from __future__ import annotations

import contextlib
import itertools
import logging
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import replace
from typing import Any

from ..drivers.protocols import SafeStateResult
from ..errors import (ControlDenied, ControlEnded, DsoError, ExchangeFailed, Interrupted, SafeStateError,
                      SafeStateLatched, StaleDecision, UncertainExecution, VerificationFailed)
from .contact import Contact, steady
from .journal import BoardNote, ErrorLog, hms
from .output import OutputState, Session
from .profile import Exchange, IoProfile, Output
from .types import BoardLink, ErrorEntry, IoStop, IoView, Reading, SetResult, Value, shown
from .worker import Worker

log = logging.getLogger(__name__)

BOARDS_FILE = "io-boards.json"          # the notes of all boards, in the service folder
_UNUSED_S = 30.0                        # nobody needs the board for this long: the connection is closed
_POWER_OFF_WITHIN_S = 2.0               # how long relays wait for supplies and loads at most
_NEVER = float("-inf")


class IoController:
    def __init__(self, profile: IoProfile, connect: Callable[[], BoardLink], *, instrument_id: str,
                 on_state: Callable[[list[dict], dict | None], None] | None = None, inherited: dict | None = None,
                 clock: Callable[[], float] = steady, sleep: Callable[[float], None] = time.sleep,
                 start: bool = True) -> None:
        """`on_state(records, latch)` writes the note and the lock to disk; `inherited`: what it had written before the
        service was restarted. `start=False`: no thread, the caller calls `run_due()`."""
        self.profile, self.instrument_id = profile, instrument_id
        self._connect, self._clock = connect, clock
        self._contact = Contact(profile.settings.timeout_s, clock)
        self._signals = isinstance(profile.keepalive, Exchange)
        self._incarnation = secrets.token_hex(4)
        self._lock = threading.RLock()
        self._seq, self._serials, self._ids = itertools.count(1), itertools.count(1), itertools.count(1)
        # programs
        self._sessions: dict[str, Session] = {}
        self._controller: Session | None = None
        self._changed_at = _NEVER               # the last Safe State, `rearm` or end of a program's control
        self._why = ""                          # what the last program to lose control was told
        # the board
        self._outs = {name: OutputState(spec) for name, spec in profile.outputs.items()}
        self._inputs: dict[str, Reading] = {}
        self._looked_after = False              # everything has been made safe on this connection, or set since
        self._link: BoardLink | None = None
        self._next_poll = self._alive_at = self._safe_again_at = _NEVER
        self._unused_since = clock()
        self._silence = False                   # on purpose: `check_timer`
        self._making_safe = 0
        # what is kept
        self._errors = ErrorLog(instrument_id)
        self._note = BoardNote(on_state, inherited)
        self._latch, self._save_again_at = self._note.latch, _NEVER
        self._revision = int(self._latch["revision"]) if self._latch else 0
        self._about_to: Counter[str] = Counter()        # outputs somebody is about to move away from safe
        for out in self._outs.values() if self._note.records else ():
            out.owed, out.held = True, out.name in self._note.outputs
        self._worker = Worker(instrument_id, self._periodic, clock=clock, sleep=sleep, start=start)

    # ---- programs ----------------------------------------------------------------------------------------------
    def open_session(self, name: str, *, pid: int = 0, keep_outputs_on: bool = False) -> str:
        with self._lock:
            self._check_open()
            s = Session(f"{self._incarnation}-{next(self._ids)}", name, pid, keep_outputs_on)
            self._sessions[s.id] = s
        self._worker.due_now()
        return s.id

    def end_session(self, session: str, *, clean: bool) -> list[SafeStateResult]:
        """A program ends. What was made safe because of that: after an abnormal end the whole board, unless it was
        opened with `keep_outputs_on`; otherwise only what the program was never told of."""
        with self._lock:
            s = self._sessions.get(session)
            if s is None or s.over:
                return []
            s.over = True                       # what is still waiting of it is refused
        with self._saved_afterwards():
            return self._worker.call(lambda: self._end(s, clean))

    def _end(self, s: Session, clean: bool) -> list[SafeStateResult]:
        with self._lock:
            held = [o for o in self._outs.values() if o.held]
            if clean or s.keep:
                outs = held = [o for o in held if o.by is s and not o.told]
            else:
                outs = list(self._outs.values())
            in_control = self._controller is s
        results = self._make_safe(outs) if in_control and held else []
        with self._lock:
            self._sessions.pop(s.id, None)
            if self._controller is s:
                self._controller, self._changed_at = None, self._clock()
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
        self._session(session)

        def work() -> Reading:
            self._get_ready()
            if channel not in self._board.printed or self._reading(channel).value is None:
                self._ask_for({channel})
            with self._lock:
                return self._reading(channel)
        return self._worker.call(work)

    def refresh(self, session: str) -> IoView:
        """Asks for everything. It does not fail: what is wrong is in the view."""
        self._session(session)

        def work() -> IoView:
            with contextlib.suppress(DsoError):
                self._get_ready()
                self._look_at_everything()
                if any(o.safe_streak == 1 and not o.held for o in self._outs.values()):
                    self._look_at_everything()          # safe only counts after the second time
            return self.view()
        return self._worker.call(work)

    def view(self) -> IoView:
        """What is known right now; it never waits for the board."""
        with self._lock:
            self._check_contact_locked()
            c, lost_since = self._controller, self._contact.lost_since
            return IoView(
                instrument=self.instrument_id, model=self.profile.id, incarnation=self._incarnation, seq=next(self._seq),
                latched=self._latch is not None, stop_revision=self._revision, controller=c.id if c else None,
                controller_name=c.name if c else None, controller_pid=c.pid if c else 0,
                contact=self._contact.state, lost_since=None if lost_since is None else self._time_of_day(lost_since),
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
            oldest = max(oldest, 2 * self.profile.settings.poll_s)
        if self._contact.last_good is None or self._clock() - reading.at > oldest:
            return replace(reading, value=None, fault="stale")
        return reading

    def _words_locked(self) -> str:
        """What a person should know."""
        parts, lost_since = [], self._contact.lost_since
        if lost_since is not None:
            parts.append(f"No contact since {hms(self._time_of_day(lost_since))}.")
            held = [o.name for o in self._outs.values() if o.held]
            if held and self.profile.goes_safe_by_itself:
                at = hms(self._time_of_day(lost_since + self._contact.timeout))
                parts.append(f"The board should have gone safe by itself at {at}, not confirmed.")
            elif held:
                parts.append(f"These may still be on: {', '.join(held)}.")
        else:
            parts += [f"{o.name} {o.trouble}." for o in self._outs.values() if o.owed and o.trouble]
        if self._latch is not None:
            parts.append(f"Safe State by {self._latch['by']} at {hms(self._latch['at'])}: nothing is changed until the "
                         "board is enabled again.")
        elif self._why:
            parts.append(self._why)
        return " ".join(parts)

    def errors(self) -> list[ErrorEntry]:
        """The last 100, the newest last."""
        return self._errors.entries()

    def away(self) -> bool:
        """An output is, or may be, away from its safe value, and MetriDeck answers for it."""
        with self._lock:
            return any(o.held or o.owed for o in self._outs.values())

    def idle(self) -> bool:
        with self._lock:
            return not self._sessions and not self.away()

    # ---- changing ----------------------------------------------------------------------------------------------
    def set(self, session: str, output: str, value: object, *, decided_at: float | None = None) -> SetResult:
        """Set an output, and say what the board then reads back. `decided_at`: when the program decided that, on this
        controller's clock (default: now)."""
        spec = self.profile.channel(output)
        if not isinstance(spec, Output):
            raise ValueError(f"{output} is an input: it can only be read")
        wanted, out = spec.wanted(value), self._outs[output]
        s, decided = self._may_change(session, decided_at)
        with self._saved_afterwards():
            if wanted == spec.safe:
                return self._worker.call(lambda: self._set_safe(s, out, decided))
            with self._lock:
                self._about_to[output] += 1
            try:
                try:
                    self._note.save(self._to_note)
                except OSError as exc:
                    raise DsoError(f"{output} was not changed: the note that it is away from its safe value cannot be "
                                   f"written to disk ({exc})") from exc
                return self._worker.call(lambda: self._set(s, out, wanted, decided))
            finally:
                with self._lock:
                    self._about_to[output] -= 1

    def _set_safe(self, s: Session, out: OutputState, decided: float) -> SetResult:
        self._take_control(s, decided)
        result = self._make_safe([out])[0]
        if result.outcome == "failed":
            raise VerificationFailed(f"{out.name} {result.detail}")
        return self._set_result(s, out)

    def _set(self, s: Session, out: OutputState, value: Value, decided: float) -> SetResult:
        self._take_control(s, decided)
        self._between()
        spec, before = out.spec, out.expected
        with self._lock:                        # the last moment for a Safe State to come first
            self._check_allowed_locked(s, decided)
            out.held, out.owed, out.expected, out.by, out.told = True, False, value, s, False
        failure = self._send([out], self._board.set, out.name, value)
        refused = failure is not None and failure.kind == "refused"
        if refused:
            out.expected = before
        if not spec.readback:
            if failure is not None:
                raise failure if refused else _uncertain(failure)
            return self._set_result(s, out)
        try:
            self._pause(spec.settle_ms / 1000)
            reading = self._read_back(out, value)
        except ExchangeFailed as exc:
            raise failure if refused else _uncertain(failure or exc) from exc
        if not refused and spec.same(reading.value, value):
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

    def _read_back(self, out: OutputState, value: Value) -> Reading:
        """What the output reads after it was set. One reply may be wrong: it takes two that agree to say it failed."""
        last: Reading | None = None
        for attempt in range(4):
            try:
                self._ask_for({out.name})
            except ExchangeFailed as exc:
                if exc.kind == "lost" or attempt:
                    raise
                continue
            reading = out.reading
            assert reading is not None
            if out.spec.same(reading.value, value) or last is not None and last.value == reading.value:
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
            self._between()
            with self._lock:
                self._check_allowed_locked(s, decided)
            try:
                return self._exchange(self._board.run, action, wanted)
            except ExchangeFailed as exc:
                raise exc if exc.kind == "refused" else _uncertain(exc) from exc
        return self._worker.call(work)

    def all_safe(self, session: str) -> list[SafeStateResult]:
        """Every output to its safe value, without a lock. Anybody may; another program then loses control."""
        s = self._session(session)

        def work() -> list[SafeStateResult]:
            with self._lock:
                if self._controller not in (None, s):
                    self._end_control_locked(f"{s.name} made everything safe at {hms(time.time())}")
            return self._make_safe(self._outs.values())
        with self._saved_afterwards():
            return self._worker.call(work)

    def check_timer(self, session: str, seconds: float) -> dict[str, Reading]:
        """Say nothing at all to the board for so long, and then what every channel reads: has its firmware gone safe by
        itself? Everything is made safe afterwards. A Safe State cuts it short."""
        s, decided = self._may_change(session, None)

        def work() -> dict[str, Reading]:
            self._take_control(s, decided)
            self._between()
            self._silence = True
            try:
                self._pause(seconds)
            finally:
                with self._lock:                # no sign of life before the outputs have been read
                    self._silence, self._alive_at = False, self._clock()
                    self._contact.answered()
            try:
                self._look_at_everything()
                with self._lock:
                    return {name: self._reading(name) for name in (*self._outs, *self.profile.inputs)}
            finally:
                self._make_safe(self._outs.values())
        with self._saved_afterwards():
            return self._worker.call(work)

    # ---- Safe State --------------------------------------------------------------------------------------------
    def safe_state(self, by: str, *, power_off: Callable[[], bool] | None = None) -> IoStop:
        """Everything to its safe value, ahead of whatever else is going on, and locked until `rearm`. `power_off`:
        outputs marked `after_power` wait until it is true, 2 s at most. Without contact it says so at once, and is done
        as soon as the board answers."""
        with self._lock:
            self._check_open()
            at = time.time()
            self._revision += 1
            self._latch = {"revision": self._revision, "by": by, "at": at}
            stop = IoStop(self._revision, (), by, at)
            self._check_contact_locked()
            self._end_control_locked(f"Safe State by {by} at {hms(at)}")
            for out in self._outs.values():
                out.owed = True
            self._safe_again_at, lost = _NEVER, self._contact.state == "lost"
            if lost:
                self._contact.try_now()
        done = None
        if lost:
            self._worker.due_now()
        else:
            done = self._worker.submit(lambda: self._make_safe(self._outs.values(), power_off=power_off), urgent=True)
        try:
            self._note.save(self._to_note)      # (meanwhile the board is being made safe)
        except OSError as exc:
            log.error("%s: the lock of a Safe State cannot be written to disk: %s", self.instrument_id, exc)
            stop = replace(stop, record_error=str(exc))
        with self._saved_afterwards():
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
            s = self._session(session)
            if revision != self._revision:
                raise StaleDecision(f"{self.profile.display_name}: there has been another Safe State since (number "
                                    f"{self._revision}, not {revision}): look again before you enable it")
            self._latch, self._changed_at, s.ended, self._why = None, self._clock(), "", ""
        with self._saved_afterwards():
            self._worker.due_now()

    def make_safe_and_close(self, why: str) -> list[SafeStateResult]:
        """The service stops, or the instrument is removed: also what programs have left on on purpose goes safe."""
        def work() -> list[SafeStateResult]:
            with self._lock:
                self._end_control_locked(why)
                if not self.away():
                    return []
            with contextlib.suppress(DsoError):
                self._connected()
            return self._make_safe(self._outs.values())
        try:
            with self._saved_afterwards():
                return self._worker.call(work, urgent=True)
        finally:
            self.close()

    def close(self) -> None:
        """Without making anything safe. Returns soon, also if the board does not answer."""
        with self._lock:
            self._worker.closing, link = True, self._link
        if link is not None:
            link.give_up()
        self._worker.close()
        self._disconnect()
        self._errors.over()

    # ---- who may -----------------------------------------------------------------------------------------------
    def _check_open(self) -> None:
        if self._worker.closing:
            raise self._worker.closed_error()

    def _session(self, session: str) -> Session:
        with self._lock:
            self._check_open()
            s = self._sessions.get(session)
            if s is None or s.over:
                raise DsoError(f"{self.instrument_id}: this program's connection to the board has ended")
            return s

    def _may_change(self, session: str, decided_at: float | None) -> tuple[Session, float]:
        """Refuses at once what is not allowed anyway. (It is looked at again when its turn comes.)"""
        decided = self._clock() if decided_at is None else decided_at
        with self._lock:
            s = self._session(session)
            self._check_allowed_locked(s, decided)
        return s, decided

    def _check_allowed_locked(self, s: Session, decided: float) -> None:
        """May this program change something, by a decision made then?"""
        self._session(s.id)
        self._check_contact_locked()
        name, c = self.profile.display_name, self._controller
        if self._latch is not None:
            raise SafeStateLatched(f"{name}: locked by the Safe State of {self._latch['by']} at "
                                   f"{hms(self._latch['at'])}. Nothing is changed until the board is enabled again "
                                   "(rearm).", revision=self._revision)
        if s.ended:
            raise ControlEnded(f"{name}: this program is no longer in control: {s.ended}. Open the board again to go on.")
        if c is not None and c is not s:
            raise ControlDenied(f"{name} is controlled by {c.name}{f' (process {c.pid})' if c.pid else ''}. Others can "
                                "read it and make it safe.")
        if decided < self._changed_at:
            raise StaleDecision(f"{name}: this was decided before a Safe State or a change of control: look again")

    def _take_control(self, s: Session, decided: float) -> None:
        """This program is, or now gets, in control of a board that is in order."""
        with self._lock:
            self._check_allowed_locked(s, decided)
        self._get_ready()
        with self._lock:
            self._check_allowed_locked(s, decided)
            new, self._controller = self._controller is not s, s
            if new:
                self._why = ""
            outs = [o for o in self._outs.values() if o.owed or not self._looked_after]
        failed = [r for r in self._make_safe(outs) if r.outcome == "failed"] if outs else []
        if not self._outs:
            self._looked_after = True
        if failed:
            with self._lock:
                if new and self._controller is s:
                    self._controller = None
            raise SafeStateError(f"{self.profile.display_name} has to be safe before anything is changed, but " +
                                 "; ".join(f"{r.channel} {r.detail}" for r in failed), failed)

    def _end_control_locked(self, why: str) -> None:
        self._changed_at = self._clock()
        if self._controller is not None:
            self._controller.ended, self._controller = why, None
            self._why = f"{why[0].upper()}{why[1:]}."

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
        self._making_safe += 1
        try:
            if self._contact.state == "lost":
                raise ExchangeFailed("it is sent as soon as the board answers", kind="lost")
            self._connected()
            todo = outs
            if power_off is not None and not _is_true(power_off):
                self._send_safe([o for o in outs if o.spec.when == "now"], automatic)
                self._pause(_POWER_OFF_WITHIN_S, until=lambda: self._worker.urgent or _is_true(power_off))
                todo = [o for o in outs if o.spec.when != "now"]
            if everything and self.profile.safe is not None:
                self._make_go_safe(todo, self._board.make_safe)
                self._confirm(outs)
                todo = [o for o in outs if o.owed]
            for _attempt in range(2):
                if self._send_safe(todo, automatic):
                    self._confirm([o for o in outs if o.owed])
                todo = [o for o in outs if o.owed]
            if everything and not todo:
                self._looked_after = True
        except DsoError as exc:                         # contact is gone, or it is being closed
            why = f"no contact with the board ({getattr(exc, 'why', exc)})"
        finally:
            self._making_safe -= 1
        with self._lock:
            return [out.result(why) for out in outs]

    def _send_safe(self, outs: Iterable[OutputState], automatic: bool) -> bool:
        """Send each its safe value; False if there was nothing to send."""
        sent = False
        for out in outs:
            if automatic:
                if not out.may_send_again(self._clock()):
                    continue
                out.resent.append(self._clock())
            self._make_go_safe([out], self._board.set, out.name, out.spec.safe)
            sent = True
        return sent

    def _make_go_safe(self, outs: list[OutputState], what: Callable[..., Any], *args: Any) -> None:
        """One command that sets these to their safe values."""
        self._between()
        failure = self._send(outs, what, *args)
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
        """Read them until each has said the same twice in a row; those that are safe are done."""
        self._pause(max((o.spec.settle_ms for o in outs), default=0) / 1000)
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
        with self._lock:
            for out in outs:
                if out.safe_streak <= -2 and out.accepted:
                    self._does_not_stay(out)
                out.settle()

    def _does_not_stay(self, out: OutputState) -> None:
        out.trouble = f"does not stay at {out.safe}: it reads {out.says()}"
        self._errors.add(out.name, f"{out.name} = {out.safe}", f"{out.name} {out.trouble}")

    def _make_owed_safe(self) -> None:
        now = self._clock()
        if now >= self._safe_again_at:
            self._make_safe([o for o in self._outs.values() if o.owed and o.may_send_again(now)], automatic=True)
            self._safe_again_at = self._clock() + 1.0

    def _upset(self, why: str) -> None:
        """Something is not as it was set, and nobody knows what else is not: start again from safe."""
        self._errors.add("", "", why)
        with self._lock:
            self._end_control_locked(f"{why}, so everything was made safe at {hms(time.time())}")
        self._make_safe(self._outs.values(), automatic=True)

    # ---- looking -----------------------------------------------------------------------------------------------
    @property
    def _board(self) -> BoardLink:
        assert self._link is not None
        return self._link

    def _ask_for(self, names: Collection[str]) -> None:
        """Ask the board for these channels, or wait until it has printed one of them."""
        for index, polled in enumerate(self._board.polls):
            if any(name in polled for name in names):
                self._between()
                self._poll(index)
        until = self._clock() + self.profile.settings.stale_s
        while any(name in self._board.printed for name in names):
            self._between()
            heard = self._listen(min(0.1, max(0.0, until - self._clock())))
            if any(name in heard for name in names) or self._clock() >= until:
                break

    def _poll(self, index: int) -> None:
        try:
            self._take(self._exchange(self._board.poll, index))
        except ExchangeFailed:
            with self._lock:
                for name in self._board.polls[index]:
                    if name in self._outs and self._outs[name].unread_since is None:
                        self._outs[name].unread_since = self._clock()
            raise

    def _listen(self, seconds: float) -> dict[str, Reading]:
        heard = self._exchange(self._board.listen, seconds, contact=not self._board.polls)
        if heard:
            with self._lock:
                self._contact.answered()
            self._take(heard)
        return heard

    def _look_at_everything(self) -> None:
        """Every read once. One that fails does not stop the others."""
        self._next_poll = self._clock() + self.profile.settings.poll_s
        for index in range(len(self._board.polls)):
            self._between()
            try:
                self._poll(index)
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
                self._next_poll = min(self._next_poll, self._clock() + self._contact.timeout / 4)
        if self._board.printed:
            self._between()
            self._listen(0.0)

    def _take(self, readings: Mapping[str, Reading]) -> None:
        with self._lock:
            for name, reading in readings.items():
                if name in self._outs:
                    self._outs[name].heard(reading)
                else:
                    self._inputs[name] = reading

    def _compare(self) -> None:
        """Is every output still as it was set? One reply may be wrong, two in a row are not."""
        for out in self._outs.values() if self._looked_after else ():
            if not out.spec.readback or out.owed:
                continue
            if out.differs == 1:
                self._next_poll = self._clock()
            elif out.differs and not out.held:                  # it was safe, and is not any more
                with self._lock:
                    out.owed, out.held, self._safe_again_at = True, True, _NEVER
                    self._does_not_stay(out)
            elif out.differs:
                return self._upset(f"{out.name} reads {out.says()} although it was set to {out.with_unit(out.expected)}")
            elif out.held and out.unread_since is not None and self._clock() - out.unread_since >= self._contact.timeout:
                return self._upset(f"{out.name} cannot be read any more")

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
            self._board.open()
        except Exception as exc:
            with self._lock:
                self._check_contact_locked()
                self._contact.failed(started, self._needed_locked())
            why = getattr(exc, "why", None) or str(exc) or type(exc).__name__
            if not self._worker.closing:
                self._errors.add("", "connect", why, sent=getattr(exc, "sent", ""), received=getattr(exc, "received", ""))
            raise ExchangeFailed(why, kind="lost", wanted="connect") from exc
        with self._lock:
            self._check_contact_locked()                # it may have taken too long
            self._contact.opened()
            self._next_poll = self._alive_at = self._safe_again_at = _NEVER
        self._errors.over()

    def _get_ready(self) -> None:
        """Connected, and in order: after an interruption everything is still as it was set, or has been made safe."""
        with self._lock:
            self._check_contact_locked()
        if not self._contact.open:
            self._connected()
            for _ in range(2 if self._looked_after else 0):
                self._look_at_everything()
                self._compare()
                if not any(o.differs for o in self._outs.values()):
                    break
        if any(o.owed for o in self._outs.values()):
            self._make_owed_safe()

    def _disconnect(self) -> None:
        self._contact.up = False
        if self._link is not None:
            with contextlib.suppress(Exception):
                self._link.close()

    def _needed_locked(self) -> bool:
        return bool(self._sessions) or self.away()

    def _check_contact_locked(self) -> None:
        """No answer for `timeout_s`: contact is lost, whoever notices it first."""
        if self._silence or not self._contact.overdue():
            return
        if self._contact.up and not self._board.polls and not (self._signals and self._looked_after):
            self._contact.answered()                    # it is never asked anything by itself: nobody can tell
            return
        if any(o.held for o in self._outs.values()):
            for out in self._outs.values():
                out.owed = True
        at = hms(self._time_of_day(self._contact.last_good or 0.0))
        self._end_control_locked(f"contact with the board was lost at {at}")
        self._forget_the_board_locked()
        self._contact.lose(self._needed_locked())

    def _forget_the_board_locked(self) -> None:
        self._looked_after = False
        for out in self._outs.values():
            out.forget_reading()

    def _between(self) -> None:
        """Before each exchange: a Safe State comes first, then contact, then the sign of life."""
        self._check_open()
        if self._worker.urgent and not self._making_safe:
            raise Interrupted(f"{self.profile.display_name}: cut short, a Safe State came first")
        with self._lock:
            self._check_contact_locked()
        if not self._contact.open:
            raise ExchangeFailed("no contact with the board", kind="lost")
        if not self._silence and self._clock() >= self._next_sign_of_life():
            self._sign_of_life()

    def _next_sign_of_life(self) -> float:
        """Four times in `timeout_s` what the timer of its firmware waits for, but not before the board is looked after: it
        would start that timer on a board somebody only looks at. Without one, often enough to notice lost contact."""
        if self._signals and self._looked_after:
            return self._alive_at + self._contact.timeout / 4 - 1e-6
        if not self._board.polls or self._contact.last_good is None:
            return float("inf")
        return self._contact.last_good + self._contact.timeout / (4 if self.profile.keepalive == "any" else 2) - 1e-6

    def _sign_of_life(self) -> None:
        try:
            if self._signals and self._looked_after:
                self._alive_at = self._clock()
                self._exchange(self._board.keepalive, round(self._contact.timeout * 1000))
            else:
                self._poll(0)
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                raise

    def _exchange(self, what: Callable[..., Any], *args: Any, contact: bool = True) -> Any:
        """One exchange with the board. `contact`: if it does not fail, the board is there."""
        try:
            result = what(*args)
        except ExchangeFailed as exc:
            self._errors.add(exc.channel, exc.wanted, exc.why, sent=exc.sent, received=exc.received)
            with self._lock:
                if exc.kind == "refused":
                    self._contact.answered()
                elif exc.kind == "lost":
                    self._contact.broke()
            raise
        if contact:
            with self._lock:
                self._contact.answered()
        return result

    def _pause(self, seconds: float, *, until: Callable[[], bool] = lambda: False) -> None:
        """Wait, with the signs of life going on. A Safe State cuts it short."""
        end = self._clock() + seconds
        while (left := end - self._clock()) > 1e-9 and not until():
            self._between()
            self._worker.wait(min(left, 0.05))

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
                return max(0.0, self._contact.next_try - self._clock()) if needed else 3600.0
            due = [self._next_poll, self._next_sign_of_life()]
            if any(o.owed for o in self._outs.values()):
                due.append(self._safe_again_at)
            return max(0.0, min(due) - self._clock())

    def _do_what_is_due(self) -> None:
        self._save_what_is_not()
        with self._lock:
            self._check_contact_locked()
            if not self._needed_locked() and (self._contact.last_good is None or
                                              self._clock() - self._unused_since >= _UNUSED_S):
                self._contact.closed()
                self._forget_the_board_locked()
            wanted = self._needed_locked() or self._contact.last_good is not None
        if self._contact.up and not self._contact.open:
            self._disconnect()
        if not wanted or not self._contact.up and self._clock() < self._contact.next_try:
            return
        self._get_ready()
        self._between()
        if self._clock() >= self._next_poll - 1e-6:
            self._look_at_everything()
            self._compare()
            if any(o.owed for o in self._outs.values()):
                self._make_owed_safe()

    # ---- the note on disk --------------------------------------------------------------------------------------
    def _to_note(self) -> tuple[set[str], dict | None]:
        with self._lock:
            held = {o.name for o in self._outs.values() if o.held} | {n for n, count in self._about_to.items() if count}
            return held or {o.name for o in self._outs.values() if o.owed}, self._latch

    @contextlib.contextmanager
    def _saved_afterwards(self) -> Any:
        """What has changed in here is on disk afterwards. (That it is not only means more care after a restart.)"""
        try:
            yield
        finally:
            try:
                self._note.save(self._to_note)
            except OSError as exc:
                log.warning("%s: the note about its outputs cannot be written: %s", self.instrument_id, exc)

    def _save_what_is_not(self) -> None:
        """What has changed by itself, or could not be written before. Never while somebody else waits for the disk."""
        if self._clock() >= self._save_again_at and not self._note.busy and self._note.is_new(*self._to_note()):
            self._save_again_at = self._clock() + 10.0
            with self._saved_afterwards():
                pass

    def _time_of_day(self, at: float) -> float:
        return time.time() - (self._clock() - at)


def _is_true(power_off: Callable[[], bool]) -> bool:
    try:
        return bool(power_off())
    except Exception:                                   # never a reason not to make something safe
        log.exception("whether the power is off cannot be told")
        return False


def _uncertain(exc: ExchangeFailed) -> UncertainExecution:
    return UncertainExecution(f"{exc}. It may have been done all the same; it is not sent again.")
