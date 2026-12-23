"""What is kept about a board: its errors, and the note on disk for a restarted service."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import replace

from .types import ErrorEntry

log = logging.getLogger(__name__)

_KEPT = 100
_SAME_WITHIN_S = 60.0           # the same error again within this time is counted, not written again


def hms(at: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(at))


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

    def __init__(self, write: Callable[[list[dict], dict | None], None] | None, inherited: dict | None) -> None:
        self._write = write
        self.records: list[dict] = list((inherited or {}).get("records") or [])
        self.latch: dict | None = (inherited or {}).get("latch") or None
        self._disk = threading.Lock()

    @property
    def outputs(self) -> set[str]:
        return {name for record in self.records for name in record.get("outputs", ())}

    @property
    def busy(self) -> bool:
        return self._disk.locked()

    def is_new(self, away: Iterable[str], latch: dict | None) -> bool:
        return self._records(away) != self.records or latch != self.latch

    def _records(self, away: Iterable[str]) -> list[dict]:
        away = set(away)
        if not away:
            return []
        if self.records and away <= self.outputs:
            return self.records
        return [{"away": True, "since": self.records[0]["since"] if self.records else time.time(),
                 "outputs": sorted(away | self.outputs)}]

    def save(self, state: Callable[[], tuple[Iterable[str], dict | None]]) -> None:
        """`state()` says which outputs may be away and what the lock is, at the moment it is written. May raise
        `OSError`: then the disk still says what it said."""
        with self._disk:
            away, latch = state()
            records = self._records(away)
            if (records, latch) == (self.records, self.latch):
                return
            if self._write is not None:
                self._write(records, latch)
            self.records, self.latch = records, latch
