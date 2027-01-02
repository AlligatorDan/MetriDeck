"""RemoteTransport: a Transport that talks to the scope service instead of USB."""
from __future__ import annotations

import logging
import os
import select
import signal
import socket
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator

from ..errors import DsoError, Preempted, ScopeTimeout, ServiceGone
from .endpoint import Endpoint
from .protocol import MAX_PAYLOAD, check_cancel, raise_for, recv_msg, register_socket, send_msg

log = logging.getLogger("metrideck")

_ACTIVITY_INTERVAL_S = 1.0
_MIN_SOCKET_TIMEOUT_S = 30.0       # module constant so tests can shorten it
_POLL_S = 0.25                     # wait for replies in slices so Ctrl-C works on Windows


def _log_wait(holder: dict | None) -> None:
    if holder:
        log.warning("waiting for %s (PID %s) to finish with the scope…", holder.get("name", "?"),
                    holder.get("pid", "?"))
    else:
        log.warning("waiting for the scope…")


class _HeldInterrupts:
    """A Ctrl+C during a request, held back until `deliver()` or the end of the request.

    It would otherwise end the request between any two instructions: with the request sent and nobody aware of
    it, or its answer half read. The connection is then of no use to the cleanup that follows, which may have an
    output to switch off. Only the main thread ever sees a Ctrl+C."""

    def __init__(self, hold: bool = True) -> None:
        self._hold = hold
        self._handler = None
        self._held: list[tuple] = []

    def __enter__(self) -> "_HeldInterrupts":
        if self._hold and threading.current_thread() is threading.main_thread():
            handler = signal.getsignal(signal.SIGINT)
            if callable(handler):
                self._handler = handler
                signal.signal(signal.SIGINT, lambda *args: self._held.append(args))
        return self

    def deliver(self) -> None:
        if self._held:
            self._handler(*self._held.pop())

    def __exit__(self, *exc) -> None:
        if self._handler is not None:
            signal.signal(signal.SIGINT, self._handler)
            self.deliver()


class _Release:
    """Releases a lock that was acquired (with a timeout) before the `with`."""

    def __init__(self, lock) -> None:
        self._lock = lock

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc) -> None:
        self._lock.release()


