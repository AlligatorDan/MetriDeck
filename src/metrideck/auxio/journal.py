"""What is kept about a board: its errors, and the note on disk for a restarted service."""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace

from ..errors import DsoError
from .types import ErrorEntry

log = logging.getLogger(__name__)

_KEPT = 100
_SAME_WITHIN_S = 60.0           # the same error again within this time is counted, not written again
_WRITE_AGAIN_S = 10.0           # what could not be written is tried again so often
_DISK_S = 0.25                  # so long an OFF or a Safe State waits for the disk, once the board has been told


def hms(at: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(at))


def when(at: float) -> str:
    """The time, and the date if that was not today."""
    today = time.strftime("%Y-%m-%d") == time.strftime("%Y-%m-%d", time.localtime(at))
    return hms(at) if today else time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))


def about(e: ErrorEntry) -> str:
    return f"{e.wanted}: {e.why}" if e.wanted and e.wanted not in e.why else e.why


def in_full(e: ErrorEntry) -> str:
    """One line for one error."""
    what = about(e)
    parts = [when(e.last_at), what if e.channel in what else f"{e.channel}: {what}"]
    parts += [f"[sent: {e.sent}]"] if e.sent else []
    parts += [f"[received: {e.received}]"] if e.received else []
    parts += [f"{e.count} times since {when(e.at)}"] if e.count > 1 else []
    return "  ".join(parts)


