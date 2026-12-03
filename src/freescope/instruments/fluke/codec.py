"""Pure decoders for Fluke ScopeMeter replies. No I/O: every function takes the bytes or text as received.

Binary replies are what follows the `0<CR>` acknowledge. See Fluke's "Remote control and programming
reference for the Fluke 123" (appendices B and C); `sim_data/` holds the recorded replies these decoders
are tested against.
"""
from __future__ import annotations

import io
import math
import re
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import numpy as np

from ...errors import ProtocolError

ACK_TEXT = {1: "syntax error", 2: "execution error", 3: "synchronization error", 4: "communication error"}

# the ST reply (appendix B)
ERROR_BITS = {1: "illegal command", 2: "wrong parameter data format", 4: "parameter out of range",
              8: "not valid in the meter's present state", 16: "not implemented",
              32: "invalid number of parameters", 64: "wrong number of data bits",
              512: "conflicting instrument settings", 16384: "checksum error"}

# the IS reply
STATUS_BITS = {1: "Maintenance mode", 2: "Charging", 4: "Refreshing", 8: "AutoRanging", 16: "Remote",
               32: "Battery connected", 64: "Power adapter connected", 128: "Calibration necessary",
               512: "Pre-calibration busy", 2048: "Ground error detected", 4096: "Triggered",
               8192: "Instrument on"}

UNIT_CODES = {1: "V", 2: "A", 3: "Ω", 5: "F", 7: "s", 10: "Hz", 11: "°", 12: "°C", 13: "°F", 14: "%",
              15: "dBm50", 16: "dBm600", 17: "dBV", 18: "dBA"}

_NO_READING = 9.9e37

Framing = Literal["123", "190"]      # the `#0` block framing of a model family (`FlukeProfile.framing`)


@dataclass(frozen=True)
class WaveformFraming:
    """How one model family frames the `#0` blocks of a QW reply: which header bytes mark an administration
    block and which a sample block, the fixed length of the administration data, how many bytes the length of
    each kind of block occupies, and which field layout `decode_admin` reads the administration data with."""

    admin_headers: tuple[int, ...]
    sample_headers: tuple[int, ...]
    admin_length: int
    admin_length_bytes: int
    sample_length_bytes: int
    admin_layout: str


WAVEFORM_FRAMINGS: dict[Framing, WaveformFraming] = {
    # the Fluke 123 reference, appendix C: both blocks carry a 2-byte length, and the administration is 31
    "123": WaveformFraming(admin_headers=(0, 128), sample_headers=(1, 128, 129), admin_length=31,
                           admin_length_bytes=2, sample_length_bytes=2, admin_layout="123"),
}


def waveform_framing(framing: Framing) -> WaveformFraming:
    """The block framing of a model family. A family this codec cannot frame yet is refused rather than read
    with another family's headers and widths."""
    try:
        return WAVEFORM_FRAMINGS[framing]
    except KeyError:
        raise ProtocolError(f"Fluke waveform framing {framing!r} is not known to this FreeScope") from None


def block_length_bytes(header: int, framing: Framing = "123") -> int:
    """How many bytes the length of a block whose header byte is `header` occupies. A QW reply begins with
    its administration block, so a header byte that belongs to both kinds is read as one of them."""
    widths = waveform_framing(framing)
    if header in widths.admin_headers:
        return widths.admin_length_bytes
    return widths.sample_length_bytes if header in widths.sample_headers else widths.admin_length_bytes


def explain_error(word: int) -> str:
    """The meaning of an ST error word, one phrase per set bit."""
    bits = (1 << n for n in range(word.bit_length()) if word & (1 << n))
    return "; ".join(ERROR_BITS.get(bit, f"unknown error bit {bit}") for bit in bits) or "no error"


def status_flags(word: int) -> list[str]:
    """The names of the set bits of an IS status word. Bits the manual does not name are left out
    (a real 123 sets 1024)."""
    return [name for bit, name in STATUS_BITS.items() if word & bit]


