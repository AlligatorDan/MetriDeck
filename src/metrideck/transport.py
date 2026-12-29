"""Transports: USB/VISA, raw TCP sockets, serial SCPI, and deterministic fake transports.

Everything above talks to the `Transport` protocol (zero Qt/PySide6 dependencies).
"""
from __future__ import annotations

import contextlib
import os
import socket
import struct
import time
import warnings
from collections.abc import Callable
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import urlparse

from .errors import DsoError, ProtocolError, ScopeNotFound, ScopeTimeout
from .hardware import RESOURCE_MARKER


@runtime_checkable
class Transport(Protocol):
    timeout_ms: int

    def write(self, cmd: str) -> None: ...

    def write_raw(self, data: bytes) -> None: ...

    def read_raw(self) -> bytes: ...

    def query(self, cmd: str) -> str: ...

    def close(self) -> None: ...


_libusb_ready = False


def _prepare_libusb() -> None:
    """pyvisa-py can't find libusb-1.0.dll on Windows; load it once so pyusb caches it."""
    global _libusb_ready
    if _libusb_ready:
        return
    import libusb_package
    import usb.backend.libusb1

    usb.backend.libusb1.get_backend(find_library=libusb_package.find_library)
    _libusb_ready = True


class VisaTransport:
    """USBTMC / VISA transport over NI-VISA or pyvisa-py."""

    def __init__(self, resource, timeout_ms: int = 3000):
        self._res = resource
        self.resource_name: str = resource.resource_name
        self.identity: str | None = None
        self.lost: bool = False
        self._closed: bool = False
        self.timeout_ms = timeout_ms

    @property
    def timeout_ms(self) -> int:
        return self._timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self._timeout_ms = int(value)
        self._res.timeout = int(value)

    @staticmethod
    def _resource_manager(backend: Literal["py", "ni", "auto"] = "py"):
        import pyvisa

        if backend == "ni":
            return pyvisa.ResourceManager()
        if backend == "auto":
            # Prepare libusb unconditionally so if pyvisa silently falls back to pyvisa-py
            # (which recent pyvisa versions do without raising), USB enumeration still works.
            try:
                _prepare_libusb()
            except Exception:  # noqa: BLE001 - optional when pure NI-VISA or TCP-only
                pass
            warnings.filterwarnings("ignore", module="pyvisa_py")
            try:
                return pyvisa.ResourceManager()
            except Exception:  # noqa: BLE001 - fall back to pyvisa-py when IVI VISA is absent
                pass
        _prepare_libusb()
        warnings.filterwarnings("ignore", module="pyvisa_py")
        return pyvisa.ResourceManager("@py")

    @staticmethod
    def list_resources(*, backend: Literal["py", "ni", "auto"] = "py", filter_hantek: bool = True) -> list[str]:
        rm = VisaTransport._resource_manager(backend)
        resources = list(rm.list_resources())
        return [r for r in resources if RESOURCE_MARKER in r] if filter_hantek else resources

    @classmethod
    def open(
        cls,
        resource: str | None = None,
        timeout_ms: int = 3000,
        *,
        backend: Literal["py", "ni", "auto"] = "py",
        eol: str | None = None,
        query_idn: bool = False,
    ) -> "VisaTransport":
        rm = cls._resource_manager(backend)
        if resource is None:
            found = [r for r in rm.list_resources() if RESOURCE_MARKER in r]
            if not found:
                raise ScopeNotFound(
                    "no Hantek DSO2000 scope found on USB (is it plugged in directly, "
                    "and is the WinUSB driver installed with Zadig?)")
            resource = found[0]
        try:
            res = rm.open_resource(resource)
        except Exception as e:  # noqa: BLE001 - pyvisa raises several types here
            raise ScopeNotFound(f"could not open {resource}: {e}") from e
        if eol is not None:
            try:
                res.read_termination = eol
                res.write_termination = eol
            except Exception:  # noqa: BLE001 - some mocked resources disallow setting terminations
                pass
        tr = cls(res, timeout_ms)
        if query_idn:
            try:
                tr.identity = tr.query("*IDN?")
            except BaseException:
                tr.close()
                raise
        return tr

    def _wrap(self, fn, *args):
        import pyvisa

        if self._closed:
            raise DsoError(f"{self.resource_name} is closed")
        try:
            return fn(*args)
        except pyvisa.errors.VisaIOError as e:
            if e.error_code == pyvisa.constants.StatusCode.error_timeout:
                self._try_clear()
                raise ScopeTimeout(f"instrument did not answer within {self.timeout_ms} ms") from e
            self.lost = True
            raise DsoError(f"VISA I/O error on {self.resource_name}: {e}") from e
        except Exception as e:  # noqa: BLE001 - pyusb errors on unplug
            if isinstance(e, DsoError):
                raise
            self.lost = True
            raise DsoError(f"VISA I/O error on {self.resource_name}: {e}") from e

    def _try_clear(self) -> None:
        try:
            self._res.clear()
        except Exception:  # noqa: BLE001
            pass

    def write(self, cmd: str) -> None:
        self._wrap(self._res.write, cmd)

    def write_raw(self, data: bytes) -> None:
        self._wrap(self._res.write_raw, data)

    def read_raw(self) -> bytes:
        return self._wrap(self._res.read_raw)

    def query(self, cmd: str) -> str:
        self.write(cmd)
        return self.read_raw().decode("ascii", errors="replace").strip()

    def query_binary(self, cmd: str) -> bytes:
        self.write(cmd)
        prev_term = getattr(self._res, "read_termination", None)
        if prev_term is not None:
            try:
                self._res.read_termination = None
            except Exception:  # noqa: BLE001
                prev_term = None
        try:
            raw = self.read_raw()
        finally:
            if prev_term is not None:
                try:
                    self._res.read_termination = prev_term
                except Exception:  # noqa: BLE001
                    pass
        return parse_ieee_block(raw)

    def close(self) -> None:
        self._closed = True
        try:
            self._res.close()
        except Exception:  # noqa: BLE001
            pass


