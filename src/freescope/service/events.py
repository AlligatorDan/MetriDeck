"""Event subscriptions: one-way streams of service events, each with its own queue and sender thread.

Publishing never blocks on a subscriber's socket: events go into a bounded queue and a sender thread
writes them. A subscriber that fails or falls too far behind is dropped silently.
"""
from __future__ import annotations

import queue
import socket
import threading
from typing import Callable

from .protocol import send_msg

_MAX_QUEUE = 256


class Subscriber:
    def __init__(self, sock: socket.socket, client_id: int | None):
        self.sock = sock
        self.client_id = client_id
        self._q: queue.Queue = queue.Queue(maxsize=_MAX_QUEUE)
        self._closed = threading.Event()
        self._thread = threading.Thread(target=self._run, name="scope-service-events", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def put(self, event: dict) -> bool:
        if self._closed.is_set():
            return False
        try:
            self._q.put_nowait(event)
            return True
        except queue.Full:
            self.close()
            return False

    def _run(self) -> None:
        while True:
            event = self._q.get()
            if event is None or self._closed.is_set():
                return
            try:
                send_msg(self.sock, event)
            except (OSError, ValueError):
                self.close()
                return

    def close(self) -> None:
        self._closed.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class EventHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: list[Subscriber] = []
        self._closed = False

    def add(self, sub: Subscriber) -> bool:
        """False (and `sub` closed) when the hub is already shut down."""
        with self._lock:
            if not self._closed:
                self._subs.append(sub)
                return True
        sub.close()
        return False

    def remove(self, sub: Subscriber) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
        sub.close()

    def publish(self, event: dict, pick: Callable[[Subscriber], bool] = lambda s: True) -> bool:
        """Queue `event` for every subscriber `pick` accepts; True if any accepted it."""
        with self._lock:
            targets = [s for s in self._subs if pick(s)]
        delivered = False
        for s in targets:
            delivered = s.put(event) or delivered
        return delivered

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            subs, self._subs = self._subs, []
        for s in subs:
            s.close()