class ErrorLog:
    """The last 100 errors. One that repeats is one entry with a count, and one line in the log when it begins and one
    when it is over."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.count = 0
        self._entries: deque[ErrorEntry] = deque(maxlen=_KEPT)
        self._repeating: set[tuple[str, str]] = set()
        self._lock = threading.Lock()

    def entries(self) -> list[ErrorEntry]:
        with self._lock:
            return list(self._entries)

    @property
    def last(self) -> ErrorEntry | None:
        with self._lock:
            return self._entries[-1] if self._entries else None

    def add(self, channel: str, wanted: str, why: str, *, sent: str = "", received: str = "") -> None:
        now = time.time()
        with self._lock:
            self.count += 1
            for old in list(self._entries)[-5:]:
                if (old.channel, old.why) == (channel, why) and now - old.last_at < _SAME_WITHIN_S:
                    self._entries.remove(old)
                    self._entries.append(replace(old, count=old.count + 1, last_at=now))
                    self._repeating.add((channel, why))
                    return
        self.over()
        with self._lock:
            self._entries.append(ErrorEntry(now, channel, wanted, sent, received, why, 1, now))
        about = f"{wanted}: " if wanted and wanted not in why else ""
        log.warning("%s: %s%s%s%s", self.name, about, why, f" [sent: {sent}]" if sent else "",
                    f" [received: {received}]" if received else "")

    def over(self) -> None:
        """What has been repeating has stopped: say how often it came."""
        with self._lock:
            ended = [e for e in self._entries if (e.channel, e.why) in self._repeating]
            self._repeating.clear()
        for e in ended:
            log.info("%s: %s, %d times since %s", self.name, e.why, e.count, hms(e.at))


class BoardNote:
    """On disk before the first output leaves its safe value: which outputs may be away from it, and the lock of a Safe
    State. It only grows until everything is safe again, so that most changes need no disk."""

    def __init__(self, name: str, state: Callable[[], tuple[Iterable[str], dict | None, bool]],
                 write: Callable[[list[dict], dict | None], None] | None, inherited: dict | None,
                 clock: Callable[[], float], *, threads: bool = True) -> None:
        """`state()`: which outputs may be away, what the lock is, and whether they are away because of what somebody has typed
        while the port was lent (`by_hand`), right now. `inherited`: what is on disk already.
        `threads`: False if nothing may go on beside the caller."""
        self._name, self._state, self._write, self._clock, self._threads = name, state, write, clock, threads
        self.records: list[dict] = list((inherited or {}).get("records") or [])
        self.latch: dict | None = (inherited or {}).get("latch") or None
        self._disk, self._lock = threading.Lock(), threading.Lock()
        self._again_at = float("-inf")
        self._about_to: Counter[str] = Counter()

    @property
    def outputs(self) -> set[str]:
        return {name for record in self.records for name in record.get("outputs", ())}

    @property
    def by_hand(self) -> bool:
        return any(record.get("by_hand") for record in self.records)

    def _records(self, away: Iterable[str], by_hand: bool) -> list[dict]:
        away = set(away)
        if not away:
            return []
        if self.records and away <= self.outputs and by_hand == self.by_hand:
            return self.records
        return [{"away": True, "since": self.records[0]["since"] if self.records else time.time(),
                 "outputs": sorted(away | self.outputs), **({"by_hand": True} if by_hand else {})}]

    def save(self) -> None:
        """May raise `OSError`: then the disk still says what it said."""
        with self._disk:
            away, latch, by_hand = self._state()
            records = self._records(away, by_hand)
            if (records, latch) == (self.records, self.latch):
                return
            if self._write is not None:
                self._write(records, latch)
            self.records, self.latch = records, latch

    @property
    def about_to(self) -> set[str]:
        """The outputs that somebody is about to move away from their safe values: for `state()`."""
        with self._lock:
            return {name for name, count in self._about_to.items() if count}

    @contextlib.contextmanager
    def on_record(self, outputs: Iterable[str], or_else: str) -> Iterator[None]:
        """It is on disk that these may be away from their safe values, before anything in here can move them."""
        names = list(outputs)
        with self.saved_afterwards():
            with self._lock:
                self._about_to.update(names)
            try:
                try:
                    self.save()
                except OSError as exc:
                    raise DsoError(f"{or_else}: the note on what may be away from its safe value cannot be written to disk "
                                   f"({exc})") from exc
                yield
            finally:
                with self._lock:
                    self._about_to.subtract(names)

    @contextlib.contextmanager
    def saved_afterwards(self) -> Iterator[None]:
        """What has changed in here is on disk afterwards. (That it is not only means more care after a restart.)"""
        try:
            yield
        finally:
            self._save_or_say()

    @contextlib.contextmanager
    def saved_soon(self) -> Iterator[None]:
        """The same, for what makes something safe: whoever asked for that does not wait for a disk that hangs."""
        try:
            yield
        finally:
            self._within(self._save_or_say)

    def save_soon(self) -> None:
        """`save`, for a Safe State. `OSError`: it is not on disk, or not yet."""
        failed: list[OSError] = []

        def save() -> None:
            try:
                self.save()
            except OSError as exc:
                failed.append(exc)
        if not self._within(save):
            raise OSError("the disk does not answer; it is written as soon as it does")
        if failed:
            raise failed[0]

    def _within(self, work: Callable[[], None]) -> bool:
        """Do `work`, but wait for it no longer than `_DISK_S`. False: it is still at it."""
        if not self._threads:
            work()
            return True
        thread = threading.Thread(target=work, name=f"io-{self._name}-note", daemon=True)
        thread.start()
        thread.join(_DISK_S)
        return not thread.is_alive()

    def _save_or_say(self) -> None:
        try:
            self.save()
        except OSError as exc:
            log.warning("%s: the note about its outputs cannot be written: %s", self._name, exc)

    def catch_up(self) -> None:
        """What has changed by itself, or could not be written before. Whoever calls this never waits for the disk."""
        if self._clock() < self._again_at or self._disk.locked():
            return
        away, latch, by_hand = self._state()
        if (self._records(away, by_hand), latch) != (self.records, self.latch):
            self._again_at = self._clock() + _WRITE_AGAIN_S
            if self._threads:
                threading.Thread(target=self._save_or_say, name=f"io-{self._name}-note", daemon=True).start()
            else:
                self._save_or_say()

    def close(self) -> None:
        """Nothing is written any more: the board may have another controller by now."""
        with self._disk:
            self._write = None
