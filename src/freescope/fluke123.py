"""Read Channel A of a Fluke 123 over its optical serial interface."""
from __future__ import annotations

import io
import time
from collections.abc import Callable

import numpy as np

from .errors import ProtocolError, ScopeTimeout
from .waveform import Capture, Trace

DEFAULT_BAUD = 1200
TRANSFER_BAUD = 19200
ACK_ERRORS = {b"1": "syntax error", b"2": "execution error",
              b"3": "synchronization error", b"4": "communication error"}


def _read_block(read: Callable[[int], bytes], headers: tuple[int, ...]) -> bytes:
    header = read(5)
    if len(header) != 5 or header[:2] != b"#0" or header[2] not in headers:
        raise ProtocolError("Fluke 123 returned an invalid waveform block header")
    length = int.from_bytes(header[3:5], "big")
    data = read(length + 1)
    if len(data) != length + 1:
        raise ProtocolError("Fluke 123 returned a truncated waveform block")
    if sum(data[:-1]) & 0xff != data[-1]:
        raise ProtocolError("Fluke 123 waveform checksum mismatch")
    return data[:-1]


def _read_waveform(read: Callable[[int], bytes]) -> tuple[bytes, bytes]:
    admin = _read_block(read, (0, 128))
    if read(1) != b",":
        raise ProtocolError("Fluke 123 waveform blocks are missing the separator")
    samples = _read_block(read, (1, 129))
    if read(1) != b"\r":
        raise ProtocolError("Fluke 123 waveform is missing its terminator")
    return admin, samples


def _decimal(raw: bytes) -> float:
    mantissa = int.from_bytes(raw[:2], "big", signed=True)
    exponent = int.from_bytes(raw[2:], "big", signed=True)
    return mantissa * 10.0 ** exponent


def _make_capture(admin: bytes, samples: bytes, triggered: bool) -> tuple[Capture, dict[str, str]]:
    if len(admin) != 31:
        raise ProtocolError("Fluke 123 waveform administration block has the wrong length")
    if admin[0] not in (1, 2) or admin[1] != 1 or admin[3:5] != bytes((1, 7)):
        raise ProtocolError("Select a normal or smoothed voltage waveform on Fluke Channel A")
    y_zero, x_zero, dv, dt = (_decimal(admin[i:i + 3]) for i in (5, 8, 11, 14))
    if dv <= 0 or dt <= 0:
        raise ProtocolError("Fluke 123 waveform resolutions must be positive")

    fmt = samples[0] if samples else 0
    width = fmt & 7
    start = 3 + 3 * width
    if not width or fmt & 0x78 or len(samples) < start:
        raise ProtocolError("Fluke 123 returned an unsupported waveform sample format")
    count = int.from_bytes(samples[start - 2:start], "big")
    if count < 2 or len(samples) != start + count * width:
        raise ProtocolError("Fluke 123 waveform sample count does not match its block length")
    signed = bool(fmt & 0x80)
    flags = {int.from_bytes(samples[i:i + width], "big", signed=signed) for i in range(1, start - 2, width)}
    counts = [int.from_bytes(samples[i:i + width], "big", signed=signed)
              for i in range(start, len(samples), width)]
    if flags.intersection(counts):
        raise ProtocolError("Fluke Channel A contains overloaded or invalid samples. Check its range and try again.")

    # FreeScope uses integer trigger sample indices. Keep the reported first-sample time in the sidecar.
    trace = Trace(1, y_zero + np.asarray(counts, dtype=float) * dv, 1.0 / dt, 0.0, -y_zero,
                  trigger_offset=round(-x_zero / dt), sample_resolution=dv)
    settings = {"Instrument": "Fluke 123", "Input": "A", ":CHANnel1:COUPling": "DC" if admin[2] & 0x80 else "AC",
                "Fluke first sample (s from trigger)": f"{x_zero:g}",
                "Fluke waveform clock": admin[17:25].decode("ascii", errors="replace") + " "
                + admin[25:31].decode("ascii", errors="replace")}
    return Capture({1: trace}, triggered, fresh=None), settings


def decode_waveform(raw: bytes, *, triggered: bool = False) -> tuple[Capture, dict[str, str]]:
    """Decode a saved QW 11 reply body (after the acknowledgement)."""
    stream = io.BytesIO(raw)
    admin, samples = _read_waveform(stream.read)
    if stream.read(1):
        raise ProtocolError("Fluke 123 waveform has trailing data")
    return _make_capture(admin, samples, triggered)


