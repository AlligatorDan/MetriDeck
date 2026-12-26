"""Length-prefixed wire framing (JSON header + binary payload) and error mapping."""
from __future__ import annotations

import json
import re
import socket
import struct
import threading
import time
from collections.abc import Callable

from ..errors import (ControlDenied, ControlEnded, DsoError, ExchangeFailed, FlukeRejected, InstrumentMismatch,
                      Interrupted, NotInControl, NoTrigger, Preempted, ProtocolError, SafeStateError, SafeStateLatched,
                      ScopeBusy, ScopeNotFound, ScopeTimeout, StaleDecision, UncertainExecution, VerificationFailed)

# The newest protocol. A `hello` or `subscribe` without it is protocol 1, which is frozen: it sees the
# Hantek only.
PROTOCOL = 2

MAX_HEADER = 1 << 16
# The biggest payload the service legitimately relays: an ARB upload (8192 code bytes + a small header),
# a waveform packet (4000 data bytes + a 128 byte header), or an OpenLCR 320x240 RGB565 BMP screen dump
# (153,666 bytes). Bounded well below 1 MiB to cap unauthenticated local allocations.
MAX_PAYLOAD = 1 << 18

# What `fluke_exchange` takes: one command, no CR or LF (use with fullmatch).
FLUKE_COMMAND = re.compile(r"[A-Z]{2}( [ -~]*)?")

WIRE_ERRORS = {cls.__name__: cls for cls in (DsoError, ScopeNotFound, ScopeTimeout, ProtocolError,
                                             NoTrigger, ScopeBusy, Preempted, NotInControl, ControlEnded,
                                             ControlDenied, StaleDecision, Interrupted, VerificationFailed,
                                             UncertainExecution, InstrumentMismatch, ExchangeFailed)}


def check_cancel(cancel: threading.Event | None) -> None:
    """Raise if the owner of a connect has cancelled it."""
    if cancel is not None and cancel.is_set():
        raise DsoError("cancelled")


def is_cancelled(e: BaseException) -> bool:
    """True for the error `check_cancel` raises, wherever in the connect it came from. A caller that has
    to decide whether to fall back asks the words, not its own token: the token may well not be set yet on
    the thread that is answering, and a cancelled connect is never a reason to try another way in."""
    if not isinstance(e, DsoError):
        return False
    try:
        return str(e) == "cancelled"
    except Exception:                                        # a failure with no words to ask for
        return False


def register_socket(sock: socket.socket, cancel: threading.Event | None,
                    on_socket: Callable[[socket.socket], None] | None) -> None:
    """Give a socket opened during a connect to its owner, who may close it from another thread to end a
    blocked read. The owner sets `cancel` first and then closes. The socket is handed over before `cancel`
    is looked at, so whichever of the two comes second closes it."""
    try:
        if on_socket is not None:
            on_socket(sock)
        check_cancel(cancel)
    except BaseException:
        sock.close()
        raise


def send_msg(sock: socket.socket, header: dict, payload: bytes = b"") -> None:
    head = json.dumps(header).encode("utf-8")
    sock.sendall(struct.pack(">II", len(head), len(payload)) + head + payload)


def _time_left(deadline: float) -> float:
    left = deadline - time.perf_counter()
    if left <= 0:                               # (a timeout of 0 would make the socket non-blocking)
        raise socket.timeout("timed out")
    return left


def _recv_exact(sock: socket.socket, n: int, deadline: float | None = None) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        if deadline is not None:
            sock.settimeout(_time_left(deadline))
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed mid-frame")
        buf += chunk
    return bytes(buf)


def recv_header(sock: socket.socket, deadline: float | None = None) -> tuple[dict, int]:
    """Read a frame's header and the length of its payload; the payload is read separately.

    Split so the caller can check the token before a payload of the announced size is allocated.
    """
    hlen, plen = struct.unpack(">II", _recv_exact(sock, 8, deadline))
    if hlen > MAX_HEADER or plen > MAX_PAYLOAD:
        raise ConnectionError(f"frame too large (header {hlen}, payload {plen})")
    try:
        header = json.loads(_recv_exact(sock, hlen, deadline).decode("utf-8"))
    except ValueError as e:
        raise ConnectionError(f"bad header: {e}") from e
    return header, plen


def recv_payload(sock: socket.socket, n: int, deadline: float | None = None) -> bytes:
    """Read a frame's payload (n bytes)."""
    return _recv_exact(sock, n, deadline) if n else b""


def drain_payload(sock: socket.socket, n: int) -> None:
    """Read a payload without keeping it (a rejected frame: the stream must stay in step)."""
    while n > 0:
        n -= len(_recv_exact(sock, min(n, 8192)))


def recv_msg(sock: socket.socket, deadline: float | None = None) -> tuple[dict, bytes]:
    """One frame. With `deadline` (a `time.perf_counter` time) the whole frame must have arrived by then: each
    receive gets only the time left (the socket's timeout is changed), and `socket.timeout` is raised for a
    frame that is not complete in time. Without it, the socket's own timeout applies to each receive."""
    header, plen = recv_header(sock, deadline)
    payload = recv_payload(sock, plen, deadline)
    if deadline is not None:
        _time_left(deadline)
    return header, payload


def error_header(exc: BaseException) -> dict:
    header = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, ScopeBusy):
        header["holder"] = exc.holder
    elif isinstance(exc, Preempted):
        header["by"] = exc.by
    elif isinstance(exc, FlukeRejected):
        header.update(command=exc.command, ack=exc.ack, error_word=exc.error_word,
                      explanation=exc.explanation)
    elif isinstance(exc, ValueError):
        header["value_error"] = True        # a value the request should not have had (a limit, say)
    elif isinstance(exc, SafeStateLatched):
        header["revision"] = exc.revision
    elif isinstance(exc, SafeStateError):
        header["results"] = [{"channel": r.channel, "outcome": r.outcome, "detail": r.detail} for r in exc.results]
    return header


def raise_for(header: dict) -> None:
    if header.get("ok", False):
        return
    name, message = header.get("error", ""), header.get("message", "")
    if name == "ScopeBusy":
        raise ScopeBusy(message, holder=header.get("holder"))
    if name == "Preempted":
        raise Preempted(message, by=header.get("by"))
    if name == "FlukeRejected":
        raise FlukeRejected(header.get("command"), header.get("ack"), header.get("error_word"),
                            header.get("explanation"))
    if name == "SafeStateLatched":
        raise SafeStateLatched(message, revision=int(header.get("revision", 0)))
    if name == "SafeStateError":
        from ..drivers.protocols import SafeStateResult

        raise SafeStateError(message, [SafeStateResult(r["channel"], r["outcome"], r.get("detail", ""))
                                       for r in header.get("results") or ()])
    exc = WIRE_ERRORS.get(name, DsoError)(message)
    if header.get("value_error"):
        exc.value_error = True
    raise exc