class RemoteTransport:
    """Client side of the scope service (same interface as the direct transports, plus `hold`)."""

    through_service = True
    restore_depth_on_close = False          # Scope sets it when a capture left its depth unrestored

    def __init__(self, sock: socket.socket, timeout_ms: int, on_wait: Callable[[dict | None], None] | None,
                 queues: bool = False):
        self._sock = sock
        self._queues = queues                   # share/gui: the service may queue even plain USB ops
        self._timeout_ms = int(timeout_ms)
        self._on_wait = on_wait if on_wait is not None else _log_wait
        self._lock = threading.RLock()          # one request/reply at a time on the socket
        self._state = threading.Condition()     # the hold() depth and the close state
        self._depth = 0                         # outstanding hold() levels (inside the block)
        self._reserved = 0                      # hold() levels waiting for their acquire
        self._acquiring = False                 # an acquire is running
        self._acquired: bool | None = None      # did it succeed?
        self._in_flight = 0                     # requests sent and not answered yet
        self._closing = False                   # close() is running: no new requests
        self._override_held = False             # override() left us holding; release() lets go
        self._preempted: Preempted | None = None
        self._closed = False
        self._in_request: str | None = None     # what the thread that has `_lock` is asking for
        self._reply_owed = False        # a request was interrupted, and its answer has not been read
        self._lost: str | None = None             # why a request had to give this connection up
        self._last_activity = float("-inf")
        self.client_id: int | None = None
        self.protocol = 1                       # what the hello negotiated
        self.model: str | None = None           # the instrument's model (a protocol-2 hello says)
        self.features: list[str] = []           # what the service offers beyond its protocol (an older one says none)
        self.hello_reply: dict = {}
        self._ep: Endpoint | None = None
        self._subs: list[Callable[[], None]] = []      # unsubscribe functions of open subscriptions

    # ---- construction ----------------------------------------------------------------
    @classmethod
    def connect(cls, ep: Endpoint, *, name: str, pid: int | None = None, kind: str = "client",
                share: bool = False, resource: str | None = None, wait_s: float | None = None,
                timeout_ms: int = 3000,
                on_wait: Callable[[dict], None] | None = None,
                instrument: str | None = None, protocol: int = 1, serial_port: str | None = None,
                cancel: threading.Event | None = None,
                on_socket: Callable[[socket.socket], None] | None = None,
                keep_outputs_on: bool = False, expect: dict[str, str | None] | None = None,
                extra: dict | None = None, hello_deadline_s: float | None = None) -> "RemoteTransport":
        """Connect and say hello. `keep_outputs_on`: the service leaves a supply's or load's outputs on if this
        client ends without closing. `expect`: the `model` and `endpoint` this client believes `instrument` has;
        the service refuses the hello if it knows another instrument by that name. `instrument` (None: the Hantek) needs `protocol` 2. With `serial_port` (also
        protocol 2) the service refuses the hello unless it has the instrument on that port.

        `cancel` and `on_socket` let another thread end a connect that is blocked, a `hello` queued for the
        lock included: it sets `cancel`, then closes every socket `on_socket` was given, and the connect
        raises `DsoError("cancelled")`. `hello_deadline_s`: the hello must be answered within it (queued or not),
        or `ScopeTimeout`."""
        check_cancel(cancel)
        try:
            sock = socket.create_connection(("127.0.0.1", ep.port), timeout=5)
        except OSError as e:
            check_cancel(cancel)
            raise ServiceGone(f"lost connection to the scope service: {e}") from e
        register_socket(sock, cancel, on_socket)
        self = cls(sock, timeout_ms, on_wait, queues=share or kind == "gui")
        self._ep = ep
        header = {"op": "hello", "token": ep.token, "name": name, "pid": os.getpid() if pid is None else pid,
                  "kind": kind, "share": share, "resource": resource, "wait_s": wait_s,
                  "timeout_ms": timeout_ms}
        if protocol >= 2:
            header["protocol"] = protocol
        if instrument is not None:
            header["instrument"] = instrument       # left out for the default: null is no instrument
        if serial_port is not None:
            header["port"] = serial_port
        if keep_outputs_on:
            header["keep_outputs_on"] = True
        header.update({f"expect_{what}": value for what, value in (expect or {}).items() if value is not None})
        header.update(extra or {})
        try:
            reply, _ = self._request(header, waits=True, total_s=hello_deadline_s)
            self.hello_reply = reply
            self.client_id = reply.get("client_id")
            self.protocol = reply.get("protocol", 1)
            self.model = reply.get("model")
            self.features = list(reply.get("features", []))
            check_cancel(cancel)                    # cancelled while the reply was on its way
        except BaseException as e:
            self._drop_socket()
            if isinstance(e, Exception):
                check_cancel(cancel)                # a socket closed under the hello is how a cancel arrives
            raise
        return self

    # ---- wire ------------------------------------------------------------------------
    @property
    def lost(self) -> str | None:
        """Why this connection stopped working, or None while it is usable.

        A request that had to give the socket up - the service went away, or it did not finish an operation
        it had started within its budget - leaves the caller holding an error that says nothing about the
        connection: the timeout is the instrument's, and the socket is gone with it. Whoever works through
        this connection - a log, for one - has to be able to tell that from an instrument that did not
        answer while the connection was still there, because asking again is not that caller's to decide."""
        return self._lost

    @property
    def taken_over(self) -> str | None:
        """Why this connection was taken over, or None while it is not: once a reply says another client
        pre-empted this one, every later request re-raises that, so - like `lost` - the connection is of no
        further use. A request that swallows it (giving a hold back does) leaves only this to say so."""
        preempted = self._preempted
        return str(preempted) if preempted is not None else None

    @property
    def usable(self) -> bool:
        """False once no request can go through any more, whatever ended the connection."""
        return not self._closed and self._preempted is None

    def _drop_socket(self, why: str | None = None) -> None:
        """Close the link. `why`: the request that had to give it up - kept as `lost`, so a connection that
        went is not mistaken for one that was closed on purpose."""
        self._closed = True
        if why is not None and self._lost is None:
            self._lost = why
        try:
            self._sock.close()
        except OSError:
            pass

    def abort(self) -> None:
        """Cut the connection from another thread while a request is outstanding: no `bye`, nothing is waited
        for. The service sees the closed socket and finishes the abandoned operation by itself, and the
        request in flight fails with "lost connection to the scope service"."""
        with self._state:
            self._closing = True                # no new request may start
        try:
            self._sock.shutdown(socket.SHUT_RDWR)   # wakes the reader that waits for the reply
        except OSError:
            pass
        self._drop_socket()

    def _socket_timeout(self) -> float:
        return max(_MIN_SOCKET_TIMEOUT_S, 3 * self._timeout_ms / 1000)

    def _request(self, header: dict, payload: bytes = b"", *, waits: bool = False,
                 allow_closing: bool = False, deadline_s: float | None = None,
                 before_send: Callable[[dict], None] | None = None,
                 total_s: float | None = None) -> tuple[dict, bytes]:
        """One request and its reply. `waits`: the service may queue us (no socket timeout, `waiting` notice).

        `before_send(header)` runs once the connection is this request's, just before it goes out (the age of
        a decision is measured up to there).

        `deadline_s`, for an operation that sends `started` once any queueing is over (the Fluke ones): the
        wait is unbounded until that frame; from it, the reply must arrive within `deadline_s`, or the
        connection is dropped with `ScopeTimeout` (the service still finishes the transaction).

        `total_s`: the whole request, from now (waiting for the connection, any queueing, sending, and the
        reply), however it is otherwise waited for. Raises `ScopeTimeout` once it is over: before the request
        went out, it was not sent; after, the connection is dropped (a late reply would be read as the next
        one's), and the service may still do it.

        The socket carries one request/reply at a time: `_lock` holds the traffic. A queued `acquire` can
        take minutes, so it must not keep the client from being closed - `close()` never waits for it.
        """
        # (by `perf_counter`, the clock of the deadline the request names: `monotonic` ticks every 15.6 ms on Windows,
        # and by it a program gave up that much before its deadline, with the service still free to act)
        until = None if total_s is None else time.perf_counter() + total_s
        with self._state:
            if self._preempted is not None:
                raise self._preempted
            if self._closed or (self._closing and not allow_closing):
                raise ServiceGone("lost connection to the scope service: connection closed")
            self._in_flight += 1
        try:
            if not self._lock.acquire(timeout=-1 if until is None else max(0.0, until - time.perf_counter())):
                raise ScopeTimeout(f"{header['op']} was not sent: the connection to the MetriDeck service was busy "
                                   f"for all of {total_s:g} s")
            with _Release(self._lock):
                if self._in_request is not None:        # the lock lets its own thread in again: a signal handler
                    raise DsoError(f"{header['op']} was not sent: this connection is in the middle of another request "
                                   f"({self._in_request}). A signal handler needs a connection of its own")
                if self._reply_owed:
                    self._take_owed_reply(until)
                notified = started = False
                between_frames = False              # nothing of the next frame has been read
                unbounded = (waits or deadline_s is not None
                             or (self._queues and self._depth == 0 and not self._override_held))
                # an interrupted `acquire` gives the connection up whenever that comes: no need to hold it back
                with _HeldInterrupts(hold=not waits) as interrupts:
                    self._in_request = header["op"]
                    try:
                        if until is not None and time.perf_counter() >= until:
                            raise ScopeTimeout(f"{header['op']} was not sent: its deadline of {total_s:.3g} s "
                                               "passed first")
                        # sending, too, keeps to the deadline
                        self._sock.settimeout(self._socket_timeout() if until is None else
                                              max(0.001, min(self._socket_timeout(), until - time.perf_counter())))
                        if before_send is not None:
                            before_send(header)
                        send_msg(self._sock, header, payload)
                        deadline = None if unbounded else time.perf_counter() + self._socket_timeout()
                        while True:
                            # a blocking recv can't be interrupted by Ctrl-C on Windows: wait for the reply in slices
                            between_frames = True
                            while True:
                                interrupts.deliver()
                                wait = _POLL_S       # no longer than what is left of either deadline
                                for t in (deadline, until):
                                    if t is not None:
                                        wait = min(wait, max(0.0, t - time.perf_counter()))
                                if select.select([self._sock], [], [], wait)[0]:
                                    break
                                if deadline is not None and time.perf_counter() >= deadline:
                                    raise socket.timeout("timed out")
                                if until is not None and time.perf_counter() >= until:
                                    raise socket.timeout("over its deadline")
                            between_frames = False
                            if not unbounded:
                                deadline = time.perf_counter() + self._socket_timeout()
                            # once started, the deadline holds for the whole of each frame, however it trickles in
                            frame_by = deadline if started else None
                            if until is not None:
                                frame_by = until if frame_by is None else min(frame_by, until)
                            reply, data = recv_msg(self._sock, frame_by)
                            if "ok" in reply:
                                break
                            if "waiting" in reply:
                                if not notified:
                                    notified = True
                                    try:
                                        self._on_wait(reply["waiting"])
                                    except Exception:  # noqa: BLE001 - a notice must never break the call
                                        log.exception("on_wait callback failed")
                            elif deadline_s is not None and not started and reply.get("started"):
                                started = True
                                deadline = time.perf_counter() + deadline_s
                    except BaseException as e:
                        # the socket is out of step with the service (a late reply would be read as the next one)
                        if until is not None and isinstance(e, socket.timeout) and time.perf_counter() >= until:
                            why = (f"the MetriDeck service did not answer {header['op']} within {total_s:.3g} s; it "
                                   "may still do it")
                            self._drop_socket(why)
                            raise ScopeTimeout(why) from e
                        if started and isinstance(e, socket.timeout):
                            why = (f"the MetriDeck service did not finish {header['op']} within "
                                   f"{deadline_s:g} s of starting it")
                            self._drop_socket(why)      # the caller's error is the budget; the connection went too
                            raise ScopeTimeout(why) from e
                        if isinstance(e, (OSError, ValueError)):   # ConnectionError and socket.timeout are OSErrors
                            why = f"lost connection to the scope service: {e}"
                            self._drop_socket(why)
                            raise ServiceGone(why) from e
                        if between_frames and not waits and not notified:
                            self._reply_owed = True     # Ctrl+C, and the cleanup after it still needs the connection
                        else:                           # in the queue: the service takes us out of it
                            self._drop_socket()         # interrupted: nothing the connection itself ended on
                        raise
                    finally:
                        self._in_request = None
            self._note_session(reply)
            try:
                raise_for(reply)
            except Preempted as e:
                self._preempted = e
                raise
            return reply, data
        finally:
            with self._state:
                self._in_flight -= 1

    def _note_session(self, reply: dict) -> None:
        for key in ("session", "urgent_key"):   # it has another one: somebody had stopped this program, and allowed it again
            if key in reply:
                self.hello_reply[key] = reply[key]

    def _take_owed_reply(self, until: float | None = None) -> None:
        """Read the answer to the request that a Ctrl+C interrupted, so that the next one does not get it. `until`: the
        deadline of the next one, by which it has to be here."""
        deadline = time.perf_counter() + self._socket_timeout()
        if until is not None:
            deadline = min(deadline, until)
        try:
            while True:
                left = deadline - time.perf_counter()
                if left <= 0 or not select.select([self._sock], [], [], min(left, _POLL_S))[0]:
                    if left <= 0:
                        raise socket.timeout("timed out")
                    continue
                reply, _ = recv_msg(self._sock, deadline)
                if "waiting" in reply:              # it was never granted: it must not be carried out later
                    raise ConnectionError("a request was interrupted while it waited for the instrument")
                if "ok" in reply:
                    break
        except (OSError, ValueError) as e:
            if until is not None and isinstance(e, socket.timeout) and time.perf_counter() >= until:
                why = "the MetriDeck service did not answer the request before this one in time"
                self._drop_socket(why)
                raise ScopeTimeout(why) from e
            why = f"lost connection to the scope service: {e}"
            self._drop_socket(why)
            raise ServiceGone(why) from e
        except BaseException:
            self._drop_socket()
            raise
        self._reply_owed = False
        self._note_session(reply)
        try:
            raise_for(reply)
        except Preempted as e:
            self._preempted = e
            raise
        except DsoError as e:
            log.info("the interrupted request had failed: %s", e)

    # ---- Transport protocol ----------------------------------------------------------
    def write(self, cmd: str) -> None:
        self._request({"op": "write", "cmd": cmd})

    def write_raw(self, data: bytes) -> None:
        self._request({"op": "write_raw"}, bytes(data))

    def read_raw(self) -> bytes:
        return self._request({"op": "read_raw"})[1]

    def query(self, cmd: str) -> str:
        return self._request({"op": "query", "cmd": cmd})[0]["reply"]

    max_payload_bytes: int = MAX_PAYLOAD - 64

    @property
    def timeout_ms(self) -> int:
        return self._timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self._request({"op": "timeout", "ms": int(value)})
        self._timeout_ms = int(value)

    def close(self, *, total_s: float | None = None) -> None:
        """Say bye and drop the connection. `total_s`: the bye is waited for no longer than that."""
        for unsub in list(self._subs):
            unsub()
        with self._state:
            if self._closed:
                return
            self._closing = True            # no new request may start
            busy = self._in_flight > 0
            preempted = self._preempted is not None
        if busy:
            # A request is still outstanding (the client is queued for the scope): it cannot be answered
            # any more, so drop the socket instead of waiting for it. The service notices the closed
            # socket and takes the client out of the queue.
            log.info("closing the scope service connection while a request is outstanding")
        elif not preempted:
            try:
                self._request({"op": "bye", "restore_depth": self.restore_depth_on_close},
                              allow_closing=True, total_s=total_s)
            except DsoError:
                pass
        self._drop_socket()

    # ---- scope-service extras --------------------------------------------------------
    @contextmanager
    def hold(self, wait_s: float | None = None) -> Iterator[None]:
        """Keep the instrument for a multi-step job. Re-entrant: only the outermost level talks to the service.

        `wait_s`: not granted within it raises `ScopeBusy` with the holder; None: the `wait_s` given to
        `connect`."""
        with self._state:
            outermost = self._depth == 0 and self._reserved == 0 and not self._acquiring
            if outermost:
                self._acquiring = True
                self._acquired = None
                self._reserved += 1
            else:
                self._reserved += 1
                try:
                    while self._acquiring:
                        # another thread is taking the scope: its acquire covers us too, wait for it
                        self._state.wait(0.5)
                finally:
                    self._reserved -= 1
                acquired = self._acquired
                if acquired:
                    self._depth += 1
        if outermost:
            # The acquire may queue for a long time; it must not keep the client from being closed.
            request = {"op": "acquire"} if wait_s is None else {"op": "acquire", "wait_s": wait_s}
            try:
                self._request(request, waits=True)
            except BaseException:
                with self._state:
                    self._acquiring = False
                    self._acquired = False
                    self._reserved -= 1
                    self._state.notify_all()
                raise
            with self._state:
                self._acquiring = False
                self._acquired = True
                self._reserved -= 1
                self._depth += 1
                self._state.notify_all()
        elif not acquired:
            raise DsoError("lost the scope lock")
        try:
            yield
        finally:
            with self._state:
                self._depth -= 1
                last = self._depth == 0
                if last:
                    self._acquired = None
            if last:
                try:
                    self._request({"op": "release"})
                except DsoError:
                    pass            # service gone or pre-empted: nothing left to release

    def report_activity(self, text: str, *, force: bool = False) -> None:
        """Tell the service what this client is doing (shown to waiting clients). Never raises."""
        now = time.monotonic()
        if not force and now - self._last_activity < _ACTIVITY_INTERVAL_S:
            return
        self._last_activity = now
        try:
            self._request({"op": "activity", "text": text})
        except DsoError:
            pass

    def status(self) -> dict:
        return self._request({"op": "status"})[0]["status"]

    def ask_release(self) -> bool:
        """Ask the current holder to let go. True when it listens for release requests."""
        return bool(self._request({"op": "ask_release"})[0]["delivered"])

    def override(self) -> dict | None:
        """Pre-empt the holder permanently (MetriDeck only) and take the scope; call `release()` when done.

        Returns the revoked holder's public dict, or None if nobody was revoked. Nothing is held then, unless
        we had to wait while the service closed a meter's port and were then granted the instrument;
        `release()` lets go in either case."""
        with self._lock:
            reply = self._request({"op": "override"})[0]
            revoked = reply["revoked"]
            if revoked is not None or reply.get("granted"):
                self._override_held = True  # the service counted one explicit acquire for us
        return revoked

    def shutdown(self, force: bool = False) -> str:
        """Ask the service to stop. Refused with a DsoError while other clients are connected, or if a supply or load would
        stay on while I/O boards go safe, unless `force`: then it returns that warning (empty: there is none)."""
        return str(self._request({"op": "shutdown", "force": bool(force)})[0].get("warning", ""))

    def reload_instruments(self) -> dict:
        """Have the service read the instrument registry again: `{"added", "removed", "replaced"}`. It needs
        a protocol-2 connection."""
        reply = self._request({"op": "reload_instruments"})[0]
        return {key: reply[key] for key in ("added", "removed", "replaced")}

    def release(self) -> None:
        """Let go of the scope taken by `override()`.

        A no-op unless an `override()` left this client holding (it never ends a `hold()`)."""
        with self._lock:
            if not self._override_held:
                return
            self._override_held = False
            self._request({"op": "release"})

    def subscribe(self, fn: Callable[[dict], None]) -> Callable[[], None]:
        """Stream service events (`status`, `release_request`, `preempted`) to `fn(event)`.

        Opens its own socket. `fn` runs on the subscription's daemon thread, NOT the caller's (a GUI must
        marshal to its UI thread); an exception in `fn` is logged and the stream goes on. The first event
        is the current `status`; if the stream ends by itself (service stopped,
        connection lost) `fn({"event": "closed"})` is called once. Returns an unsubscribe function (closes the socket, joins the thread, 2 s).
        """
        return self._subscribe(fn, None)

    def on_release_request(self, fn: Callable[[dict], None]) -> None:
        """Call `fn(requester_public)` when another client asks this one to release the scope.

        Runs on the subscription thread (see `subscribe`); the subscription ends with `close()`."""
        def handle(ev: dict) -> None:
            if ev.get("event") == "release_request":
                fn(ev["from"])
        self._subscribe(handle, self.client_id)

    def _subscribe(self, fn: Callable[[dict], None], client_id: int | None) -> Callable[[], None]:
        if self._ep is None:
            raise DsoError("not connected to the scope service")
        try:
            sock = socket.create_connection(("127.0.0.1", self._ep.port), timeout=5)
        except OSError as e:
            raise ServiceGone(f"lost connection to the scope service: {e}") from e
        header = {"op": "subscribe", "token": self._ep.token, "client_id": client_id}
        if self.protocol >= 2:
            header["protocol"] = self.protocol      # a meter's events only reach protocol-2 subscriptions
        try:
            send_msg(sock, header)
            reply, _ = recv_msg(sock)
            raise_for(reply)
            sock.settimeout(None)
        except OSError as e:
            sock.close()
            raise ServiceGone(f"lost connection to the scope service: {e}") from e
        except BaseException:
            sock.close()
            raise

        stopped = threading.Event()

        def run() -> None:
            while True:
                try:
                    event, _ = recv_msg(sock)
                except (OSError, ValueError):
                    if not stopped.is_set():           # the stream ended on its own: service stopped / lost
                        try:
                            fn({"event": "closed"})
                        except Exception:  # noqa: BLE001
                            log.exception("event callback failed")
                    return
                try:
                    fn(event)
                except Exception:  # noqa: BLE001 - a listener must not stop the stream
                    log.exception("event callback failed")

        thread = threading.Thread(target=run, name="scope-service-events", daemon=True)
        thread.start()

        def unsubscribe() -> None:
            stopped.set()
            try:
                self._subs.remove(unsubscribe)
            except ValueError:
                pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            if thread is not threading.current_thread():
                thread.join(2.0)

        self._subs.append(unsubscribe)
        return unsubscribe


