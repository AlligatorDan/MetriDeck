"""Bytes to and from an I/O board, over a serial port or TCP. Whatever breaks is an `ExchangeFailed(kind="lost")`."""
from __future__ import annotations

import contextlib
import os
import select
import socket
import struct
import time
from typing import Any, Protocol

from ..errors import DsoError, ExchangeFailed
from ..transport import parse_tcp_address
from .profile import IoProfile, Settings

_SERIAL_SLICE_S = 0.02          # how long one read of the port waits; setting it anew each time would touch the port
_CONNECT_S = 3.0
_CHUNK = 65536


class Stream(Protocol):
    def write(self, data: bytes) -> None: ...

    def read(self, timeout: float) -> bytes:
        """What has come, waiting for it `timeout` seconds at most; `b""` if nothing has."""

    def close(self) -> None: ...


def _lost(why: str) -> ExchangeFailed:
    return ExchangeFailed(why, kind="lost")


class SerialStream:
    def __init__(self, port: str, settings: Settings) -> None:
        try:
            import serial
        except ImportError:
            raise DsoError('serial ports need pyserial: pip install "metrideck[io]"') from None
        self.name = port
        self._errors = (serial.SerialException, OSError, ValueError, TypeError)     # (the last two: closed meanwhile)
        options: dict[str, Any] = {"exclusive": True} if os.name == "posix" and port.startswith("/dev/") else {}
        try:
            self._port = serial.serial_for_url(
                port, do_not_open=True, baudrate=settings.baudrate, parity=settings.parity[0].upper(),
                stopbits=settings.stopbits, timeout=_SERIAL_SLICE_S, write_timeout=1.0, **options)
            if settings.dtr is not None:
                self._port.dtr = settings.dtr
            self._port.open()
        except self._errors as exc:
            raise _lost(f"could not open {port}: {exc}") from exc

    def write(self, data: bytes) -> None:
        try:
            self._port.write(data)
        except self._errors as exc:
            raise _lost(f"{self.name}: {exc}") from exc

    def read(self, timeout: float) -> bytes:
        until = time.perf_counter() + timeout
        try:
            if timeout <= 0 and not self._port.in_waiting:
                return b""
            while True:
                data = self._port.read(max(1, self._port.in_waiting))
                if data or time.perf_counter() >= until:
                    return data
        except self._errors as exc:
            raise _lost(f"{self.name}: {exc}") from exc

    def close(self) -> None:
        with contextlib.suppress(*self._errors):
            self._port.close()


class TcpStream:
    def __init__(self, address: str, *, default_port: int) -> None:
        host, port = parse_tcp_address(address, default_port=default_port)
        self.name = f"{host}:{port}"
        try:
            self._sock = socket.create_connection((host, port), timeout=_CONNECT_S)
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # At its end, what has not been delivered is thrown away. The system would go on sending it for some 20 s,
            # and an ON that was given up would arrive once the cable is back.
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii",
                                                                                   1, 0))
            self._sock.settimeout(1.0)
        except OSError as exc:
            raise _lost(f"could not connect to {self.name}: {exc}") from exc

    def write(self, data: bytes) -> None:
        try:
            self._sock.sendall(data)
        except OSError as exc:
            raise _lost(f"{self.name}: {exc}") from exc

    def read(self, timeout: float) -> bytes:
        try:
            if not select.select([self._sock], [], [], max(0.0, timeout))[0]:
                return b""
            data = self._sock.recv(_CHUNK)
        except (OSError, ValueError) as exc:        # (ValueError: closed meanwhile)
            raise _lost(f"{self.name}: {exc}") from exc
        if not data:
            raise _lost(f"{self.name}: the board closed the connection")
        return data

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()


def open_stream(profile: IoProfile, endpoint: str) -> Stream:
    if profile.connection.endswith("tcp"):
        return TcpStream(endpoint, default_port=profile.settings.default_port or 5025)
    return SerialStream(endpoint, profile.settings)