def parse_reading(text: str) -> float | None:
    """A QM value. None when the meter has no reading (it sends 9.9E+37, with either sign)."""
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if math.isnan(value):
        raise ProtocolError(f"Fluke returned an unreadable reading {text!r}")
    return None if abs(value) >= _NO_READING else value


# ---- waveforms (QW) -------------------------------------------------------------------------------

@dataclass(frozen=True)
class TraceAdmin:
    process: int               # 1 normal, 2 average (SMOOTH), 3 envelope
    result: int                # 1 acquisition, 2 TrendPlot, 3 Touch Hold
    dc: bool                   # the coupling bit as sent; a 123 leaves it clear in a TrendPlot record
    y_unit: str
    x_unit: str
    y_zero: float              # the value of a sample of 0
    x_zero: float              # the first sample, relative to the trigger
    y_resolution: float
    x_resolution: float
    stamp: datetime | None     # the meter's clock; None if unreadable

    @property
    def is_trend(self) -> bool:
        return self.result == 2

    @property
    def is_envelope(self) -> bool:
        return self.process == 3


@dataclass(frozen=True)
class SampleBlock:
    signed: bool
    minmax: bool
    width: int                 # bytes per sample on the wire
    overload: int              # the three markers differ per format and channel: always from the header
    underload: int
    invalid: int
    values: np.ndarray         # int64; for min/max, interleaved min, max


def _read_block(read: Callable[[int], bytes], framing: Framing, headers: tuple[int, ...]) -> bytes:
    """One `#0 header length(n) data checksum` block; returns the data."""
    head = read(3)
    if len(head) < 3 and b"#0".startswith(head[:2]):
        raise ProtocolError("Fluke waveform reply is truncated in a block header")
    if len(head) != 3 or head[:2] != b"#0" or head[2] not in headers:
        raise ProtocolError("Fluke returned an invalid waveform block header")
    width = block_length_bytes(head[2], framing)
    field = read(width)
    if len(field) != width:
        raise ProtocolError("Fluke waveform reply is truncated in a block header")
    length = int.from_bytes(field, "big")
    data = read(length + 1)
    if len(data) != length + 1:
        raise ProtocolError("Fluke returned a truncated waveform block")
    if sum(data[:-1]) & 0xff != data[-1]:
        raise ProtocolError("Fluke waveform checksum mismatch")
    return data[:-1]


def split_waveform(payload: bytes, *, framing: Framing = "123") -> tuple[bytes | None, bytes | None]:
    """(admin data, sample data) of a QW reply; the part that was not asked for (`,S` / `,V`) is None."""
    widths = waveform_framing(framing)
    stream = io.BytesIO(payload)
    first = _read_block(stream.read, framing, widths.admin_headers + widths.sample_headers)
    kind = payload[2]
    end = stream.read(1)
    if end == b",":
        if kind not in widths.admin_headers:
            raise ProtocolError("Fluke waveform reply has an invalid block header before the sample block")
        admin, samples = first, _read_block(stream.read, framing, widths.sample_headers)
        end = stream.read(1)
    # A lone block whose header could be either part is the administration block only at its fixed length.
    elif kind in widths.admin_headers and (kind not in widths.sample_headers
                                           or len(first) == widths.admin_length):
        admin, samples = first, None
    else:
        admin, samples = None, first
    if not end:
        raise ProtocolError("Fluke waveform reply is truncated: it is missing its terminator")
    if end != b"\r":
        raise ProtocolError("Fluke waveform reply is missing its separator or terminator")
    if stream.read(1):
        raise ProtocolError("Fluke waveform reply has trailing data")
    return admin, samples


def _decimal(raw: bytes) -> float:
    mantissa = int.from_bytes(raw[:2], "big", signed=True)
    exponent = int.from_bytes(raw[2:], "big", signed=True)
    return mantissa * 10.0 ** exponent


