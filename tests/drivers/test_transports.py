"""Tests for Phase 3A-1 transports: TcpSocketTransport, SerialScpiTransport, FakeScpiTransport, VisaTransport."""
from __future__ import annotations

import socket
import sys
import threading
import time

import pytest

import metrideck.transport as transport_module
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
                        try:
                            while b"\n" in buf:
                                line, buf = buf.split(b"\n", 1)
                                cmd = line.decode("ascii", errors="replace").strip()
                                reply = handler(cmd)
                                if reply == "__CLOSE__":
                                    return
                                if reply is not None:
                                    conn.sendall(reply)
                        except OSError:
                            break                   # this client has gone: on to the next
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


# ---- what was sent and not delivered when a connection ends (a pulled cable, a network that is down) ----------------
@pytest.fixture
def deaf():
    """An open connection to an instrument that takes nothing for now: what is sent waits on this computer, as it does
    while the network is down. Returns the transport and `arrives()`: everything that comes out at the other end."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    transport = TcpSocketTransport.open("127.0.0.1:%d" % listener.getsockname()[1], timeout_ms=200)
    peer, _ = listener.accept()
    peer.settimeout(5)
    transport.write("x" * 60000)

    def arrives() -> bytes:
        got = b""
        try:
            while chunk := peer.recv(65536):
                got += chunk
        except ConnectionError:
            pass
        return got
    yield transport, arrives
    transport.close()
    peer.close()
    listener.close()


def test_a_command_is_taken_back_when_its_connection_fails(deaf):
    """The system would go on sending it for some 20 s: an ON would take effect long after everybody has given it up."""
    transport, arrives = deaf
    transport.write("OUTPut CH1,ON")
    with pytest.raises(ScopeTimeout):
        transport.query("SYSTem:STATus?")
    assert transport.lost
    transport.close()
    assert b"OUTPut CH1,ON" not in arrives()


def test_the_last_command_before_a_close_is_delivered(deaf):
    transport, arrives = deaf
    transport.write("OUTPut CH3,OFF")
    transport.close()
    assert arrives().endswith(b"OUTPut CH3,OFF\n")


def test_a_command_is_taken_back_when_its_program_dies(deaf):
    """Nobody closes the connection then: the system does."""
    transport, arrives = deaf
    transport.write("OUTPut CH1,ON")
    transport._sock.close()
    assert b"OUTPut CH1,ON" not in arrives()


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
            self.answers: list[bytes] = []      # the next commands', which arrive once they are sent

        def open(self) -> None:
            events.append(f"open:{self.port}:{self.baudrate}:dtr={self.dtr}")

        def reset_input_buffer(self) -> None:
            events.append("reset_input_buffer")
            self._rx.clear()

        def write(self, data: bytes) -> int:
            if self._fail_write_timeout:
                raise TimeoutError("write timeout")
            events.append(f"write:{data.decode('ascii', errors='replace').strip()}")
            if data == b"*IDN?\n":
                self._rx.extend(b"ACME,M1,1,V1\n")
            elif self.answers:
                self._rx.extend(self.answers.pop(0))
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
    ser.answers = [b"3.301\n"]
    assert tr.query("MEAS1?") == "3.301"

    # Partial line without EOL MUST raise ScopeTimeout and reset buffer (M3)
    ser.answers = [b"3.30"]
    with pytest.raises(ScopeTimeout):
        tr.query("MEAS1?")
    assert events.count("reset_input_buffer") >= 2

    # Binary IEEE-488.2 block with trailing newline over serial does not desync next ASCII query (#3)
    ser.answers = [b"#14ABCD\n", b"3.302\n"]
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
            return b"#14\x01\x02\x03\x04"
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


# ---- a late answer never becomes the answer to the next question ------------------------------------------

class _SlowSerial:
    """A serial instrument whose output is on. Its answer to the first command is "0" and comes `late` seconds
    after that command's timeout (None: never); it answers everything after that in order, as they do."""

    IDN = b"OWON,SPE6103,1234,V1.0\n"

    def __init__(self, late: float | None, *, first: bytes = b"0\n", knows_idn: bool = True) -> None:
        self.timeout = self.write_timeout = 1.0
        self.late, self.first, self.knows_idn = late, first, knows_idn
        self.sent: list[bytes] = []
        self._rx = bytearray()
        self._due: list[tuple[float, bytes]] = []

    def open(self) -> None: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...

    def reset_input_buffer(self) -> None:
        self._arrive()
        self._rx.clear()

    def write(self, data: bytes) -> int:
        self.sent.append(data)
        now = time.monotonic()
        if len(self.sent) == 1:
            if self.late is not None:
                self._due.append((now + self.timeout + self.late, self.first))
        elif data == b"*IDN?\n":
            if self.knows_idn:
                self._answer(now, self.IDN)
        elif b"?" in data:
            self._answer(now, b"1\n")
        return len(data)

    def _answer(self, now: float, reply: bytes) -> None:
        self._due.append((max([now] + [at for at, _ in self._due]), reply))

    def _arrive(self) -> None:
        now = time.monotonic()
        while self._due and self._due[0][0] <= now:
            self._rx += self._due.pop(0)[1]

    def read(self, n: int = 1) -> bytes:
        end = time.monotonic() + self.timeout
        while True:
            self._arrive()
            if self._rx or time.monotonic() >= end:
                out = bytes(self._rx[:n])
                del self._rx[:n]
                return out
            time.sleep(0.002)

    def read_until(self, eol: bytes = b"\n") -> bytes:
        out = b""
        while not out.endswith(eol):
            byte = self.read(1)
            if not byte:
                break
            out += byte
        return out


