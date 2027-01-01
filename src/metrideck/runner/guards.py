"""Guards: readings that are looked at during the whole run, and that make the bench safe when they are not good.

On a real bench each instrument has a thread of its own for this, so that no step and no slow instrument holds it up. In
simulated time, which passes only when the run waits, the run itself lets them look (`look_if_due`): so every run is alike.

What makes the bench safe is the Safe State that there is anyway. This only says when.

On a real bench one more thread looks at the time: a guard that has not been read for too long guards nothing, whether its
instrument is slow, its thread hangs, or the PC was asleep."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import asdict

from ..errors import DsoError
from ..records.run_record import GuardRecord, TripRecord, Value
from .check import CheckedGuard
from .opened import Got, OpenBench, Opened
from .steps import judged

log = logging.getLogger(__name__)

SENSOR_FAULT = "SENSOR_FAULT"               # a guard that reads nothing guards nothing
UNREAD_S = 10.0                             # so long a guard may go without a reading, or so many times its `every_s`
_TIMES_EVERY_S = 5
_LOOK_AT_THE_TIME_S = 0.5
_END_WAIT_S = 20.0                          # for a meter that is being asked just now
_SAME_TIME_S = 1e-9


class _Watch:
    """One guard, and what it has read."""

    def __init__(self, checked: CheckedGuard, bench: OpenBench) -> None:
        guard = checked.guard
        self.guard, self._bench = guard, bench
        self.unit = bench.opened[checked.reading.role]
        self.record = GuardRecord(str(guard.read), guard.trip, guard.limits.min, guard.limits.max,
                                  None if guard.limits.must_be is None else str(guard.limits.must_be), guard.limits.unit,
                                  guard.every_s, guard.readings)
        self.due = 0.0
        self.looking = threading.Lock()                     # (`Guards.look_at` is used beside the guard's own thread)
        self._in_a_row = 0                                  # so many readings that were not good
        self._read_at: float | None = None
        self._read_last = 0.0                               # on the run's clock

    def look(self, *, ask: bool = False) -> TripRecord | None:
        """`ask`: the instrument itself, not only what is known of it."""
        name = self.guard.read
        try:
            got = self._bench.read(name, lambda _s: None) if ask else self._bench.look(name)
            value = judged(str(name), got, self.guard.limits)
        except Exception as exc:  # noqa: BLE001 - whatever it is: what cannot be read guards nothing
            if not isinstance(exc, (DsoError, ValueError, OSError)):
                log.exception("the guard on %s failed", name)
            got = Got(None, lost=True)
            value = Value(str(name), None, why=str(exc) or type(exc).__name__, ok=False)
        if got.at is not None and got.at == self._read_at and value.value is not None:
            return None                                     # (the same reading once more: nothing new to count)
        self._read_at = got.at
        self._note(value)
        if value.ok:
            self._in_a_row = 0
            return None
        self._in_a_row += 1
        if not got.lost and self._in_a_row < self.guard.readings:
            return None
        return TripRecord(self.guard.trip if value.value is not None else SENSOR_FAULT, str(name), str(value), value.value,
                          value.unit)

    def begins(self, now: float) -> None:
        self._read_last, self.due = now, now + self.guard.every_s

    def was_read(self, now: float) -> None:
        self.record.longest_gap_s = round(max(self.record.longest_gap_s, now - self._read_last), 3)
        self._read_last = now

    def unread(self, now: float) -> TripRecord | None:
        """It has not been read for too long."""
        gap = now - self._read_last
        if gap <= max(UNREAD_S, _TIMES_EVERY_S * self.guard.every_s):
            return None
        return TripRecord(SENSOR_FAULT, str(self.guard.read), f"{self.guard.read} was not read for {gap:.0f} s")

    @property
    def in_doubt(self) -> bool:
        """The last reading was not good, and the next one decides."""
        return self._in_a_row > 0

    def _note(self, value: Value) -> None:
        now, record = value.value, self.record
        record.count += 1
        if now is None:
            return
        if record.first is None:
            record.first = now
        record.last, record.shown_in = now, value.unit
        if isinstance(now, float):
            record.lowest = now if record.lowest is None else min(record.lowest, now)
            record.highest = now if record.highest is None else max(record.highest, now)


class Guards:
    """`on_trip` is called in the thread that has seen it, and may be called more than once."""

    def __init__(self, guards: Iterable[CheckedGuard], bench: OpenBench, clock: Callable[[], float],
                 on_trip: Callable[[TripRecord], None], *, threads: bool) -> None:
        self._watches = [_Watch(guard, bench) for guard in guards]
        self._clock, self._on_trip = clock, on_trip
        self._with_threads = threads
        self._threads: list[threading.Thread] = []
        self._over = threading.Event()
        self._ended = False                                 # the run has gone on without a reading that hangs

    @property
    def records(self) -> list[GuardRecord]:
        return [watch.record for watch in self._watches]

    def to_json(self) -> list[dict]:
        return [asdict(record) for record in self.records]

    def first_look(self, sleep: Callable[[float], None]) -> None:
        """Before anything is switched. Raises `DsoError` if one of them would trip."""
        for watch in self._watches:
            while (trip := watch.look(ask=True)) is None and watch.in_doubt:
                sleep(watch.guard.every_s)                  # (once beyond its limit may be one wrong reply)
            if trip is not None:
                raise DsoError(f"the run does not start: a guard would end it at once. {trip.reason}: {trip.why}")

    def start(self) -> None:
        now = self._clock()
        for watch in self._watches:
            watch.begins(now)
        if self._with_threads and self._watches:
            for unit in dict.fromkeys(watch.unit for watch in self._watches):
                mine = [watch for watch in self._watches if watch.unit is unit]
                thread = threading.Thread(target=self._watch, args=(mine,), name=f"run-guard-{unit.bound.role.name}", daemon=True)
                self._threads.append(thread)
                thread.start()
            threading.Thread(target=self._look_at_the_time, name="run-guard-time", daemon=True).start()

    def _watch(self, mine: list[_Watch]) -> None:
        while not self._over.wait(max(0.0, min(watch.due for watch in mine) - self._clock())):
            self._look(mine)

    def _look_at_the_time(self) -> None:
        """Also of those whose own thread does not come back."""
        while not self._over.wait(_LOOK_AT_THE_TIME_S):
            now = self._clock()
            for watch in self._watches:
                if (trip := watch.unread(now)) is not None:
                    self._on_trip(trip)
                    return

    def _look(self, watches: list[_Watch]) -> None:
        for watch in watches:
            if watch.due <= self._clock() + _SAME_TIME_S:
                with watch.looking:
                    trip = watch.look()
                    now = self._clock()
                    if self._with_threads:          # (the PC was asleep, and this thread is the first to look again)
                        trip = trip or watch.unread(now)
                    watch.was_read(now)
                    watch.due = now + watch.guard.every_s
                if trip is not None and not self._ended:
                    self._on_trip(trip)

    def look_at(self, unit: Opened) -> None:
        """Something is wrong with this instrument: its guards do not wait until they are due."""
        mine = [watch for watch in self._watches if watch.unit is unit]
        for watch in mine:
            watch.due = self._clock()
        self._look(mine)

    # ---- in simulated time ------------------------------------------------------------------------------------
    def look_if_due(self) -> None:
        if not self._with_threads and not self._over.is_set():
            self._look(self._watches)

    def next_at(self) -> float:
        """When there is something to look at: until then time can pass in one go."""
        return float("inf") if self._with_threads or self._over.is_set() else min((w.due for w in self._watches), default=float("inf"))

    def stop(self) -> str:
        """No more readings. Not empty: what did not end."""
        self._over.set()
        for thread in self._threads:
            thread.join(_END_WAIT_S)
        self._ended = True
        late = [thread.name.removeprefix("run-guard-") for thread in self._threads if thread.is_alive()]
        return f"{', '.join(late)}: a reading for a guard did not end within {_END_WAIT_S:g} s" if late else ""


__all__ = ["SENSOR_FAULT", "Guards"]