def parse_tcp_address(address: str, default_port: int = 5025) -> tuple[str, int]:
    """Parse `tcp://host:port` (or `host:port` / `tcp://host`) into `(host, port)`."""
    raw = str(address or "").strip()
    if not raw:
        raise ValueError("TCP address must not be empty")
    text = raw if "://" in raw else f"tcp://{raw}"
    parsed = urlparse(text)
    if parsed.scheme.lower() != "tcp":
        raise ValueError(f"unsupported TCP address scheme {parsed.scheme!r} (expected 'tcp://host:port')")
    host = parsed.hostname
    if not host:
        raise ValueError(f"missing host in TCP address {address!r}")
    port = parsed.port if parsed.port is not None else int(default_port)
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid TCP port {port} in {address!r}")
    return host, port


def parse_ieee_block(data: bytes) -> bytes:
    """Strip an IEEE-488.2 binary block header (`#<d><len><payload>` or `#0<payload>\\n`) and return `<payload>`.

    Tolerates an optional ASCII header prefix before `#` (e.g. Siglent `C1:WF DAT2,#9...`), and line ends after it.
    Text without a block is most likely an error message, and is refused like bytes that no block accounts for.
    """
    pos = data.find(b"#")
    if pos < 0 or len(data) - pos < 2:
        raise ProtocolError(f"expected IEEE-488.2 binary block starting with '#', got {bytes(data[:80])!r}")
    body = data[pos:]
    ndigits_ch = chr(body[1])
    if not ndigits_ch.isdigit():
        raise ProtocolError(f"unsupported IEEE-488.2 length-of-length {body[:4]!r}")
    if ndigits_ch == "0":
        return body[2:].rstrip(b"\r\n")
    ndigits = int(ndigits_ch)
    header_len = 2 + ndigits
    if len(body) < header_len:
        raise ProtocolError(f"truncated IEEE-488.2 block header ({len(body)} bytes)")
    try:
        length = int(body[2:header_len].decode("ascii"))
    except ValueError as e:
        raise ProtocolError(f"invalid IEEE-488.2 length field {body[2:header_len]!r}") from e
    end = header_len + length
    if len(body) < end:
        raise ProtocolError(f"truncated IEEE-488.2 payload: expected {length} bytes, got {len(body) - header_len}")
    if body[end:].strip(b"\r\n"):
        raise _too_long(length, body[end:])
    return body[header_len:end]