def _slow_serial(monkeypatch, late: float | None, **kw) -> tuple[SerialScpiTransport, _SlowSerial]:
    port = _SlowSerial(late, **kw)
    monkeypatch.setitem(sys.modules, "serial", type("M", (), {"Serial": staticmethod(lambda: port)}))
    tr = SerialScpiTransport.open("COM9", timeout_ms=100)
    with pytest.raises(ScopeTimeout):
        tr.query("VOLT?")
    tr.timeout_ms = 2000
    return tr, port


@pytest.mark.parametrize("late", [0.03, 0.1, 0.6, 1.2, None])
def test_serial_late_reply_is_not_taken_for_the_next_answer(monkeypatch, late):
    tr, _port = _slow_serial(monkeypatch, late)
    assert tr.query("OUTP?") == "1", "0 is the late answer to VOLT?"
    assert tr.query("OUTP?") == "1"


def test_serial_a_late_identity_is_not_taken_for_an_answer_either(monkeypatch):
    tr, _port = _slow_serial(monkeypatch, 0.6, first=_SlowSerial.IDN)
    assert [tr.query("OUTP?"), tr.query("OUTP?"), tr.query("OUTP?")] == ["1", "1", "1"]


def test_serial_without_proof_of_being_in_step_there_is_no_answer(monkeypatch):
    tr, _port = _slow_serial(monkeypatch, None, knows_idn=False)
    tr.timeout_ms = 200
    with pytest.raises(ScopeTimeout, match="cannot tell"):
        tr.query("OUTP?")
    with pytest.raises(ScopeTimeout, match="cannot tell"):
        tr.query("OUTP?")


def test_serial_an_off_does_not_wait_for_a_late_reply(monkeypatch):
    tr, port = _slow_serial(monkeypatch, None, knows_idn=False)
    t0 = time.monotonic()
    tr.write("OUTP OFF")
    assert time.monotonic() - t0 < 1            # (a question waits 2 s)
    assert port.sent[-1] == b"OUTP OFF\n"


def test_tcp_connection_is_dropped_when_a_read_is_interrupted():
    class _Interrupted:
        def sendall(self, data: bytes) -> None: ...
        def close(self) -> None: ...

        def recv(self, _n: int) -> bytes:
            raise KeyboardInterrupt

    tr = TcpSocketTransport("127.0.0.1", 5025)
    tr._sock = _Interrupted()
    with pytest.raises(KeyboardInterrupt):
        tr.query("OUTP?")
    assert tr.lost and tr._sock is None