class _SerialSession:
    def __init__(self, serial_port):
        self.port = serial_port

    def read(self, size: int) -> bytes:
        # 8N1 takes 10 wire bits per byte. Allow time for both acquisition and transmission.
        self.port.timeout = 3.0 + size * 10 / self.port.baudrate
        data = self.port.read(size)
        if len(data) != size:
            raise ScopeTimeout(f"Fluke 123 on {self.port.port} stopped responding")
        return data

    def command(self, command: str, *, retry_rejected: bool = False) -> None:
        wire = command.encode("ascii") + b"\r"
        self.port.write(wire)
        ack = self.read(2)
        if retry_rejected and ack in (b"1\r", b"3\r", b"4\r"):
            # The instrument explicitly rejected the query. Retry once after it has settled.
            time.sleep(0.3)
            self.port.reset_input_buffer()
            self.port.write(wire)
            ack = self.read(2)
        if ack == b"0\r":
            return
        if ack[1:] != b"\r" or ack[:1] not in ACK_ERRORS:
            raise ProtocolError(f"Fluke 123 returned an invalid acknowledgement for {command}")
        message = f"Fluke 123 {command}: {ACK_ERRORS[ack[:1]]}"
        if command == "QW 11" and ack == b"2\r":
            message += ". Enable the Channel A voltage waveform and use a timebase outside Roll mode."
        raise ProtocolError(message)

    def query(self, command: str) -> str:
        self.command(command)
        line = self.port.read_until(b"\r", size=256)
        if not line.endswith(b"\r"):
            raise ProtocolError(f"Fluke 123 returned an incomplete {command} reply")
        time.sleep(0.2)  # Give the meter time to return to command reception.
        try:
            return line[:-1].decode("ascii")
        except UnicodeDecodeError as e:
            raise ProtocolError(f"Fluke 123 returned a non-ASCII {command} reply") from e

    def identify(self) -> str:
        identity = self.query("ID")
        if identity.split(";", 1)[0].strip().upper() != "FLUKE 123":
            raise ProtocolError(f"{self.port.port} does not identify as a Fluke 123")
        return identity

    def set_baud(self, baud: int) -> None:
        self.command(f"PC {baud}")
        self.port.baudrate = baud
        time.sleep(0.2)
        self.port.reset_input_buffer()

    def capture(self) -> tuple[Capture, dict[str, str]]:
        status = self.query("IS")
        if not status.isdecimal():
            raise ProtocolError("Fluke 123 returned an invalid instrument status")
        self.command("QW 11", retry_rejected=True)
        try:
            admin, samples = _read_waveform(self.read)
        except (ProtocolError, ScopeTimeout):
            # The manual permits ESC to terminate an unfinished QW transfer.
            self.port.write(b"\x1b")
            time.sleep(0.2)
            self.port.reset_input_buffer()
            raise
        return _make_capture(admin, samples, triggered=bool(int(status) & 4096))


def capture_channel_a(port: str) -> tuple[Capture, dict[str, str]]:
    """Download the current Fluke Channel A waveform, with voltages and acquisition metadata."""
    try:
        from serial import Serial
    except ImportError as e:
        raise ProtocolError("Fluke capture requires pyserial. Install freescope[fluke] and check "
                            "that the unrelated 'serial' package is not shadowing pyserial.") from e

    with Serial(port, DEFAULT_BAUD, timeout=3, write_timeout=1) as serial_port:
        time.sleep(0.2)
        serial_port.reset_input_buffer()
        session = _SerialSession(serial_port)
        try:
            identity = session.identify()
        except ScopeTimeout:
            # A previously interrupted session can leave the meter at its transfer baud.
            serial_port.baudrate = TRANSFER_BAUD
            serial_port.reset_input_buffer()
            identity = session.identify()
        restore_baud = serial_port.baudrate != TRANSFER_BAUD
        if restore_baud:
            session.set_baud(TRANSFER_BAUD)
        try:
            capture, settings = session.capture()
        finally:
            if restore_baud:
                try:
                    session.set_baud(DEFAULT_BAUD)
                except (OSError, ProtocolError, ScopeTimeout) as e:
                    raise ProtocolError(f"Could not restore Fluke 123 to {DEFAULT_BAUD} baud: {e}") from e
    settings.update({"Fluke identity": identity, "Serial port": port})
    return capture, settings
