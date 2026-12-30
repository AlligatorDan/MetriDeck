"""Bytes over a serial port and over TCP. No real port is ever opened: `loop://` is pyserial's own loopback."""
from __future__ import annotations

import builtins
import socket
import threading
import time

import pytest

from metrideck.auxio.stream import SerialStream, TcpStream, open_stream
from metrideck.errors import DsoError, ExchangeFailed

from .rig import profile


class Server:
    """A TCP server on this computer, for one client."""

    def __init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.address = f"tcp://127.0.0.1:{self.listener.getsockname()[1]}"
        self.conn: socket.socket | None = None
        self.got = threading.Event()

    def accept(self) -> socket.socket:
        self.conn, _ = self.listener.accept()
        self.conn.settimeout(5)
        return self.conn

    def close(self) -> None:
        for s in (self.conn, self.listener):
            if s is not None:
                s.close()


@pytest.fixture
def server():
    s = Server()
    yield s
    s.close()


@pytest.fixture
def tcp(server):
    stream = open_stream(profile(connection="tcp"), server.address)
    server.accept()
    yield stream
    stream.close()


def test_a_serial_port():
    port = pytest.importorskip("serial")
    assert port
    stream = open_stream(profile(), "loop://")
    assert isinstance(stream, SerialStream)
    stream.write(b"ID?\n")
    assert stream.read(1.0) == b"ID?\n"
    t = time.perf_counter()
    assert stream.read(0.1) == b"" and 0.05 < time.perf_counter() - t < 1.0
    t = time.perf_counter()
    for _ in range(50):
        assert stream.read(0) == b""                # looked at before every command: it must not wait
    assert time.perf_counter() - t < 2              # (50 times 0.1 s if it did)
    stream.close()
    with pytest.raises(ExchangeFailed) as e:
        stream.write(b"x")
    assert e.value.kind == "lost"


def test_a_serial_port_that_fails(monkeypatch):
    serial = pytest.importorskip("serial")
    stream = open_stream(profile(), "loop://")

    def gone(*_args):
        raise serial.SerialException("ClearCommError failed")
    monkeypatch.setattr(stream._port, "read", gone)
    monkeypatch.setattr(stream._port, "write", gone)
    for use in (lambda: stream.read(0.1), lambda: stream.write(b"x")):
        with pytest.raises(ExchangeFailed, match="ClearCommError") as e:
            use()
        assert e.value.kind == "lost"


def test_a_serial_port_that_is_not_there():
    pytest.importorskip("serial")
    with pytest.raises(ExchangeFailed, match="could not open.*no-such-port") as e:
        open_stream(profile(), "/dev/no-such-port")
    assert e.value.kind == "lost"


def test_the_settings_of_the_port():
    pytest.importorskip("serial")
    stream = open_stream(profile(parity="even", stopbits=2, dtr=False), "loop://")
    port = stream._port
    assert (port.baudrate, port.parity, port.stopbits, port.dtr) == (115200, "E", 2, False)
    stream.close()


def test_without_pyserial_it_says_what_to_install(monkeypatch):
    real = builtins.__import__

    def no_serial(name, *args, **kwargs):
        if name == "serial":
            raise ImportError(name)
        return real(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", no_serial)
    with pytest.raises(DsoError, match=r'pip install "metrideck\[io\]"'):
        open_stream(profile(), "COM250")


def test_a_network_connection(server, tcp):
    assert isinstance(tcp, TcpStream)
    tcp.write(b"ID?\n")
    assert server.conn.recv(100) == b"ID?\n"
    server.conn.sendall(b"bench-fixture\n")
    assert tcp.read(5.0) == b"bench-fixture\n"
    t = time.perf_counter()
    assert tcp.read(0.1) == b"" and 0.05 < time.perf_counter() - t < 1.0


def test_a_board_that_closes_the_connection(server, tcp):
    server.conn.close()
    with pytest.raises(ExchangeFailed, match="closed the connection") as e:
        tcp.read(5.0)
    assert e.value.kind == "lost"
    with pytest.raises(ExchangeFailed) as e:
        for _ in range(100):
            tcp.write(b"x")
            time.sleep(0.01)
    assert e.value.kind == "lost"


def test_nobody_there():
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    with pytest.raises(ExchangeFailed, match=f"could not connect.*{port}") as e:
        open_stream(profile(connection="tcp"), f"tcp://127.0.0.1:{port}")
    assert e.value.kind == "lost"


def test_what_was_not_delivered_is_thrown_away_at_the_end(server, tcp):
    """Else an ON that was given up would arrive once the cable is back."""
    tcp.close()
    with pytest.raises(ConnectionResetError):       # and not an orderly end, before which the system still delivers
        server.conn.recv(100)