def _too_long(length: int, rest: bytes) -> ProtocolError:
    return ProtocolError(f"the binary block goes on after the {length} bytes it announced: {bytes(rest[:16])!r}")


_MAX_LINE_BYTES = 1_048_576  # 1 MiB safety cap for unterminated ASCII streams


def format_tcp_address(host: str, port: int) -> str:
    """Format `(host, port)` as a round-trippable `tcp://...` URI (bracketing IPv6 hosts)."""
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"tcp://{host_fmt}:{int(port)}"


class TcpSocketTransport:
    """Zero-driver raw TCP socket SCPI transport (LXI raw port 5025 / Rigol 5555).

    Supports both newline-terminated ASCII responses and IEEE-488.2 definite-length binary blocks
    (`#<d><len><payload>`, including prefixed blocks like `C1:WF DAT2,#9...`). Safe for use inside
    `InstrumentSlot` (`open`, `close`, `identity`, `lost`).

    On any timeout, the buffered stream is cleared and the socket is marked `lost` and closed so a
    late reply can never desynchronize a subsequent query or another service client. `close()` is
    terminal: a closed transport never silently reconnects.

    A connection that fails takes back what it has not delivered. The system would go on sending that for some 20 s
    (a pulled cable, a network that was down), and an ON would take effect long after it was given up. Only an
    orderly `close()` still delivers the last command.
    """

    def __init__(
        self,
        host: str,
        port: int = 5025,
        *,
        timeout_ms: int = 3000,
        eol: bytes = b"\n",
    ) -> None:
        self.host = host
        self.port = int(port)
        self.resource_name = format_tcp_address(self.host, self.port)
        self._eol = eol
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._after_block = False       # the line end of a binary block may still be on its way
        self._timeout_ms = int(timeout_ms)
        self._closed = False
        self.lost = False
        self.identity: str | None = None

    @classmethod
    def open(cls, address: str, *, timeout_ms: int = 3000, default_port: int = 5025,
             query_idn: bool = False) -> "TcpSocketTransport":
        host, port = parse_tcp_address(address, default_port=default_port)
        tr = cls(host, port, timeout_ms=timeout_ms)
        tr.connect(query_idn=query_idn)
        return tr

    def connect(self, *, query_idn: bool = False) -> None:
        if self._closed:
            raise DsoError(f"{self.resource_name} is closed")
        if self._sock is not None:
            return
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self._timeout_ms / 1000.0)
            sock.settimeout(self._timeout_ms / 1000.0)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                pass
            self._deliver_at_close(sock, False)
        except OSError as e:
            self.lost = True
            raise ScopeNotFound(f"could not connect to {self.resource_name}: {e}") from e
        self._sock = sock
        self._buf.clear()
        self._after_block = False
        self.lost = False
        if query_idn:
            self.identity = self.query("*IDN?")

    @property
    def timeout_ms(self) -> int:
        return self._timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self._timeout_ms = int(value)
        if self._sock is not None:
            self._sock.settimeout(self._timeout_ms / 1000.0)

    @staticmethod
    def _deliver_at_close(sock: socket.socket, deliver: bool) -> None:
        """Whether what is still on its way is delivered once the socket is closed, by whomever, or thrown away."""
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                            struct.pack("hh" if os.name == "nt" else "ii", 0 if deliver else 1, 0))

    def _drop_socket(self) -> None:
        """Close the active socket and clear buffered bytes, sent or received, without making `close()` terminal."""
        sock, self._sock = self._sock, None
        self._buf.clear()
        self.lost = True
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _require_sock(self) -> socket.socket:
        if self._closed:
            raise DsoError(f"{self.resource_name} is closed")
        if self._sock is None:
            self.connect()
        assert self._sock is not None
        return self._sock

    def _recv_more(self, min_bytes: int = 1) -> None:
        sock = self._require_sock()
        while len(self._buf) < min_bytes:
            try:
                chunk = sock.recv(65536)
            except socket.timeout as e:
                # Drop the socket & buffer so a late reply cannot poison the next query (H1).
                self._drop_socket()
                raise ScopeTimeout(f"{self.resource_name} did not answer within {self._timeout_ms} ms") from e
            except OSError as e:
                self._drop_socket()
                raise DsoError(f"TCP I/O error on {self.resource_name}: {e}") from e
            except BaseException:               # a Ctrl+C: the reply is still on its way
                self._drop_socket()
                raise
            if not chunk:
                self._drop_socket()
                raise DsoError(f"TCP connection closed by {self.resource_name}")
            self._buf.extend(chunk)

    def write(self, cmd: str) -> None:
        data = cmd.encode("ascii")
        if not data.endswith(self._eol):
            data += self._eol
        self.write_raw(data)

    def write_raw(self, data: bytes) -> None:
        sock = self._require_sock()
        try:
            sock.sendall(data)
        except socket.timeout as e:
            self._drop_socket()
            raise ScopeTimeout(f"{self.resource_name} write timed out after {self._timeout_ms} ms") from e
        except OSError as e:
            self._drop_socket()
            raise DsoError(f"TCP write error on {self.resource_name}: {e}") from e

    def _skip_line_ends(self) -> None:
        while self._buf[:1] in (b"\r", b"\n"):
            del self._buf[:1]

    def read_raw(self) -> bytes:
        self._recv_more(1)
        while self._after_block:
            self._skip_line_ends()
            if self._buf:
                self._after_block = False
            else:
                self._recv_more(1)
        if self._buf[:1] == b"#":
            return self._read_ieee_block_raw(0)
        while True:
            idx = self._buf.find(self._eol)
            if idx >= 0:
                end = idx + len(self._eol)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            if len(self._buf) >= _MAX_LINE_BYTES:
                self._drop_socket()
                raise ProtocolError(f"{self.resource_name} line exceeded {_MAX_LINE_BYTES} bytes without terminator")
            self._recv_more(len(self._buf) + 1)

    def _read_ieee_block_raw(self, hash_offset: int) -> bytes:
        self._recv_more(hash_offset + 2)
        ndigits_ch = chr(self._buf[hash_offset + 1])
        if not ndigits_ch.isdigit():
            self._drop_socket()
            raise ProtocolError(f"unsupported IEEE-488.2 length-of-length {bytes(self._buf[hash_offset:hash_offset + 4])!r}")
        if ndigits_ch == "0":
            # Indefinite-length block terminated by EOL.
            while True:
                idx = self._buf.find(self._eol, hash_offset + 2)
                if idx >= 0:
                    end = idx + len(self._eol)
                    out = bytes(self._buf[:end])
                    del self._buf[:end]
                    return out
                if len(self._buf) >= _MAX_LINE_BYTES:
                    self._drop_socket()
                    raise ProtocolError(f"{self.resource_name} indefinite block exceeded {_MAX_LINE_BYTES} bytes")
                self._recv_more(len(self._buf) + 1)
        ndigits = int(ndigits_ch)
        header_end = hash_offset + 2 + ndigits
        self._recv_more(header_end)
        raw_len = bytes(self._buf[hash_offset + 2:header_end])
        try:
            length = int(raw_len.decode("ascii"))
        except ValueError as e:
            self._drop_socket()
            raise ProtocolError(f"invalid IEEE-488.2 length field {raw_len!r}") from e
        total = header_end + length
        self._recv_more(total)
        out = bytes(self._buf[:total])
        del self._buf[:total]
        # Optional line ends (\r\n, or Siglent's \n\n) follow a definite-length block, maybe in a later packet.
        self._skip_line_ends()
        if self._buf:                       # nothing else was asked for
            error = _too_long(length, self._buf)
            self._drop_socket()
            raise error
        self._after_block = True
        return out

    def query(self, cmd: str) -> str:
        self.write(cmd)
        return self.read_raw().decode("ascii", errors="replace").strip()

    def query_binary(self, cmd: str) -> bytes:
        self.write(cmd)
        # Scan until '#' so prefixed binary headers (e.g. Siglent `C1:WF DAT2,#9...`) are not
        # truncated by an embedded 0x0A byte inside the binary payload.
        while True:
            self._skip_line_ends()
            hash_pos = self._buf.find(b"#")
            if hash_pos >= 0:
                raw = self._read_ieee_block_raw(hash_pos)
                return parse_ieee_block(raw)
            eol_pos = self._buf.find(self._eol)
            if eol_pos >= 0:
                end = eol_pos + len(self._eol)
                raw = bytes(self._buf[:end])
                del self._buf[:end]
                if not raw.strip():
                    continue
                return parse_ieee_block(raw)            # text: refused, with its words
            if len(self._buf) >= _MAX_LINE_BYTES:
                self._drop_socket()
                raise ProtocolError(f"{self.resource_name} binary response exceeded {_MAX_LINE_BYTES} bytes")
            self._recv_more(len(self._buf) + 1)

    def close(self) -> None:
        self._closed = True
        sock, self._sock = self._sock, None
        self._buf.clear()
        if sock is not None:
            self._deliver_at_close(sock, True)
            try:
                sock.close()
            except OSError:
                pass