# ---- serial: an answer that comes too late, whatever made it late -------------------------------------------

class _LatePort:
    """A serial port of an instrument that answers every query in order. `late`: the next answers that come only
    once a later command is sent."""

    def __init__(self) -> None:
        self.identity = b"OWON,SPE6103,1,V1\n"
        self.on = True
        self.timeout = 0.01
        self.waiting: list = []             # bytes, or an exception to raise instead of reading
        self.held: list[bytes] = []
        self.late = 0
        self.fail_write: BaseException | None = None
        self.sent: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.sent.append(data)
        self.waiting += self.held
        self.held = []
        cmd = data.strip()
        if cmd in (b"OUTP ON", b"OUTP OFF"):
            self.on = cmd.endswith(b"ON")
        reply = {b"*IDN?": self.identity, b"OUTP?": b"1\n" if self.on else b"0\n", b"MEAS?": b"0\n"}.get(cmd)
        if reply is not None:
            (self.held if self.late > 0 else self.waiting).append(reply)
            self.late -= 1
        if self.fail_write is not None:
            fail, self.fail_write = self.fail_write, None
            raise fail

    def flush(self) -> None: ...

    def close(self) -> None: ...

    def reset_input_buffer(self) -> None: ...

    def read_until(self, _eol: bytes) -> bytes:
        if not self.waiting:
            return b""
        item = self.waiting.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _serial_on(port: _LatePort, name: str = "COM77") -> SerialScpiTransport:
    link = SerialScpiTransport(name, timeout_ms=10)
    link._in_step_pause_s = 0
    link._opened(port)
    return link


@pytest.fixture(autouse=True)
def _no_suspects():
    transport_module._SUSPECT_PORTS.clear()
    yield
    transport_module._SUSPECT_PORTS.clear()


@pytest.mark.parametrize("ask", ["query", "query_binary"])
def test_serial_a_query_whose_write_timed_out_may_still_be_answered(ask):
    port = _LatePort()
    link = _serial_on(port)
    port.late, port.fail_write = 1, TimeoutError("write timeout")
    with pytest.raises(ScopeTimeout):
        getattr(link, ask)("MEAS?")
    assert link.query("OUTP?") == "1", "not the 0 that MEAS? was answered with"


@pytest.mark.parametrize("how", ["timeout", "Ctrl+C"])
def test_serial_a_late_answer_is_not_taken_for_one_on_the_connection_opened_next(how):
    port = _LatePort()
    link = _serial_on(port)
    assert link.query("*IDN?")
    port.late = 1
    if how == "Ctrl+C":
        port.waiting.append(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt if how == "Ctrl+C" else ScopeTimeout):
        link.query("MEAS?")
    link.close()
    again = _serial_on(port)
    again.write("OUTP ON")
    assert again.query("OUTP?") == "1"


def test_serial_another_instrument_on_the_port_is_not_talked_to():
    port = _LatePort()
    link = _serial_on(port)
    assert link.query("*IDN?")
    port.late = 1
    with pytest.raises(ScopeTimeout):
        link.query("MEAS?")
    port.identity = b"KORAD,KA3005P,2,V5\n"
    with pytest.raises(DsoError, match="KORAD"):
        link.query("OUTP?")
    assert link.lost
    link.close()
    assert _serial_on(port).query("OUTP?") == "1", "opened again: that is a new start, with the new instrument"


def test_serial_a_port_that_does_not_say_who_is_there_is_closed_again(monkeypatch):
    closed = []

    class _Deaf(_LatePort):
        def open(self) -> None: ...
        def write(self, data: bytes) -> None: ...

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setitem(sys.modules, "serial", type("M", (), {"Serial": staticmethod(_Deaf)}))
    with pytest.raises(ScopeTimeout):
        SerialScpiTransport.open("COM9", timeout_ms=10, query_idn=True)
    assert closed, "or no other program can use the port"