class RemoteScpiTransport:
    """Service-backed SCPI transport routing `write`/`query`/`query_binary` through a ScopeService slot.

    Uses protocol-2 `scpi_write`, `scpi_query`, and `scpi_query_binary` ops so CLI, Desk, and Datalog
    clients share a single hardware connection cleanly under the slot's broker lock.
    """

    def __init__(self, remote: RemoteTransport, *, instrument_id: str, timeout_ms: int = 3000) -> None:
        self._remote = remote
        self.instrument_id = instrument_id
        self.resource_name = f"service://{instrument_id}"
        self._timeout_ms = int(timeout_ms)
        self.identity: str | None = None

    @classmethod
    def connect(
        cls,
        endpoint: Endpoint,
        instrument_id: str,
        *,
        kind: str = "client",
        share: bool = True,
        name: str = "MetriDeck",
        timeout_ms: int = 3000,
        wait_s: float | None = None,
        on_wait: Callable[[dict], None] | None = None,
        expect: dict[str, str | None] | None = None,
        cancel: threading.Event | None = None,
        on_socket: Callable[[socket.socket], None] | None = None,
    ) -> "RemoteScpiTransport":
        remote = RemoteTransport.connect(
            endpoint,
            kind=kind,
            share=share,
            protocol=2,
            instrument=instrument_id,
            name=name,
            wait_s=wait_s,
            on_wait=on_wait,
            timeout_ms=timeout_ms,
            expect=expect,
            cancel=cancel,
            on_socket=on_socket,
        )
        return cls(remote, instrument_id=instrument_id, timeout_ms=timeout_ms)

    @property
    def lost(self) -> bool:
        return not self._remote.usable

    @property
    def service_lost(self) -> str | None:
        """Why the connection to the service went, or None while it is there."""
        return self._remote.lost

    @property
    def service_taken_over(self) -> str | None:
        """Why the instrument was taken over by somebody else for good, or None."""
        return self._remote.taken_over

    max_payload_bytes: int = MAX_PAYLOAD - 64

    @property
    def timeout_ms(self) -> int:
        return self._timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self._timeout_ms = int(value)

    def _deadline_s(self) -> float:
        return max(5.0, (self._timeout_ms / 1000.0) + 5.0)

    def _scpi(self, header: dict) -> tuple[dict, bytes]:
        return self._remote._request(header, deadline_s=self._deadline_s())

    def write(self, cmd: str) -> None:
        self._scpi({"op": "scpi_write", "cmd": cmd.strip()})

    def write_raw(self, data: bytes) -> None:
        self.write(data.decode("ascii", errors="replace"))

    def read_raw(self) -> bytes:
        raise DsoError("RemoteScpiTransport does not support standalone read_raw(); use query() or query_binary()")

    def query(self, cmd: str) -> str:
        reply, _ = self._scpi({"op": "scpi_query", "cmd": cmd.strip(), "timeout_s": self._timeout_ms / 1000.0})
        return str(reply["reply"])

    def query_binary(self, cmd: str) -> bytes:
        _, payload = self._remote._request(
            {"op": "scpi_query_binary", "cmd": cmd.strip(), "timeout_s": self._timeout_ms / 1000.0},
            deadline_s=self._deadline_s(),
        )
        return payload

    def hold(self, wait_s: float | None = None):
        return self._remote.hold(wait_s=wait_s)

    def on_release(self, cmd: str | None) -> None:
        """Within `hold()`: have the service send `cmd` when the hold ends, however it does (None: not any more).
        A service that is too old to know how sends nothing."""
        if "scpi_on_release" in self._remote.features:
            self._scpi({"op": "scpi_on_release", "cmd": cmd})

    def on_leave(self, cmd: str | None) -> bool:
        """Have the service send `cmd` when this connection ends, however it does (None: not any more). False: the
        service is too old to know how."""
        if "scpi_on_leave" not in self._remote.features:
            return False
        self._scpi({"op": "scpi_on_leave", "cmd": cmd})
        return True

    def ask_release(self) -> bool:
        """Ask the current holder to let go. True when it listens for release requests."""
        return self._remote.ask_release()

    def override(self) -> dict | None:
        """MetriDeck only (`kind="gui"`): end the client that holds the instrument, for good."""
        revoked = self._remote.override()
        self._remote.release()
        return revoked

    def close(self) -> None:
        self._remote.close()