# Serial ports on which an answer may still be on its way, with who was last known to be there: closing the port does
# not call that answer back.
_SUSPECT_PORTS: dict[str, str | None] = {}


class SerialScpiTransport:
    """Line/binary SCPI transport over USB-CDC or RS-232 serial (pyserial)."""

    def __init__(
        self,
        port: str,
        *,
        baudrate: int = 115200,
        timeout_ms: int = 3000,
        eol: bytes = b"\n",
        dtr: bool | None = None,
    ) -> None:
        self.port = port
        self.baudrate = int(baudrate)
        self.resource_name = port
        self._eol = eol
        self._dtr = dtr
        self._timeout_ms = int(timeout_ms)
        self._ser = None
        self._closed = False
        self._reply_due = False         # a reply was asked for and never read whole: it may still arrive
        self._in_step_pause_s = 0.05    # after the identity that proves it, before the next command
        self.lost = False
        self.identity: str | None = None

    @classmethod
    def open(
        cls,
        port: str,
        *,
        baudrate: int = 115200,
        timeout_ms: int = 3000,
        eol: bytes = b"\n",
        dtr: bool | None = None,
        query_idn: bool = False,
    ) -> "SerialScpiTransport":
        tr = cls(port, baudrate=baudrate, timeout_ms=timeout_ms, eol=eol, dtr=dtr)
        tr.connect(query_idn=query_idn)
        return tr

    def connect(self, *, query_idn: bool = False) -> None:
        if self._closed:
            raise DsoError(f"{self.port} is closed")
        if self._ser is not None:
            return
        try:
            import serial
        except ImportError as e:
            raise DsoError("pyserial is required for serial SCPI instruments (install metrideck[fluke])") from e
        ser = None
        try:
            ser = serial.Serial()
            ser.port = self.port
            ser.baudrate = self.baudrate
            ser.timeout = self._timeout_ms / 1000.0
            ser.write_timeout = self._timeout_ms / 1000.0
            if self._dtr is not None:
                ser.dtr = self._dtr
            ser.open()
            if hasattr(ser, "reset_input_buffer"):
                ser.reset_input_buffer()
        except Exception as e:  # noqa: BLE001
            self.lost = True
            self._close_port(ser)
            raise ScopeNotFound(f"could not open serial port {self.port}: {e}") from e
        self._opened(ser)
        if query_idn:
            try:
                self.identity = self.query("*IDN?")
            except BaseException:
                self.close()                    # or no other program could use the port
                raise

    def _opened(self, ser) -> None:
        self._ser = ser
        self.lost = False
        if self._port_key in _SUSPECT_PORTS:
            self._reply_due = True
            self.identity = self.identity or _SUSPECT_PORTS[self._port_key]

    @property
    def _port_key(self) -> str:
        return self.port.strip().upper()

    @staticmethod
    def _close_port(ser) -> None:
        if ser is not None:
            with contextlib.suppress(Exception):
                ser.close()

    def _expect_reply(self, due: bool) -> None:
        self._reply_due = due
        if due:
            _SUSPECT_PORTS[self._port_key] = self.identity
        else:
            _SUSPECT_PORTS.pop(self._port_key, None)

    @property
    def timeout_ms(self) -> int:
        return self._timeout_ms

    @timeout_ms.setter
    def timeout_ms(self, value: int) -> None:
        self._timeout_ms = int(value)
        if self._ser is not None:
            self._ser.timeout = self._timeout_ms / 1000.0
            self._ser.write_timeout = self._timeout_ms / 1000.0

    def _require_ser(self):
        if self._closed:
            raise DsoError(f"{self.port} is closed")
        if self._ser is None:
            self.connect()
        return self._ser

    def _reset_input(self, ser) -> None:
        try:
            if hasattr(ser, "reset_input_buffer"):
                ser.reset_input_buffer()
        except Exception:  # noqa: BLE001
            pass

    def write(self, cmd: str) -> None:
        data = cmd.encode("ascii")
        if not data.endswith(self._eol):
            data += self._eol
        self.write_raw(data)

    def _get_in_step(self, ser) -> None:
        """After a reply that timed out or was interrupted: make sure that it is not taken for the answer to the
        next query, however late it comes.

        Waiting does not settle that, so the instrument is asked who it is: its answers come in order, and
        everything before that one is old. Without that answer nothing it says can be trusted."""
        self._reset_input(ser)
        self._send(ser, b"*IDN?" + self._eol)
        deadline = time.monotonic() + max(1.0, self._timeout_ms / 1000.0)
        timeout = ser.timeout
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    self.lost = not self.identity       # it may not know the question: only opening it again helps
                    raise ScopeTimeout(f"{self.port} did not answer, and did not say who it is either: cannot tell "
                                       "its next answer from a late one")
                ser.timeout = left
                line = bytes(ser.read_until(self._eol))
                text = line.decode("ascii", errors="replace").strip()
                # text with commas, which no state or reading looks like
                if line.endswith(self._eol) and (text == self.identity or
                                                 text.count(",") >= 2 and any(c.isalpha() for c in text)):
                    if self.identity and text != self.identity:
                        self.lost, _SUSPECT_PORTS[self._port_key] = True, text
                        raise DsoError(f"another instrument answers on {self.port}: {text!r} instead of "
                                       f"{self.identity!r}")
                    self.identity = text
                    break
        except DsoError:
            raise
        except Exception as e:  # noqa: BLE001
            self.lost = True
            raise DsoError(f"serial read error on {self.port}: {e}") from e
        finally:
            with contextlib.suppress(Exception):
                ser.timeout = timeout
        self._expect_reply(False)
        time.sleep(self._in_step_pause_s)

    def write_raw(self, data: bytes) -> None:
        """A command that asks for nothing (an OFF) goes out at once, even if an answer is still missing."""
        ser = self._require_ser()
        if b"?" in data:
            if self._reply_due:
                self._get_in_step(ser)
            self._expect_reply(True)            # before it is sent: a write that fails may have arrived all the same
        self._send(ser, data)

    def _send(self, ser, data: bytes) -> None:
        try:
            ser.write(data)
            ser.flush()
        except Exception as e:  # noqa: BLE001
            if "timeout" in str(e).lower():
                self._reset_input(ser)
                raise ScopeTimeout(f"{self.port} write timed out after {self._timeout_ms} ms") from e
            self.lost = True
            raise DsoError(f"serial write error on {self.port}: {e}") from e

    def read_raw(self) -> bytes:
        line = self._read_line()
        self._expect_reply(False)
        return line

    def _read_line(self) -> bytes:
        ser = self._require_ser()
        try:
            line = ser.read_until(self._eol)
        except Exception as e:  # noqa: BLE001
            self.lost = True
            raise DsoError(f"serial read error on {self.port}: {e}") from e
        if not line or not bytes(line).endswith(self._eol):
            self._reset_input(ser)
            raise ScopeTimeout(f"{self.port} did not answer with a complete line within {self._timeout_ms} ms")
        return bytes(line)

    def query(self, cmd: str) -> str:
        self.write(cmd)
        asks_identity = cmd.strip().upper() == "*IDN?"
        while True:
            reply = self._read_line().decode("ascii", errors="replace").strip()
            if asks_identity or not self.identity or reply != self.identity:
                break                           # else: one more late answer to `_get_in_step`
        self._expect_reply(False)
        if asks_identity:
            self.identity = self.identity or reply
        return reply

    def query_binary(self, cmd: str) -> bytes:
        self.write(cmd)
        payload = self._read_block()
        self._expect_reply(False)
        return payload

    def _read_block(self) -> bytes:
        ser = self._require_ser()
        buf = bytearray()
        while True:
            b = ser.read(1)
            if not b:
                self._reset_input(ser)
                raise ScopeTimeout(f"{self.port} binary read timed out after {self._timeout_ms} ms")
            buf.extend(b)
            if b == b"#":
                nd = ser.read(1)
                if not nd:
                    self._reset_input(ser)
                    raise ScopeTimeout(f"{self.port} truncated IEEE-488.2 header")
                buf.extend(nd)
                ch = chr(nd[0])
                if not ch.isdigit() or ch == "0":
                    self._reset_input(ser)
                    raise ProtocolError(f"unsupported IEEE-488.2 header {bytes(buf[-2:])!r}")
                nlen = ser.read(int(ch))
                if len(nlen) < int(ch):
                    self._reset_input(ser)
                    raise ScopeTimeout(f"{self.port} truncated IEEE-488.2 length")
                buf.extend(nlen)
                try:
                    payload_len = int(nlen.decode("ascii"))
                except ValueError as e:
                    self._reset_input(ser)
                    raise ProtocolError(f"invalid IEEE-488.2 length field {nlen!r}") from e
                payload = ser.read(payload_len)
                if len(payload) < payload_len:
                    self._reset_input(ser)
                    raise ScopeTimeout(f"{self.port} truncated IEEE-488.2 payload")
                # Consume optional trailing line terminator after definite-length block so the next
                # ASCII query does not read an empty line (Non-blocking #3).
                rest = b""
                if self._eol:
                    prev_to = getattr(ser, "timeout", None)
                    try:
                        if isinstance(prev_to, (int, float)):
                            ser.timeout = min(prev_to, 0.05)
                        rest = bytes(ser.read_until(self._eol) or b"")
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        if prev_to is not None:
                            try:
                                ser.timeout = prev_to
                            except Exception:  # noqa: BLE001
                                pass
                if rest.strip(b"\r\n"):
                    self._reset_input(ser)
                    raise _too_long(payload_len, rest)
                return bytes(payload)
            if bytes(buf).endswith(self._eol):
                if not buf.strip():
                    buf.clear()                         # left over from the reply before
                    continue
                self._expect_reply(False)               # this was the reply: text, refused with its words
                return parse_ieee_block(bytes(buf))

    def close(self) -> None:
        self._closed = True
        ser, self._ser = self._ser, None
        self._close_port(ser)


