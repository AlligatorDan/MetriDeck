"""Who holds the shared scope: lock, waiting queue, priorities and permanent revoke.

Pure threading logic (no sockets, no USB). A socket server calls it from one thread per client
connection. Grant order: waiting ``client``s FIFO, then waiting ``gui``s FIFO.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Literal

from ..errors import DsoError, Preempted, ScopeBusy

log = logging.getLogger("hantek_dso2000.service")


@dataclass(eq=False)
class ClientInfo:
    id: int
    name: str
    pid: int
    kind: Literal["client", "gui"]
    share: bool = False
    resource: str | None = None
    restore_depth: bool = False    # its bye asked for the lock's depth to be restored (an unfinished capture)

    @property
    def lifetime(self) -> bool:
        return self.kind == "client" and not self.share

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "pid": self.pid, "kind": self.kind, "share": self.share}


class _Waiter:
    __slots__ = ("client", "granted", "cancelled", "reason")

    def __init__(self, client: ClientInfo):
        self.client = client
        self.granted = False
        self.cancelled = False
        self.reason = "connection closed"   # why the waiter was cancelled


def _no_cleanup(client: ClientInfo, abnormal: bool) -> None:
    return None


class Broker:
    def __init__(
        self,
        cleanup: Callable[[ClientInfo, bool], None] = _no_cleanup,
        on_change: Callable[[], None] | None = None,
    ):
        self._cleanup = cleanup
        self._on_change = on_change
        self._cond = threading.Condition()
        self._holder: ClientInfo | None = None
        self._depth = 0
        self._since: float | None = None
        self._queue: list[_Waiter] = []
        self._revoked: dict[ClientInfo, dict] = {}
        self._handover = False  # cleanup of the previous holder is running; nobody may be granted
        self._closed = False    # the service is stopping: nobody may be granted any more

    # ---- read-only views -------------------------------------------------
    @property
    def holder(self) -> ClientInfo | None:
        with self._cond:
            return self._holder

    @property
    def since(self) -> float | None:
        with self._cond:
            return self._since

    @property
    def waiting(self) -> list[ClientInfo]:
        with self._cond:
            return [w.client for w in self._grant_order()]

    # ---- internals (call with the lock held) ----------------------------
    def _grant_order(self) -> list[_Waiter]:
        live = [w for w in self._queue if not w.cancelled]
        return [w for w in live if w.client.kind != "gui"] + [w for w in live if w.client.kind == "gui"]

    def _grant(self, client: ClientInfo) -> None:
        self._holder = client
        self._depth = 1
        self._since = time.time()

    def _raise_if_revoked(self, c: ClientInfo) -> None:
        by = self._revoked.get(c)
        if by is not None:
            raise Preempted(f"pre-empted by {by['name']} (PID {by['pid']})", by=by)

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:  # noqa: BLE001
                log.exception("on_change callback failed")

    def _end_lock_locked(self) -> ClientInfo:
        """Mark the scope as in handover; returns the previous holder. Lock held."""
        prev = self._holder
        self._holder = None
        self._depth = 0
        self._since = None
        self._handover = True
        return prev

    def _finish_handover(self, prev: ClientInfo, abnormal: bool, to: ClientInfo | None = None) -> None:
        """Run cleanup outside the lock, then grant `to` (an override) or the next waiter. Lock NOT held."""
        try:
            self._cleanup(prev, abnormal)
        except Exception:  # noqa: BLE001
            log.exception("cleanup after %s (PID %s) failed", prev.name, prev.pid)
        with self._cond:
            self._handover = False
            if not self._closed:
                # while the service is stopping nobody is granted the scope any more
                order = self._grant_order()
                if to is not None:
                    for w in list(self._queue):
                        if w.client is to:               # the overrider was queued itself: it is served now
                            self._queue.remove(w)
                            w.granted = True
                    self._grant(to)
                elif order:
                    nxt = order[0]
                    self._queue.remove(nxt)
                    nxt.granted = True
                    self._grant(nxt.client)
            self._cond.notify_all()
        self._changed()

    # ---- public API -----------------------------------------------------
    def acquire(
        self,
        c: ClientInfo,
        wait_s: float | None = None,
        on_wait: Callable[[ClientInfo | None], None] | None = None,
    ) -> None:
        """Take the scope (re-entrant). When the client has to queue, `on_wait(holder)` is called once,
        with None when it queued during a handover."""
        deadline = None if wait_s is None else time.monotonic() + wait_s
        with self._cond:
            self._raise_if_revoked(c)
            if self._closed:
                raise DsoError("the scope service is stopping")
            if self._holder is c:
                self._depth += 1
                return
            if self._holder is None and not self._handover and not self._queue:
                self._grant(c)
                granted_now = True
            else:
                granted_now = False
                waiter = _Waiter(c)
                self._queue.append(waiter)
                holder_snapshot = self._holder
        if granted_now:
            self._changed()
            return

        self._changed()
        if on_wait is not None:
            try:
                on_wait(holder_snapshot)
            except Exception:  # noqa: BLE001
                log.exception("on_wait callback failed")

        with self._cond:
            while not waiter.granted:
                if waiter.cancelled:
                    raise DsoError(waiter.reason)
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    holder = self._holder
                    self._queue.remove(waiter)
                    waiter.cancelled = True
                    break
                self._cond.wait(remaining)
            else:
                return
        # timed out
        self._changed()
        if holder is not None:
            raise ScopeBusy(f"scope busy: held by {holder.name} (PID {holder.pid})", holder=holder.public())
        raise ScopeBusy("scope busy", holder=None)

    def release(self, c: ClientInfo) -> None:
        with self._cond:
            if self._holder is not c:
                return
            self._depth -= 1
            if self._depth > 0:
                return
            prev = self._end_lock_locked()
        self._finish_handover(prev, False)

    def drop(self, c: ClientInfo) -> None:
        prev = None
        with self._cond:
            for w in list(self._queue):
                if w.client is c:
                    w.cancelled = True
                    self._queue.remove(w)
            if self._holder is c:
                prev = self._end_lock_locked()
            self._revoked.pop(c, None)      # the pre-emption record dies with the client
            self._cond.notify_all()
        if prev is not None:
            self._finish_handover(prev, True)
        else:
            self._changed()

    def close(self) -> None:
        """Cancel every waiter and refuse further grants (the service is stopping).

        The waiters wake up with an error instead of waiting for a scope that will never be handed over."""
        with self._cond:
            self._closed = True
            for w in self._queue:
                w.cancelled = True
                w.reason = "the scope service is stopping"
            self._queue.clear()
            self._cond.notify_all()
        self._changed()

    def revoke(self, by: ClientInfo) -> ClientInfo | None:
        """End the holder's lock for good and hand the scope to `by` (ahead of the queue) after its cleanup."""
        with self._cond:
            if self._holder is None:
                return None
            prev = self._end_lock_locked()
            self._revoked[prev] = by.public()
        self._finish_handover(prev, True, to=by)
        return prev

    def check(self, c: ClientInfo) -> None:
        with self._cond:
            self._raise_if_revoked(c)