def _stamp(raw: bytes) -> datetime | None:
    if len(raw) != 14 or not raw.isdigit():
        return None
    try:
        return datetime.strptime(raw.decode("ascii"), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def _decode_admin_123(data: bytes, widths: WaveformFraming) -> TraceAdmin:
    """One model family's administration block, at the field offsets of the Fluke 123 reference's appendix C."""
    if len(data) != widths.admin_length:
        raise ProtocolError(f"Fluke waveform administration block has the wrong length ({len(data)} bytes)")
    y_zero, x_zero, y_resolution, x_resolution = (_decimal(data[i:i + 3]) for i in (5, 8, 11, 14))
    y_unit, x_unit = (UNIT_CODES.get(code, f"unit {code}") for code in data[3:5])
    return TraceAdmin(data[0], data[1], bool(data[2] & 0x80), y_unit, x_unit,
                      y_zero, x_zero, y_resolution, x_resolution, _stamp(data[17:]))


# Which decoder reads a framing's administration data: `WaveformFraming.admin_layout` chooses it, so a family
# that frames its blocks like the 123 but numbers its fields differently gets its own decoder, and a family no
# decoder is written for is refused rather than read with the 123's offsets.
ADMIN_LAYOUTS: dict[str, Callable[[bytes, WaveformFraming], TraceAdmin]] = {"123": _decode_admin_123}


def decode_admin(data: bytes, *, framing: Framing = "123") -> TraceAdmin:
    """The administration block of a QW reply, read as `framing` writes it."""
    widths = waveform_framing(framing)
    try:
        decode = ADMIN_LAYOUTS[widths.admin_layout]
    except KeyError:
        raise ProtocolError(f"the {widths.admin_layout!r} waveform administration layout is not yet supported "
                            "by this FreeScope") from None
    return decode(data, widths)


def decode_samples(data: bytes) -> SampleBlock:
    """Format byte (bit 7 signed, bit 6 min/max pairs, bits 0-2 width), the three markers, count, samples."""
    fmt = data[0] if data else 0
    width = fmt & 7
    start = 3 + 3 * width
    if not width or fmt & 0x38 or len(data) < start:
        raise ProtocolError("Fluke returned an unsupported waveform sample format")
    signed, minmax = bool(fmt & 0x80), bool(fmt & 0x40)
    overload, underload, invalid = (int.from_bytes(data[i:i + width], "big", signed=signed)
                                    for i in range(1, start - 2, width))
    count = int.from_bytes(data[start - 2:start], "big")
    n_values = 2 * count if minmax else count            # for min/max the count is of pairs
    if len(data) != start + n_values * width:
        raise ProtocolError("Fluke waveform sample count does not match its block length")
    octets = np.frombuffer(data, np.uint8, offset=start).reshape(-1, width).astype(np.int64)
    values = octets @ (256 ** np.arange(width - 1, -1, -1, dtype=np.int64))
    if signed:
        values[values >= 1 << (8 * width - 1)] -= 1 << (8 * width)
    return SampleBlock(signed, minmax, width, overload, underload, invalid, values)


def sample_mask(block: SampleBlock, *, trend: bool) -> np.ndarray:
    """True where a value is a real sample: not the invalid marker, and strictly between the underload
    and overload markers. A 123 also sends signed values *below* its underload number when clipping.

    `trend` says the data is a TrendPlot record. It does not change the rule: its underload marker is 0,
    and the recorded zeros appear only while the meter's own reading is off scale.
    """
    values = block.values
    return (values != block.invalid) & (values > block.underload) & (values < block.overload)


# ---- setup (QS) -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class SetupNode:
    id: int
    data: bytes
    last: bool                 # the closing 0xA0 node


def parse_setup(payload: bytes) -> list[SetupNode]:
    """A QS reply: `#0`, then nodes (0x20 or 0xA0, id, length(2), data, checksum), 0xA0 last, then CR."""
    truncated = "Fluke setup reply is truncated"
    if payload[:2] != b"#0":
        raise ProtocolError(truncated if b"#0".startswith(payload) else "Fluke setup reply does not start with #0")
    nodes: list[SetupNode] = []
    i = 2
    while not nodes or not nodes[-1].last:
        head = payload[i:i + 4]
        if head and head[0] not in (0x20, 0xA0):
            raise ProtocolError(f"Fluke setup reply has an invalid node header at byte {i}")
        if len(head) < 4:
            raise ProtocolError(truncated)
        node_id, length = head[1], int.from_bytes(head[2:4], "big")
        body = payload[i + 4:i + 5 + length]
        if len(body) != length + 1:
            raise ProtocolError(f"{truncated} in node {node_id}")
        if sum(body[:-1]) & 0xff != body[-1]:
            raise ProtocolError(f"Fluke setup checksum mismatch in node {node_id}")
        nodes.append(SetupNode(node_id, body[:-1], head[0] == 0xA0))
        i += 5 + length
    if i == len(payload):
        raise ProtocolError(f"{truncated}: it is missing its terminator")
    if payload[i:] != b"\r":
        raise ProtocolError("Fluke setup reply does not end with one CR after the last node")
    return nodes


def setup_text(nodes: list[SetupNode]) -> str:
    """The readable words of the closing node (ranges, timebase, mode), for display and matching. The
    meter writes the micro sign as byte 0xB5 (Latin-1), e.g. ``T:500µs``; it is kept, other symbols
    outside ASCII are dropped."""
    runs = (run for node in nodes if node.last for run in re.findall(rb"[\x20-\x7e\xb5]+", node.data))
    return b" ".join(word for run in runs for word in run.split()).decode("latin-1")


# ---- screen (QP 0: Epson graphics) ----------------------------------------------------------------

def decode_epson(payload: bytes, width: int = 240, height: int = 240) -> np.ndarray:
    """A QP 0 reply as a (height, width) bool image, True = ink.

    The stream is walked command by command, because band data may itself contain ESC bytes. The
    `<digits>,` prefix is skipped; it is not the number of bytes that follow.
    """
    prefix = re.match(rb"\d+,", payload)
    if not prefix:
        raise ProtocolError("Fluke screen reply does not start with its length and a comma")
    truncated = "Fluke screen reply is truncated"
    bands: list[np.ndarray] = []
    i = prefix.end()
    while i < len(payload):
        command = payload[i:i + 2]
        if command == b"\x1b*":                          # ESC * m nL nH: one band, a byte per column
            head = payload[i + 2:i + 5]
            if len(head) < 3:
                raise ProtocolError(truncated)
            columns = head[1] + 256 * head[2]
            dots = payload[i + 5:i + 5 + columns]
            if len(dots) < columns:
                raise ProtocolError(truncated)
            bands.append(np.unpackbits(np.frombuffer(dots, np.uint8)[np.newaxis], axis=0))   # MSB on top
            i += 5 + columns
        elif command == b"\x1b@":                        # reset
            i += 2
        elif command == b"\x1b3":                        # line spacing, one argument
            i += 3
        elif payload[i] in b"\r\n\x0c":
            i += 1
        elif command == b"\x1b":
            raise ProtocolError(truncated)
        else:
            raise ProtocolError(f"Fluke screen reply has unexpected bytes at {i}")
    widest = max((band.shape[1] for band in bands), default=0)
    if 8 * len(bands) < height or widest < width:
        raise ProtocolError(f"{truncated}: {widest} x {8 * len(bands)} dots, expected {width} x {height}")
    image = np.zeros((8 * len(bands), widest), bool)
    for row, band in enumerate(bands):
        image[8 * row:8 * row + 8, :band.shape[1]] = band
    return image[:height, :width].copy()


def png_bytes(image: np.ndarray) -> bytes:
    """A bool image (True = ink) as a 1-bit grayscale PNG, black on white."""
    height, width = image.shape
    rows = np.packbits(~np.asarray(image, bool), axis=1)             # in PNG grayscale, 1 is white
    scanlines = b"".join(b"\x00" + row.tobytes() for row in rows)    # 0: no filter

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)   # 1 bit, grayscale
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines))
            + chunk(b"IEND", b""))