class FakeScpiTransport:
    """Deterministic in-memory SCPI transport for simulators and unit tests."""

    def __init__(
        self,
        handler: Callable[[str], str | bytes | None],
        *,
        resource_name: str = "fake://scpi",
        timeout_ms: int = 3000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._handler = handler
        self.resource_name = resource_name
        self.timeout_ms = int(timeout_ms)
        self._clock = clock or time.monotonic
        self._queue: list[bytes] = []
        self.commands: list[str] = []
        self.unknown: list[str] = []            # for a handler to note what its instrument does not know
        self.timestamps: list[float] = []
        self.closed = False
        self.lost = False
        self.identity: str | None = None

    def write(self, cmd: str) -> None:
        text = cmd.strip()
        self.commands.append(text)
        self.timestamps.append(self._clock())
        reply = self._handler(text)
        if reply is not None:
            if isinstance(reply, str):
                self._queue.append((reply + "\n").encode("ascii"))
            else:
                self._queue.append(bytes(reply))

    def write_raw(self, data: bytes) -> None:
        self.write(data.decode("ascii", errors="replace"))

    def read_raw(self) -> bytes:
        if not self._queue:
            raise ScopeTimeout(f"{self.resource_name} had no queued reply")
        return self._queue.pop(0)

    def query(self, cmd: str) -> str:
        self.write(cmd)
        return self.read_raw().decode("ascii", errors="replace").strip()

    def query_binary(self, cmd: str) -> bytes:
        self.write(cmd)
        raw = self.read_raw()
        return parse_ieee_block(raw)

    def close(self) -> None:
        self.closed = True
