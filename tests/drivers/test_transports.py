"""Tests for Phase 3A-1 transports: TcpSocketTransport, SerialScpiTransport, FakeScpiTransport, VisaTransport."""
from __future__ import annotations

import socket
import sys
import threading
import time

import pytest

from metrideck.errors import DsoError, ProtocolError, ScopeTimeout
from metrideck.transport import (
    FakeScpiTransport,
    SerialScpiTransport,
    TcpSocketTransport,
    VisaTransport,
    format_tcp_address,
    parse_ieee_block,
    parse_tcp_address,
)


# ---- Address and IEEE-488.2 block parsing --------------------------------------------------------

def test_parse_tcp_address_variants_and_ipv6_roundtrip():
    assert parse_tcp_address("192.168.1.50:5025") == ("192.168.1.50", 5025)
    assert parse_tcp_address("tcp://192.168.1.50:5025") == ("192.168.1.50", 5025)
    assert parse_tcp_address("TCP://scope.local:5555") == ("scope.local", 5555)
    assert parse_tcp_address("192.168.1.50") == ("192.168.1.50", 5025)
    assert parse_tcp_address("192.168.1.50", default_port=5555) == ("192.168.1.50", 5555)
    assert parse_tcp_address("[::1]:5025") == ("::1", 5025)
    assert parse_tcp_address("tcp://[::1]:5555") == ("::1", 5555)
    # Round-trip IPv6 formatting (L3)
    formatted = format_tcp_address("::1", 5025)
    assert formatted == "tcp://[::1]:5025"
    assert parse_tcp_address(formatted) == ("::1", 5025)


@pytest.mark.parametrize("bad", ["", "   ", ":5025", "host:0", "host:70000", "host:notaport", "[::1"])
def test_parse_tcp_address_rejects_invalid(bad):
    with pytest.raises(ValueError):
        parse_tcp_address(bad)


def test_parse_ieee_block_definite_and_indefinite():
    assert parse_ieee_block(b"#15hello\n") == b"hello"
    assert parse_ieee_block(b"C1:WF DAT2,#2100123456789\r\n") == b"0123456789"
    assert parse_ieee_block(b"#0abc123\n") == b"abc123"


def test_parse_ieee_block_errors():
    with pytest.raises(DsoError):
        parse_ieee_block(b"no hash header")
    with pytest.raises(DsoError):
        parse_ieee_block(b"#19short")
    with pytest.raises(DsoError):
        parse_ieee_block(b"#X123")


# ---- Loopback TcpSocketTransport -----------------------------------------------------------------

