"""What MetriDeck and a board have said to each other, kept for whoever wants to look at it later."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Literal

Cause = Literal["connect", "routine", "command", "typed"]

_LONGEST = 1000                 # characters of one message, and of what it is for


@dataclass(frozen=True)
class Message:
    """`way`: `>` was sent, `<` was understood, `?` fits nothing in the file, `!` is a failure in plain words. `cause`:
    MetriDeck was connecting, looks after the board by itself (`routine`), does what a program or a person wants
    (`command`), or a person has typed it. `about`: what it is for, such as `fan = 40`. `at`: the time of day."""

    number: int
    at: float
    way: str
    text: str
    cause: Cause
    about: str = ""


class Messages:
    """The last ones, numbered from 1. Safe for threads."""

    def __init__(self, keep: int = 2000) -> None:
        self._kept: deque[Message] = deque(maxlen=keep)
        self._last = 0
        self._lock = threading.Lock()

    def add(self, way: str, text: str, cause: Cause, about: str = "") -> None:
        with self._lock:
            self._last += 1
            self._kept.append(Message(self._last, time.time(), way, _cut(text), cause, _cut(about)))

    def after(self, number: int, limit: int = 500) -> tuple[list[Message], int]:
        """Those after this number, the oldest first, and how many of them are no longer kept. A number that has not been
        reached yet is from before a restart of the service: then it begins with the first one."""
        with self._lock:
            if not 0 <= number <= self._last:
                number = 0
            first = self._last - len(self._kept) + 1        # (the number of the oldest that is kept)
            begins = max(number + 1, first)
            return [self._kept[n - first] for n in range(begins, min(self._last, begins + limit - 1) + 1)], begins - number - 1


def _cut(text: str) -> str:
    return text if len(text) <= _LONGEST else text[:_LONGEST] + "..."
