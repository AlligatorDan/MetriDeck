"""ScopeService: the loopback TCP server that owns the scope's USB connection.

One thread per client connection. Every USB operation and the broker's cleanup run under one USB
mutex; inside it each op re-checks that its client still holds the scope, because a drop or revoke
can end a lock while the old holder's op is still in flight.
"""
from __future__ import annotations

import itertools
import logging
import os
import secrets
import select
import socket
import threading
import time
from pathlib import Path
from typing import Callable

from ..errors import DsoError, ScopeNotFound, ScopeTimeout
from ..transport import Transport
from .broker import Broker, ClientInfo
from .endpoint import Endpoint, remove_endpoint, write_endpoint
from .events import EventHub, Subscriber
from .guard import TransferGuard
from .protocol import drain_payload, error_header, recv_header, recv_msg, recv_payload, send_msg

log = logging.getLogger("hantek_dso2000.service")

_OK = {"ok": True}


class _Closed(Exception):
    """End this connection (after the reply already sent)."""


class _Conn:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.client: ClientInfo | None = None
        self.timeout_ms = 3000
        self.wait_s: float | None = None
        self.activity: str | None = None
        self.implicit = False          # holds an implicit (per-op) lock
        self.explicit = 0              # outstanding explicit `acquire`s
        self.bye = False               # clean end requested: close after the reply
        self.stop_after = False        # stop the whole service once the reply has been sent
        self.release_after_reply = False   # end the lock once the reply is out (its cleanup may take minutes)
        self.send_lock = threading.Lock()
        self.activity_pub = float("-inf")   # when this client's activity last went out as an event
        self.prebuf = bytearray()      # bytes the close-watcher read while the client was queued

    def recv(self, n: int) -> bytes:
        """socket.recv, serving bytes the close-watcher buffered first (used by recv_msg)."""
        if self.prebuf:
            chunk = bytes(self.prebuf[:n])
            del self.prebuf[:n]
            return chunk
        return self.sock.recv(n)

    def send(self, header: dict, payload: bytes = b"") -> None:
        with self.send_lock:
            send_msg(self.sock, header, payload)


