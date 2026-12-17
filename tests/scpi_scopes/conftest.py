"""Shared loopback TCP server fixture for LAN oscilloscope driver tests."""
from __future__ import annotations

import socket
import threading

import pytest


class LoopbackScpiServer:
    """Real loopback TCP socket server backed by a FakeSiglentHD / FakeRigolDHO handler."""

    def __init__(self, handler, *, silent_cmds: set[str] | None = None) -> None:
        self._handler = handler
        self._silent_cmds = {c.upper() for c in (silent_cmds or set())}
        self.received: list[str] = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(4)
        self._srv.settimeout(0.1)
        self._stop = threading.Event()
        self._clients: list[socket.socket] = []
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def __enter__(self) -> "LoopbackScpiServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._stop.set()
        for c in list(self._clients):
            try:
                c.close()
            except OSError:
                pass
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._clients.append(conn)
            threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()

    def _serve_client(self, conn: socket.socket) -> None:
        conn.settimeout(0.1)
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf.extend(data)
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    line = bytes(buf[:idx]).decode("ascii", errors="replace").strip()
                    del buf[: idx + 1]
                    if not line:
                        continue
                    self.received.append(line)
                    if line.upper() in self._silent_cmds:
                        continue
                    reply = self._handler(line)
                    if reply is None:
                        continue
                    if isinstance(reply, bytes):
                        conn.sendall(reply + b"\n")
                    else:
                        conn.sendall((str(reply) + "\n").encode("ascii"))
        finally:
            try:
                conn.close()
            except OSError:
                pass


@pytest.fixture
def loopback_scpi_server():
    return LoopbackScpiServer
