"""Length-prefixed wire framing (JSON header + binary payload) and error mapping."""
from __future__ import annotations

import json
import socket
import struct

from ..errors import (DsoError, FlukeRejected, NoTrigger, Preempted, ProtocolError, ScopeBusy,
                      ScopeNotFound, ScopeTimeout)

# The newest protocol. A `hello` or `subscribe` without it is protocol 1, which is frozen: it sees the
# Hantek only.
PROTOCOL = 2

MAX_HEADER = 1 << 16
# The biggest payload the service legitimately relays: an ARB upload (8192 code bytes + a small header)
# or one waveform packet (4000 data bytes + a 128 byte header). The limit bounds what an unauthenticated
# local process can make the service allocate, so it stays close to that.
MAX_PAYLOAD = 1 << 16

WIRE_ERRORS = {cls.__name__: cls for cls in (DsoError, ScopeNotFound, ScopeTimeout, ProtocolError,
                                             NoTrigger, ScopeBusy, Preempted)}


def send_msg(sock: socket.socket, header: dict, payload: bytes = b"") -> None:
    head = json.dumps(header).encode("utf-8")
    sock.sendall(struct.pack(">II", len(head), len(payload)) + head + payload)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed mid-frame")
        buf += chunk
    return bytes(buf)


def recv_header(sock: socket.socket) -> tuple[dict, int]:
    """Read a frame's header and the length of its payload; the payload is read separately.

    Split so the caller can check the token before a payload of the announced size is allocated.
    """
    hlen, plen = struct.unpack(">II", _recv_exact(sock, 8))
    if hlen > MAX_HEADER or plen > MAX_PAYLOAD:
        raise ConnectionError(f"frame too large (header {hlen}, payload {plen})")
    try:
        header = json.loads(_recv_exact(sock, hlen).decode("utf-8"))
    except ValueError as e:
        raise ConnectionError(f"bad header: {e}") from e
    return header, plen


def recv_payload(sock: socket.socket, n: int) -> bytes:
    """Read a frame's payload (n bytes)."""
    return _recv_exact(sock, n) if n else b""


def drain_payload(sock: socket.socket, n: int) -> None:
    """Read a payload without keeping it (a rejected frame: the stream must stay in step)."""
    while n > 0:
        n -= len(_recv_exact(sock, min(n, 8192)))


def recv_msg(sock: socket.socket) -> tuple[dict, bytes]:
    header, plen = recv_header(sock)
    return header, recv_payload(sock, plen)


def error_header(exc: BaseException) -> dict:
    header = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    if isinstance(exc, ScopeBusy):
        header["holder"] = exc.holder
    elif isinstance(exc, Preempted):
        header["by"] = exc.by
    elif isinstance(exc, FlukeRejected):
        header.update(command=exc.command, ack=exc.ack, error_word=exc.error_word,
                      explanation=exc.explanation)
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
    raise WIRE_ERRORS.get(name, DsoError)(message)