def _start_loopback_scpi_server(handler):
    """Run a tiny loopback TCP SCPI server; returns `(host, port, stop_event, thread)`."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(0.2)
    host, port = srv.getsockname()
    stop = threading.Event()

    def serve() -> None:
        try:
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                with conn:
                    conn.settimeout(2.0)
                    buf = b""
                    while not stop.is_set():
                        try:
                            chunk = conn.recv(4096)
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            cmd = line.decode("ascii", errors="replace").strip()
                            reply = handler(cmd)
                            if reply == "__CLOSE__":
                                return
                            if reply is not None:
                                try:
                                    conn.sendall(reply)
                                except OSError:
                                    return
        finally:
            srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    return host, port, stop, t


def test_tcp_socket_transport_line_binary_prefixed_and_eof():
    seen: list[str] = []

    def handler(cmd: str) -> bytes | str | None:
        seen.append(cmd)
        if cmd == "*IDN?":
            return b"SIGLENT,SPD3303X,SN001,1.01\n"
        if cmd == "BIN?":
            payload = bytes(range(16))
            header = f"#2{len(payload):02d}".encode("ascii")
            return header + payload + b"\n"
        if cmd == "PREFIXBIN?":
            # Siglent-style ASCII prefix + embedded 0x0A newline inside payload (L1)
            payload = b"ab\ncde"
            return b"C1:WF DAT2,#16" + payload + b"\n"
        if cmd == "BADLEN?":
            return b"#2XXhello\n"
        if cmd == "DROP?":
            return "__CLOSE__"
        return None

    host, port, stop, thread = _start_loopback_scpi_server(handler)
    try:
        t = TcpSocketTransport.open(f"tcp://{host}:{port}", timeout_ms=400, query_idn=True)
        try:
            assert t.identity == "SIGLENT,SPD3303X,SN001,1.01"
            t.write("CH1:VOLTage 5.0")
            assert t.query_binary("BIN?") == bytes(range(16))
            assert t.query_binary("PREFIXBIN?") == b"ab\ncde"
            assert "CH1:VOLTage 5.0" in seen

            with pytest.raises(ProtocolError):
                t.query_binary("BADLEN?")
            assert t.lost is True

            # Reconnect explicitly on a fresh socket for EOF test
            t2 = TcpSocketTransport.open(f"tcp://{host}:{port}", timeout_ms=400)
            try:
                with pytest.raises(DsoError, match="closed"):
                    t2.query("DROP?")
                assert t2.lost is True
            finally:
                t2.close()
        finally:
            t.close()
    finally:
        stop.set()
        thread.join(timeout=2.0)


def test_tcp_timeout_drops_socket_so_late_reply_cannot_poison_next_query():
    """H1: After a timeout, a late reply on the old connection must never be read by the next query."""
    def handler(cmd: str) -> bytes | None:
        if cmd == "LATE?":
            time.sleep(0.25)
            return b"STALE_LATE_REPLY\n"
        if cmd == "GOOD?":
            return b"FRESH_OK\n"
        return None

    host, port, stop, thread = _start_loopback_scpi_server(handler)
    try:
        t = TcpSocketTransport.open(f"tcp://{host}:{port}", timeout_ms=100)
        try:
            with pytest.raises(ScopeTimeout):
                t.query("LATE?")
            assert t.lost is True
            # Next query reconnects cleanly on a fresh socket and gets FRESH_OK, never STALE_LATE_REPLY.
            t.timeout_ms = 500
            assert t.query("GOOD?") == "FRESH_OK"
        finally:
            t.close()
    finally:
        stop.set()
        thread.join(timeout=2.0)


def test_tcp_close_is_terminal_and_never_reconnects():
    """H5: Once close() is called, the transport must refuse further I/O rather than silently reconnecting."""
    host, port, stop, thread = _start_loopback_scpi_server(lambda cmd: b"OK\n")
    try:
        t = TcpSocketTransport.open(f"tcp://{host}:{port}", timeout_ms=400)
        assert t.query("*IDN?") == "OK"
        t.close()
        with pytest.raises(DsoError, match="closed"):
            t.query("*IDN?")
        with pytest.raises(DsoError, match="closed"):
            t.connect()
    finally:
        stop.set()
        thread.join(timeout=2.0)


def test_tcp_socket_transport_unreachable_raises_dso_error():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    _, unused_port = probe.getsockname()
    probe.close()
    with pytest.raises(DsoError):
        TcpSocketTransport.open(f"tcp://127.0.0.1:{unused_port}", timeout_ms=300)


# ---- SerialScpiTransport (mocked pyserial, M3) ---------------------------------------------------

def test_serial_scpi_transport_partial_line_timeout_dtr_and_binary(monkeypatch):
    events: list[str] = []

    class _FakeSerial:
        def __init__(self) -> None:
            self.port = ""
            self.baudrate = 9600
            self.timeout = 1.0
            self.write_timeout = 1.0
            self.dtr = False
            self._rx = bytearray()
            self._fail_write_timeout = False

        def open(self) -> None:
            events.append(f"open:{self.port}:{self.baudrate}:dtr={self.dtr}")

        def reset_input_buffer(self) -> None:
            events.append("reset_input_buffer")
            self._rx.clear()

        def write(self, data: bytes) -> int:
            if self._fail_write_timeout:
                raise TimeoutError("write timeout")
            events.append(f"write:{data.decode('ascii', errors='replace').strip()}")
            return len(data)

        def flush(self) -> None:
            pass

        def read_until(self, eol: bytes = b"\n") -> bytes:
            idx = self._rx.find(eol)
            if idx >= 0:
                out = bytes(self._rx[:idx + len(eol)])
                del self._rx[:idx + len(eol)]
                return out
            out = bytes(self._rx)
            self._rx.clear()
            return out

        def read(self, n: int = 1) -> bytes:
            out = bytes(self._rx[:n])
            del self._rx[:n]
            return out

        def close(self) -> None:
            events.append("close")

    created: list[_FakeSerial] = []

    class _FakeSerialModule:
        @staticmethod
        def Serial():
            s = _FakeSerial()
            created.append(s)
            return s

    monkeypatch.setitem(sys.modules, "serial", _FakeSerialModule)

    tr = SerialScpiTransport.open("COM9", baudrate=115200, timeout_ms=500, dtr=True)
    ser = created[-1]
    assert "open:COM9:115200:dtr=True" in events
    assert "reset_input_buffer" in events

    # Complete line works
    ser._rx.extend(b"3.301\n")
    assert tr.query("MEAS1?") == "3.301"

    # Partial line without EOL MUST raise ScopeTimeout and reset buffer (M3)
    ser._rx.extend(b"3.30")
    with pytest.raises(ScopeTimeout):
        tr.query("MEAS1?")
    assert events.count("reset_input_buffer") >= 2

    # Binary IEEE-488.2 block with trailing newline over serial does not desync next ASCII query (#3)
    ser._rx.extend(b"#14ABCD\n3.302\n")
    assert tr.query_binary("BIN?") == b"ABCD"
    assert tr.query("MEAS1?") == "3.302"

    # Write timeout raises ScopeTimeout
    ser._fail_write_timeout = True
    with pytest.raises(ScopeTimeout):
        tr.write("CONF:VOLT:DC")
    ser._fail_write_timeout = False

    # Close is terminal (H5)
    tr.close()
    assert "close" in events
    with pytest.raises(DsoError, match="closed"):
        tr.query("*IDN?")


# ---- FakeScpiTransport ---------------------------------------------------------------------------

def test_fake_scpi_transport_records_commands_and_binary():
    def responder(cmd: str):
        if cmd == "*IDN?":
            return "TEST,FAKE,0001,1.0"
        if cmd == "MEAS?":
            return "3.301"
        if cmd == "DATA?":
            return b"\x01\x02\x03\x04"
        return None

    t = FakeScpiTransport(responder)
    assert t.query("*IDN?") == "TEST,FAKE,0001,1.0"
    assert t.query("MEAS?") == "3.301"
    assert t.query_binary("DATA?") == b"\x01\x02\x03\x04"
    t.write("OUTP ON")
    assert t.commands == ["*IDN?", "MEAS?", "DATA?", "OUTP ON"]
    assert t.closed is False
    t.close()
    assert t.closed is True


# ---- VisaTransport backend selection & InstrumentSlot attrs (M1, M2) -----------------------------

def test_visa_transport_backend_selection_and_slot_attributes(monkeypatch):
    import metrideck.transport as tr_mod

    calls: list[str] = []
    libusb_calls: list[bool] = []
    monkeypatch.setattr(tr_mod, "_prepare_libusb", lambda: libusb_calls.append(True))

    class _FakeInst:
        resource_name = "TCPIP0::192.168.1.50::INSTR"
        timeout = 0
        read_termination = None
        write_termination = None

        def read_raw(self) -> bytes:
            return b"MOCK,IDN,1,1\n"

        def write(self, cmd: str) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeRM:
        def __init__(self, backend: str = "") -> None:
            calls.append(backend)

        def list_resources(self) -> tuple[str, ...]:
            return ("USB0::0x049F::0x505A::SN::INSTR", "TCPIP0::192.168.1.50::INSTR")

        def open_resource(self, resource: str) -> _FakeInst:
            return _FakeInst()

        def close(self) -> None:
            pass

    class _FakePyVisa:
        ResourceManager = _FakeRM

    monkeypatch.setitem(sys.modules, "pyvisa", _FakePyVisa)

    # backend="auto" prepares libusb EVEN WHEN ResourceManager() succeeds silently (M2)
    vt = VisaTransport.open(
        resource="TCPIP0::192.168.1.50::INSTR",
        backend="auto",
        eol="\n",
        query_idn=True,
    )
    try:
        assert libusb_calls, "auto backend must prepare libusb for silent pyvisa-py fallback"
        assert vt.identity == "MOCK,IDN,1,1"
        assert vt.lost is False
        assert vt._res.read_termination == "\n"
        assert vt.query("*IDN?") == "MOCK,IDN,1,1"
    finally:
        vt.close()
    with pytest.raises(DsoError, match="closed"):
        vt.query("*IDN?")
