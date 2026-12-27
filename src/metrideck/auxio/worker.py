"""One thread that does one thing after the other: urgent work first, and in between what is due."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from ..errors import DsoError
from .contact import steady

log = logging.getLogger(__name__)


class Worker:
    """`due()` does the periodic work and says in how many seconds there is more. With `start=False` there is no thread:
    everything is done by whoever asks for it, and `due` is up to the caller."""

    def __init__(self, name: str, due: Callable[[], float], *, clock: Callable[[], float] = steady,
                 sleep: Callable[[float], None] = time.sleep, start: bool = True) -> None:
        self.name = name
        self._due, self._clock, self._sleep = due, clock, sleep
        self._cond = threading.Condition()
        self._alone = threading.RLock()                 # without a thread: one caller at a time
        self._urgent: deque[tuple[Callable[[], Any], Future]] = deque()
        self._others: deque[tuple[Callable[[], Any], Future]] = deque()
        self._due_at = float("-inf")
        self.closing = self._on_urgent = False
        self._thread = threading.Thread(target=self._run, name=f"io-{name}", daemon=True) if start else None

    def begin(self) -> None:
        """Once whatever `due` uses is there."""
        if self._thread is not None:
            self._thread.start()

    @property
    def urgent(self) -> bool:
        """Something urgent is waiting for work that is not urgent itself."""
        return bool(self._urgent) and not self._on_urgent

    def closed_error(self) -> DsoError:
        return DsoError(f"{self.name}: the connection to this board was closed")

    def submit(self, work: Callable[[], Any], *, urgent: bool = False) -> Future:
        done: Future = Future()
        if self._thread is None or self._thread is threading.current_thread():
            with self._alone:
                if self.closing:
                    raise self.closed_error()
                _carry_out(work, done)
            return done
        with self._cond:
            if self.closing:
                raise self.closed_error()
            (self._urgent if urgent else self._others).append((work, done))
            self._cond.notify_all()
        return done

    def call(self, work: Callable[[], Any], *, urgent: bool = False) -> Any:
        return self.submit(work, urgent=urgent).result()

    def due_now(self) -> None:
        """Do the periodic work now, not only when it is due."""
        with self._cond:
            self._due_at = float("-inf")
            self._cond.notify_all()

    def wait(self, seconds: float) -> None:
        """For work under way: let time pass. What comes in meanwhile ends the wait early."""
        if self._thread is None:
            self._sleep(seconds)
        else:
            with self._cond:
                if not self.closing:
                    self._cond.wait(seconds)

    def close(self, timeout: float = 5.0) -> None:
        """No more work; what is still waiting fails. The caller sees to it that work under way ends soon."""
        with self._cond:
            self.closing = True
            self._cond.notify_all()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not (self.closing or self._urgent or self._others) and (left := self._due_at - self._clock()) > 0:
                    self._cond.wait(min(left, 3600.0))
                if self.closing:
                    waiting = [done for _work, done in (*self._urgent, *self._others)]
                    break
                self._on_urgent = bool(self._urgent)
                waiting_first = self._urgent or self._others
                job = waiting_first.popleft() if waiting_first else None
                self._due_at = float("inf")
            if job is not None:
                _carry_out(*job)
                self._on_urgent = False
            try:
                after = self._due()
            except Exception:
                log.exception("%s: the periodic work failed", self.name)
                after = 1.0
            with self._cond:
                self._due_at = min(self._due_at, self._clock() + after)
        for done in waiting:
            done.set_exception(self.closed_error())


def is_true(condition: Callable[[], bool]) -> bool:
    """What somebody else can tell. That it fails is never a reason not to make something safe."""
    try:
        return bool(condition())
    except Exception:
        log.exception("whether the power is off cannot be told")
        return False


def pass_on(to: Future, done: Future) -> None:
    """What has become of one is what becomes of the other."""
    if (error := done.exception()) is not None:
        to.set_exception(error)
    else:
        to.set_result(done.result())


def _carry_out(work: Callable[[], Any], done: Future) -> None:
    try:
        done.set_result(work())
    except BaseException as exc:
        done.set_exception(exc)