class ScopeService:
    def __init__(
        self,
        open_transport: Callable[[str | None, int], Transport],
        *,
        token: str | None = None,
        port: int = 0,
        idle_s: float | None = 600.0,
        endpoint_dir: Path | None = None,
        publish_endpoint: bool = True,
        hello_timeout_s: float = 10.0,
    ):
        self._open_transport = open_transport
        self.token = token if token is not None else secrets.token_hex(16)
        self._port = port
        self._idle_s = idle_s
        self._endpoint_dir = endpoint_dir
        self._publish = publish_endpoint
        self._hello_timeout_s = hello_timeout_s
        self.endpoint: Endpoint | None = None
        self._listeners: list[Callable[[], None]] = []   # called on every status change (any thread)

        self._state = threading.Lock()            # clients, idle timer, stopping
        self._usb_mutex = threading.RLock()       # all USB I/O and the broker cleanup
        self._broker = Broker(self._cleanup, self._changed)
        self._hub = EventHub()
        self._pub_lock = threading.Lock()         # snapshot + enqueue of status events stay in order
        self._conns: list[_Conn] = []
        self._pending: set[socket.socket] = set()   # connected, no successful hello yet
        self._threads: list[threading.Thread] = []
        self._ids = itertools.count(1)
        self._guard: TransferGuard | None = None
        self._usb = "closed"
        self._resource: str | None = None
        self._listener: socket.socket | None = None
        self._idle: threading.Timer | None = None
        self._stopping = False
        self._stopped = threading.Event()
        self._ops = {
            "hello": self._op_hello, "acquire": self._op_acquire, "release": self._op_release,
            "write": self._op_write, "write_raw": self._op_write_raw, "read_raw": self._op_read_raw,
            "query": self._op_query, "timeout": self._op_timeout, "status": self._op_status,
            "activity": self._op_activity, "bye": self._op_bye,
            "ask_release": self._op_ask_release, "override": self._op_override,
            "shutdown": self._op_shutdown,
        }

    # ---- lifecycle -------------------------------------------------------------------
    def start(self) -> Endpoint:
        lst = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lst.bind(("127.0.0.1", self._port))
        lst.listen(16)
        lst.settimeout(0.2)
        self._listener = lst
        self.endpoint = Endpoint(port=lst.getsockname()[1], token=self.token, pid=os.getpid())
        if self._publish:
            write_endpoint(self.endpoint, self._endpoint_dir)
        t = threading.Thread(target=self._accept_loop, name="scope-service-accept", daemon=True)
        t.start()
        with self._state:
            self._threads.append(t)
            self._arm_idle_locked()
        log.info("scope service listening on 127.0.0.1:%s", self.endpoint.port)
        return self.endpoint

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the service has stopped (or `timeout` s pass); True if it has stopped."""
        return self._stopped.wait(timeout)

    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    def stop(self) -> None:
        with self._state:
            if self._stopping:
                return
            self._stopping = True
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
            conns = list(self._conns)
            pending = list(self._pending)
            threads = list(self._threads)
        try:
            if self._listener is not None:
                try:
                    self._listener.close()
                except OSError:
                    pass
            # The queue is cancelled first: a queued client must not be handed the scope while the
            # service shuts down (it would open USB after _close_usb() and leak the handle).
            self._broker.close()
            for sock in pending:
                self._close_sock(sock)
            for conn in conns:
                self._close_sock(conn.sock)
            self._hub.close_all()
            for conn in conns:
                if conn.client is not None:
                    self._broker.drop(conn.client)
            me = threading.current_thread()
            for t in threads:
                if t is not me:
                    t.join(2.0)
            self._close_usb("closed")
            if self._publish and self.endpoint is not None:
                remove_endpoint(self._endpoint_dir, pid=self.endpoint.pid)
            log.info("scope service stopped")
        except Exception:  # noqa: BLE001
            log.exception("error while stopping the scope service")
        finally:
            self._stopped.set()

    def _arm_idle_locked(self) -> None:
        if self._idle_s is None:
            return
        if self._idle is not None:
            self._idle.cancel()
        timer = threading.Timer(self._idle_s, lambda: self._idle_fire(timer))
        timer.daemon = True
        self._idle = timer
        timer.start()

    def _idle_fire(self, timer: threading.Timer) -> None:
        """The idle timer fired: stop the service, unless a newer timer was armed in the meantime."""
        with self._state:
            if self._stopping or self._conns or self._idle is not timer:
                return
        log.info("no clients for %s s: stopping", self._idle_s)
        self.stop()

    @staticmethod
    def _close_sock(sock: socket.socket) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stopping:
            try:
                sock, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            sock.settimeout(None)
            t = threading.Thread(target=self._serve, args=(sock,), name="scope-service-conn", daemon=True)
            with self._state:
                if self._stopping:
                    self._close_sock(sock)
                    break
                self._threads = [x for x in self._threads if x.is_alive()]
                self._threads.append(t)
            t.start()

    def _pending_count(self) -> int:
        with self._state:
            return len(self._pending)

    # ---- status ----------------------------------------------------------------------
    def status(self) -> dict:
        holder = self._broker.holder
        since = self._broker.since
        waiting = self._broker.waiting
        with self._state:
            conns = [c for c in self._conns if c.client is not None]
        h = None
        if holder is not None:
            activity = next((c.activity for c in conns if c.client is holder), None)
            h = {**holder.public(), "since": since, "activity": activity}
        return {"usb": self._usb, "resource": self._resource, "holder": h,
                "waiting": [w.public() for w in waiting], "clients": [c.client.public() for c in conns]}

    def _changed(self) -> None:
        """Broker, USB or activity state changed: tell the subscribers (queued, never sent from here)."""
        with self._pub_lock:
            self._hub.publish({"event": "status", "status": self.status()})
        for fn in list(self._listeners):
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("change listener failed")

    def add_change_listener(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Call `fn()` (on whatever thread changed it) after every status change. Returns a remover."""
        self._listeners.append(fn)

        def remove() -> None:
            try:
                self._listeners.remove(fn)
            except ValueError:
                pass
        return remove

    # ---- broker cleanup --------------------------------------------------------------
    def _cleanup(self, c: ClientInfo, abnormal: bool) -> None:
        with self._state:
            for conn in self._conns:
                if conn.client is c:
                    conn.activity = None
                    conn.implicit = False
        with self._usb_mutex:
            g = self._guard
            if g is None:
                return
            restore = abnormal or c.restore_depth      # (a bye from a capture it couldn't finish asks for it)
            if g.unread_reply or g.pending_transfer:
                # never hand over a half-read reply or transfer; a clean end keeps a depth set on purpose
                actions = g.recover(restore_depth=restore)
            elif restore:
                actions = g.recover()
            else:
                g.reset()
                actions = []
            for action in actions:
                log.info("after %s (PID %s): %s", c.name, c.pid, action)

    # ---- connection ------------------------------------------------------------------
    def _serve(self, sock: socket.socket) -> None:
        conn = _Conn(sock)
        with self._state:
            if self._stopping:
                self._close_sock(sock)
                return
            self._pending.add(sock)
        try:
            sock.settimeout(self._hello_timeout_s)
            header, plen = recv_header(sock)
            op = header.get("op") if isinstance(header, dict) else None
            if op not in ("hello", "subscribe"):
                drain_payload(sock, plen)
                sock.settimeout(None)
                conn.send(error_header(DsoError("the first request must be hello")))
                return
            if not secrets.compare_digest(str(header.get("token", "")), self.token):
                # The token is checked before the payload is read: an unauthenticated local process must
                # not make the service allocate a buffer of the announced size.
                drain_payload(sock, plen)
                sock.settimeout(None)
                conn.send(error_header(DsoError("bad service token")))
                return
            payload = recv_payload(sock, plen)
            sock.settimeout(None)
            if op == "subscribe":
                self._serve_subscriber(conn, header)
                return
            try:
                conn.send(self._op_hello(conn, header, payload)[0])
            except _Closed:
                return
            except Exception as e:  # noqa: BLE001
                conn.send(error_header(e))
                return
            while True:
                header, payload = recv_msg(conn)
                if not isinstance(header, dict):
                    return
                op = header.get("op")
                # a malformed op (a JSON list, say) must not raise out of the dict lookup
                handler = self._ops.get(op) if isinstance(op, str) and op != "hello" else None
                try:
                    if handler is None:
                        raise DsoError(f"unknown op {op!r}")
                    reply, data = handler(conn, header, payload)
                except DsoError as e:
                    reply, data = error_header(e), b""
                except Exception as e:  # noqa: BLE001
                    log.exception("op %r failed", op)
                    reply, data = error_header(e), b""
                conn.send(reply, data)
                if conn.release_after_reply:
                    conn.release_after_reply = False
                    self._end_lock(conn)
                if conn.stop_after:
                    threading.Thread(target=self.stop, name="scope-service-shutdown", daemon=True).start()
                if conn.bye:
                    return
        except (ConnectionError, OSError):
            pass
        finally:
            with self._state:
                self._pending.discard(sock)
            self._close_sock(sock)
            self._disconnect(conn)

    def _serve_subscriber(self, conn: _Conn, h: dict) -> None:
        """A one-way event stream: not a client (holds nothing, never keeps USB open or blocks idle stop)."""
        conn.sock.settimeout(None)
        if not secrets.compare_digest(str(h.get("token", "")), self.token):
            conn.send(error_header(DsoError("bad service token")))
            return
        cid = h.get("client_id")
        with self._state:
            known = cid is None or any(c.client is not None and c.client.id == cid for c in self._conns)
            if known:
                self._pending.discard(conn.sock)
        if not known:
            conn.send(error_header(DsoError(f"no connected client with id {cid!r}")))
            return
        sub = Subscriber(conn.sock, None if cid is None else int(cid))
        conn.send(_OK)
        sub.start()
        with self._pub_lock:
            added = self._hub.add(sub)
            if added:
                sub.put({"event": "status", "status": self.status()})
        if not added:
            return
        try:
            while True:                    # nothing is expected from a subscriber; this notices it closing
                recv_msg(conn.sock)
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            self._hub.remove(sub)

    def _disconnect(self, conn: _Conn) -> None:
        with self._state:
            if conn in self._conns:
                self._conns.remove(conn)
        if conn.client is None:
            return
        self._broker.drop(conn.client)
        with self._usb_mutex:
            with self._state:
                if self._conns or self._stopping:
                    return
                self._arm_idle_locked()
            # Keep "error" sticky until a subsequent USB open succeeds so the tray and GUI stay red
            # while the scope is unplugged instead of flashing green "Scope free".
            self._close_usb("error" if self._usb == "error" else "closed")

    def _close_usb(self, state: str) -> None:
        with self._usb_mutex:
            guard, self._guard = self._guard, None
            if guard is not None:
                if state == "closed" and (guard.unread_reply or guard.pending_transfer):
                    try:
                        for action in guard.recover():
                            log.info("closing USB: %s", action)
                    except Exception:  # noqa: BLE001
                        log.exception("recovering the scope before closing USB failed")
                try:
                    guard.close()
                except Exception:  # noqa: BLE001
                    log.exception("closing USB failed")
            self._usb = state
            if state == "closed":
                self._resource = None
        self._changed()

    # ---- locking helpers -------------------------------------------------------------
    def _acquire(self, conn: _Conn, wait_s: float | None, notify: bool) -> None:
        """broker.acquire, dropping the client if its socket closes while it waits."""
        c = conn.client
        done = threading.Event()
        watchers: list[threading.Thread] = []

        def on_wait(holder: ClientInfo | None) -> None:
            # The watcher starts BEFORE the notice: it is the only thing that notices a queued client's
            # socket closing (the connection thread is blocked in the broker and never reads it). A
            # failing notice must not skip it, or the waiter would stay in the queue for ever.
            t = threading.Thread(target=self._watch, args=(conn, done), daemon=True)
            watchers.append(t)
            t.start()
            if not notify:
                return
            try:
                conn.send({"waiting": None if holder is None else holder.public()})
            except Exception:  # noqa: BLE001 - the peer is gone (EPIPE/ECONNRESET): drop it, never leave a ghost
                log.info("could not tell %s (PID %s) that it is waiting: dropping it", c.name, c.pid)
                self._broker.drop(c)

        try:
            self._broker.acquire(c, wait_s, on_wait)
        finally:
            done.set()
            for t in watchers:
                t.join()       # quick (select timeout 0.05 s); the watcher must not read after we do

    def _watch(self, conn: _Conn, done: threading.Event) -> None:
        """While a client waits for the lock, notice its socket closing (Ctrl-C, kill).

        The connection thread is blocked in the broker meanwhile, so nothing else reads the socket. Data
        the client sends while queued is kept in `conn.prebuf` (read later, in order), so a close after it
        is still seen.
        """
        while not done.is_set():
            try:
                readable, _, _ = select.select([conn.sock], [], [], 0.05)
                if not readable:
                    continue
                data = conn.sock.recv(65536)
            except (OSError, ValueError):
                data = b""
            if not data:
                if not done.is_set():
                    self._broker.drop(conn.client)
                return
            conn.prebuf += data

    def _usb_op(self, conn: _Conn, fn: Callable[[TransferGuard], object]):
        c = conn.client
        self._broker.check(c)
        if self._broker.holder is not c:
            if c.lifetime:
                raise DsoError("lost the scope lock")
            self._acquire(conn, conn.wait_s, notify=False)
            conn.implicit = True
        keep = False
        try:
            with self._usb_mutex:
                self._broker.check(c)
                if self._broker.holder is not c:
                    conn.implicit = False
                    raise DsoError("lost the scope lock")
                guard = self._open_usb(c, conn.timeout_ms)
                owned = self._resource
                if c.resource is not None and owned is not None and c.resource != owned:
                    raise ScopeNotFound(f"the service owns {owned}, not {c.resource}")
                guard.timeout_ms = conn.timeout_ms
                try:
                    result = fn(guard)
                except ScopeTimeout:
                    if conn.implicit and (guard.unread_reply or guard.pending_transfer):
                        # don't keep a per-op lock for a reply that may never come
                        for action in guard.recover(restore_depth=False):
                            log.info("after timeout of %s (PID %s): %s", c.name, c.pid, action)
                    raise
                except ScopeNotFound:
                    self._close_usb("error")
                    raise
                except DsoError as e:
                    if str(e).startswith("USB I/O error"):
                        self._close_usb("error")
                    raise
                finally:
                    g = self._guard
                    keep = g is not None and (g.unread_reply or g.pending_transfer)
            return result
        finally:
            if conn.implicit and not keep:
                conn.implicit = False
                self._broker.release(c)

    def _open_usb(self, c: ClientInfo, timeout_ms: int) -> TransferGuard:
        """Under the USB mutex."""
        if self._guard is None:
            try:
                inner = self._open_transport(c.resource, timeout_ms)
            except Exception:
                self._usb = "error"
                self._changed()
                raise
            self._guard = TransferGuard(inner)
            self._usb = "open"
            self._resource = c.resource or getattr(inner, "resource_name", None)
            log.info("USB open (%s) for %s (PID %s)", self._resource or "first scope found", c.name, c.pid)
            self._changed()
        return self._guard

    # ---- ops -------------------------------------------------------------------------
    def _op_hello(self, conn: _Conn, h: dict, payload: bytes):
        if not secrets.compare_digest(str(h.get("token", "")), self.token):
            conn.send(error_header(DsoError("bad service token")))
            raise _Closed()
        kind = h.get("kind", "client")
        if kind not in ("client", "gui"):
            raise DsoError(f"bad client kind {kind!r}")
        resource = h.get("resource")
        owned = self._resource          # single attribute read: never wait for a USB op here
        if resource is not None and owned is not None and resource != owned:
            raise ScopeNotFound(f"the service owns {owned}, not {resource}")
        c = ClientInfo(id=next(self._ids), name=str(h.get("name", "?")), pid=int(h.get("pid", 0)),
                       kind=kind, share=bool(h.get("share", False)), resource=resource)
        conn.timeout_ms = int(h.get("timeout_ms") or 3000)
        conn.wait_s = h.get("wait_s")
        conn.client = c
        with self._state:
            if self._stopping:
                raise _Closed()
            self._conns.append(conn)
            self._pending.discard(conn.sock)
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
        self._changed()
        log.info("client %s (PID %s, %s%s) connected", c.name, c.pid, kind, ", share" if c.share else "")
        if c.lifetime:
            try:
                self._acquire(conn, conn.wait_s, notify=True)
            except DsoError as e:
                conn.send(error_header(e))
                raise _Closed() from e
        return {"ok": True, "client_id": c.id}, b""

    def _op_acquire(self, conn: _Conn, h: dict, payload: bytes):
        self._broker.check(conn.client)
        self._acquire(conn, h.get("wait_s", conn.wait_s), notify=True)
        conn.explicit += 1
        return _OK, b""

    def _op_release(self, conn: _Conn, h: dict, payload: bytes):
        """Undo one explicit acquire. A lifetime client can't release below its hello-level lock."""
        self._broker.check(conn.client)
        if conn.explicit > 0:
            conn.explicit -= 1
            self._broker.release(conn.client)
        elif conn.implicit:
            conn.implicit = False
            self._broker.release(conn.client)
        return _OK, b""

    def _op_bye(self, conn: _Conn, h: dict, payload: bytes):
        """Clean end: the lock ends normally (no depth restore unless the bye asks for it), then the connection
        closes.

        The lock is released AFTER the reply was sent: releasing it may drain an abandoned transfer (minutes
        at 4 M points) and the client's socket timeout is 30 s - it must not see the service as gone."""
        c = conn.client
        c.restore_depth = bool(h.get("restore_depth"))
        conn.explicit, conn.implicit, conn.bye = 0, False, True
        conn.release_after_reply = True
        return _OK, b""

    def _end_lock(self, conn: _Conn) -> None:
        """End the client's lock (after its bye reply was sent).

        The cleanup runs under the USB mutex, so the scope stays out of other clients' hands until an
        abandoned transfer has been drained."""
        c = conn.client
        try:
            while self._broker.holder is c:
                self._broker.release(c)
        except Exception:  # noqa: BLE001
            log.exception("could not end the lock of %s (PID %s)", c.name, c.pid)

    def _op_write(self, conn: _Conn, h: dict, payload: bytes):
        cmd = str(h["cmd"])
        self._usb_op(conn, lambda g: g.write(cmd))
        return _OK, b""

    def _op_write_raw(self, conn: _Conn, h: dict, payload: bytes):
        self._usb_op(conn, lambda g: g.write_raw(payload))
        return _OK, b""

    def _op_read_raw(self, conn: _Conn, h: dict, payload: bytes):
        return _OK, self._usb_op(conn, lambda g: g.read_raw())

    def _op_query(self, conn: _Conn, h: dict, payload: bytes):
        cmd = str(h["cmd"])
        return {"ok": True, "reply": self._usb_op(conn, lambda g: g.query(cmd))}, b""

    def _op_timeout(self, conn: _Conn, h: dict, payload: bytes):
        conn.timeout_ms = int(h["ms"])
        return _OK, b""

    def _op_status(self, conn: _Conn, h: dict, payload: bytes):
        return {"ok": True, "status": self.status()}, b""

    def _op_activity(self, conn: _Conn, h: dict, payload: bytes):
        text = h.get("text")
        text = None if text is None else str(text)
        changed = text != conn.activity
        conn.activity = text
        now = time.monotonic()
        if changed and (text is None or now - conn.activity_pub >= 1.0):
            conn.activity_pub = now
            self._changed()
        return _OK, b""

    def _op_ask_release(self, conn: _Conn, h: dict, payload: bytes):
        """Ask the holder (through its event subscription) to let go. Delivered only if it listens."""
        self._broker.check(conn.client)
        holder = self._broker.holder
        if holder is None or holder is conn.client:
            return {"ok": True, "delivered": False}, b""
        event = {"event": "release_request", "target": holder.id, "from": conn.client.public()}
        delivered = self._hub.publish(event, lambda s: s.client_id == holder.id)
        return {"ok": True, "delivered": delivered}, b""

    def _op_override(self, conn: _Conn, h: dict, payload: bytes):
        """Pre-empt the holder for good and take the scope (Scope Desk only).

        Replies after the holder's cleanup has run, with the caller already holding (ahead of the queue)."""
        c = conn.client
        if c.kind != "gui":
            raise DsoError("only Scope Desk can override")
        self._broker.check(c)
        if self._broker.holder is c:
            return {"ok": True, "revoked": None}, b""
        prev = self._broker.revoke(c)
        if prev is None:
            return {"ok": True, "revoked": None}, b""
        conn.explicit += 1                   # the overrider holds now; its normal `release` lets go
        log.info("%s (PID %s) pre-empted %s (PID %s)", c.name, c.pid, prev.name, prev.pid)
        self._hub.publish({"event": "preempted", "target": prev.id, "by": c.public()},
                          lambda s: s.client_id in (None, prev.id))
        return {"ok": True, "revoked": prev.public()}, b""

    def _op_shutdown(self, conn: _Conn, h: dict, payload: bytes):
        """Stop the service (reply first). Refused while other clients are connected, unless `force`."""
        if not h.get("force"):
            with self._state:
                others = [c.client for c in self._conns if c.client is not None and c is not conn]
            if others:
                raise DsoError("clients connected: " + ", ".join(f"{o.name} (PID {o.pid})" for o in others))
        conn.bye = True                      # the reply goes out, then this connection ends
        conn.stop_after = True
        return _OK, b""
