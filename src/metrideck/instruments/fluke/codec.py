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

# the IS reply of the 190 family: its own words for three shared bits, and three bits the 123 has no name
# for (190 reference p. 23)
STATUS_BITS_190 = {1: "Maintenance mode", 2: "Charging", 4: "Recording", 8: "AutoRanging", 16: "Remote",
                   32: "Battery connected", 64: "Power adapter connected", 128: "Calibration necessary",
                   256: "Instrument in HOLD", 512: "Pre-calibration busy", 1024: "Pre-calibration valid",
                   2048: "Replay buffer full", 4096: "Triggered", 8192: "Instrument on",
                   16384: "Instrument reset occurred"}

UNIT_CODES = {1: "V", 2: "A", 3: "Ω", 5: "F", 7: "s", 10: "Hz", 11: "°", 12: "°C", 13: "°F", 14: "%",
              15: "dBm50", 16: "dBm600", 17: "dBV", 18: "dBA"}

# The 190-series-II unit table (reference p. 30 for `QM`, p. 66 for the waveform administration block, which
# agree on the numbers). It keeps every code the 123 names - a shared code keeps the 123's word, so a Series II
# unit 1 is still `V` - and adds the codes the 123's table has no number for, in the reference's own words. A
# code the reference does not list keeps the decoder's `unit N` fallback.
UNIT_CODES_190 = {**UNIT_CODES, 0: "None", 4: "Watt", 6: "Kelvin", 8: "hours", 9: "days",
                  19: "dBWatt", 20: "VAR", 21: "VA"}

# Which unit table a framing's family reads, chosen by `FlukeProfile.framing`, never by a model name.
_UNIT_CODES_BY_FRAMING: dict[Framing, dict[int, str]] = {"123": UNIT_CODES, "190": UNIT_CODES_190}


def unit_codes(framing: Framing) -> dict[int, str]:
    """The unit table of a model family, by its framing."""
    return _UNIT_CODES_BY_FRAMING[framing]


_NO_READING = 9.9e37

Framing = Literal["123", "190"]      # the `#0` block framing of a model family (`FlukeProfile.framing`)


@dataclass(frozen=True)
class WaveformFraming:
    """How one model family frames the `#0` blocks of a QW reply: its name, for an error that says which
    framing refused a byte; which header bytes mark an administration block and which a sample block; the
    fixed length of the administration data; how many bytes the length of each kind of block occupies (which
    a reader takes from the kind of block it is on, never from the header byte); and which field layout
    `decode_admin` reads the administration data with."""

    name: str
    admin_headers: tuple[int, ...]
    sample_headers: tuple[int, ...]
    admin_length: int
    admin_length_bytes: int
    sample_length_bytes: int
    admin_layout: str


WAVEFORM_FRAMINGS: dict[Framing, WaveformFraming] = {
    # the Fluke 123 reference, appendix C: both blocks carry a 2-byte length, and the administration is 31
    "123": WaveformFraming(name="123", admin_headers=(0, 128), sample_headers=(1, 128, 129), admin_length=31,
                           admin_length_bytes=2, sample_length_bytes=2, admin_layout="123"),
    # the Fluke 190 reference, appendix F: an administration block carries a 2-byte length and a sample
    # block a 4-byte one, and the administration is 47 bytes. Which header byte means which kind is what
    # the two editions and the worked example disagree about (appendix F says administration 144 or 0 and
    # samples 129, appendix G's example reads administration 128 or 0 and samples 144), so every byte any
    # of them names is accepted for its own kind, and none of them chooses a width (ruling R6).
    "190": WaveformFraming(name="190", admin_headers=(0, 128, 144), sample_headers=(129, 144),
                           admin_length=47, admin_length_bytes=2, sample_length_bytes=4,
                           admin_layout="190"),
}


def waveform_framing(framing: Framing) -> WaveformFraming:
    """The block framing of a model family. A family this codec cannot frame yet is refused rather than read
    with another family's headers and widths."""
    try:
        return WAVEFORM_FRAMINGS[framing]
    except KeyError:
        raise ProtocolError(f"Fluke waveform framing {framing!r} is not known to this MetriDeck") from None


def explain_error(word: int) -> str:
    """The meaning of an ST error word, one phrase per set bit."""
    bits = (1 << n for n in range(word.bit_length()) if word & (1 << n))
    return "; ".join(ERROR_BITS.get(bit, f"unknown error bit {bit}") for bit in bits) or "no error"


def status_flags(word: int, *, framing: Framing = "123") -> list[str]:
    """The names of the set bits of an IS status word, in the words the manual of `framing`'s family uses.
    Bits the manual does not name are left out (a real 123 sets 1024, which its own table does not name).

    The two families share most of the numbers but not all of them: a 190 names bit 4 "Recording" where a 123
    names it "Refreshing", and has three bits the 123 has no name for (190 reference p. 23)."""
    return [name for bit, name in (STATUS_BITS_190 if framing == "190" else STATUS_BITS).items()
            if word & bit]


def parse_reading(text: str) -> float | None:
    """A QM value. None when the meter has no reading (it sends 9.9E+37, with either sign)."""
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if math.isnan(value):
        raise ProtocolError(f"Fluke returned an unreadable reading {text!r}")
    return None if abs(value) >= _NO_READING else value


@dataclass(frozen=True)
class ReadingInfo:
    """What `QM` with no numbers (Syntax 1) says about one reading the meter has: which reading it is, whether
    the meter has a valid value for it, which input it reads, its unit, the characteristic it measures, how it
    is presented and its resolution (190 reference pp. 29-31)."""

    number: int
    valid: bool
    source: int
    unit: str
    characteristic: int          # <type>: 2 rms, 4 peak peak, 11 frequency, ...
    presentation: int            # 0 absolute, 1 relative, ...
    resolution: float            # <float>: the least significant digit


def parse_reading_table(text: str, *, framing: Framing = "123") -> list[ReadingInfo]:
    """A `QM` reply with no numbers: `<no>,<valid>,<source>,<unit>,<type>,<pres>,<resol>` for each reading, the
    readings separated by commas (190 reference p. 29). Its shape is checked before any number is read: a reply
    that is not a whole number of these seven fields is refused, because a table read one field out of step
    would report one reading's source as another's.

    The unit number is named by `framing`'s family table: a Series II names units the 123's table has no number
    for (code 4 is watt, not `unit 4`), and a code neither names keeps the `unit N` fallback."""
    fields = [field.strip() for field in text.split(",")]
    if not text.strip() or len(fields) % 7:
        raise ProtocolError(f"Fluke returned a reading table that is not a whole number of readings: {text!r}")
    codes = unit_codes(framing)
    readings: list[ReadingInfo] = []
    for part in (fields[i:i + 7] for i in range(0, len(fields), 7)):
        try:
            number, valid, source, unit, characteristic, presentation = (int(field) for field in part[:6])
            resolution = float(part[6])
        except ValueError:
            raise ProtocolError(f"Fluke returned a reading table it cannot read: {text!r}") from None
        readings.append(ReadingInfo(number, bool(valid), source, codes.get(unit, f"unit {unit}"),
                                    characteristic, presentation, resolution))
    return readings


# ---- waveforms (QW) -------------------------------------------------------------------------------

@dataclass(frozen=True)
class TraceAdmin:
    process: int               # 1 normal, 2 average (SMOOTH), 3 envelope
    result: int                # 1 acquisition, 2 TrendPlot, 3 Touch Hold
    dc: bool | None            # the coupling bit as sent; a 123 leaves it clear in a TrendPlot record, and a
                               # 190 administration block has no coupling field at all, so it is None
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
    minmax: bool                 # a step is more than one value: a pair, or a triplet
    width: int                   # bytes per sample on the wire
    overload: int                # the three markers differ per format and channel: always from the header
    underload: int
    invalid: int
    values: np.ndarray           # int64; interleaved per step: min, max (123), or min, average, max (190)
    triplets: bool = False       # a 190 Series II TrendPlot step: min, average and max (see `trend_tuple`)


def _first_block_kind(payload: bytes, widths: WaveformFraming) -> str:
    """Which kind of block a QW reply starts with, and so how wide its length field is - only for a reader
    that does not know which `QW` request the reply answers (see `split_waveform`'s `parts`). A header byte
    only one kind can carry decides it on its own; one both kinds can (a 190 answers 144 for either) is the
    administration block when the length after it is the fixed length of an administration block, and the
    samples otherwise."""
    if len(payload) < 4:
        raise ProtocolError("Fluke waveform reply is truncated in a block header")
    header = payload[2]
    if header in widths.admin_headers and header not in widths.sample_headers:
        return "administration"
    if header in widths.sample_headers and header not in widths.admin_headers:
        return "sample"
    if header not in widths.admin_headers:
        raise ProtocolError(f"Fluke waveform block header byte {header} is not one framing "
                            f"{widths.name!r} returns at all")
    width = widths.admin_length_bytes
    if len(payload) >= 3 + width and int.from_bytes(payload[3:3 + width], "big") == widths.admin_length:
        return "administration"
    return "sample"


def _read_block(read: Callable[[int], bytes], widths: WaveformFraming, kind: str) -> bytes:
    """One `#0 header length(n) data checksum` block of `kind`, "administration" or "sample"; returns the
    data. The kind of block sets how wide its length field is, not its header byte: a 190 answers header
    byte 144 for both kinds, at 2 bytes for the administration and 4 for the samples (appendix F, ruling
    R6). A header byte this kind of block never carries is refused, naming the byte."""
    headers = widths.admin_headers if kind == "administration" else widths.sample_headers
    head = read(3)
    if len(head) < 3 and b"#0".startswith(head[:2]):
        raise ProtocolError("Fluke waveform reply is truncated in a block header")
    if len(head) != 3 or head[:2] != b"#0":
        raise ProtocolError("Fluke returned an invalid waveform block header")
    if head[2] not in headers:
        raise ProtocolError(f"Fluke waveform {kind} block header byte {head[2]} is not one framing "
                            f"{widths.name!r} returns for {'an' if kind[0] in 'aeiou' else 'a'} {kind} block")
    width = widths.admin_length_bytes if kind == "administration" else widths.sample_length_bytes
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


def split_waveform(payload: bytes, *, framing: Framing = "123",
                   parts: tuple[str, ...] | None = None) -> tuple[bytes | None, bytes | None]:
    """(administration data, sample data) of a QW reply; the part that was not asked for is None.

    `parts` is the sequence of blocks the request asked for: `QW <n>` is answered with ("administration",
    "sample"), `QW <n>,S` with ("administration",) and `QW <n>,V` with ("sample",) (190 reference p. 41).
    A caller that sent the request passes it, and every header byte is then checked against the kind of
    block that request calls for. When the request is not known - a reply read back from a file - the first
    block's kind is inferred from the bytes (`_first_block_kind`) and a second block is the sample block.
    """
    widths = waveform_framing(framing)
    stream = io.BytesIO(payload)

    def another() -> bool:
        """Whether a `,` separates this block from the next one; the byte is left in place if it does not."""
        at = stream.tell()
        if stream.read(1) == b",":
            return True
        stream.seek(at)
        return False

    asked = tuple(parts) if parts is not None else (_first_block_kind(payload, widths),)
    blocks: list[tuple[str, bytes]] = []
    for index, kind in enumerate(asked):
        blocks.append((kind, _read_block(stream.read, widths, kind)))
        if index + 1 < len(asked):
            if not another():
                raise ProtocolError(f"Fluke waveform reply is missing its {asked[index + 1]} block")
        elif another():
            if parts is not None or kind != "administration":
                raise ProtocolError("Fluke waveform reply has an invalid block header before the sample block")
            blocks.append(("sample", _read_block(stream.read, widths, "sample")))
    end = stream.read(1)
    if not end:
        raise ProtocolError("Fluke waveform reply is truncated: it is missing its terminator")
    if end != b"\r":
        raise ProtocolError("Fluke waveform reply is missing its separator or terminator")
    if stream.read(1):
        raise ProtocolError("Fluke waveform reply has trailing data")
    admin = next((data for kind, data in blocks if kind == "administration"), None)
    samples = next((data for kind, data in blocks if kind == "sample"), None)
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


def _decode_admin_190(data: bytes, widths: WaveformFraming) -> TraceAdmin:
    """One model family's administration block, at the field order of the Fluke 190 reference's appendix F
    (pp. 66-67); the widths of its `<unsigned_integer>` and `<float>` fields are those of the syntax
    conventions (p. 12), which is what appendix G's own interpreter reads (pp. 72-75).

    A 190's `<trace_result>` is not a number for one thing but a set of flags: bit 0 a direct acquisition,
    bit 1 TrendPlot, bit 2 envelope, bit 3 reference, bit 4 mathematics. `process` and `result` are the 123's
    one-value fields, so the flags are mapped onto them, and a block that reports both TrendPlot and an
    envelope is taken as the TrendPlot record, which is the one MetriDeck keeps. A 190 block carries no
    coupling, so `dc` is None rather than a borrowed bit.

    The reference warns that `<trace_result>` "is not available in all instrument types/versions alike"
    (p. 67), so a meter that leaves it 0 is read as a plain acquisition."""
    if len(data) != widths.admin_length:
        raise ProtocolError(f"Fluke waveform administration block has the wrong length ({len(data)} bytes)")
    result = data[0]
    y_zero, x_zero, y_resolution, x_resolution = (_decimal(data[i:i + 3]) for i in (15, 18, 21, 24))
    y_unit, x_unit = (UNIT_CODES_190.get(code, f"unit {code}") for code in data[1:3])
    return TraceAdmin(3 if result & 0x04 else 1,                     # envelope flag, else a normal trace
                      2 if result & 0x02 else 1,                     # TrendPlot flag, else an acquisition
                      None, y_unit, x_unit,
                      y_zero, x_zero, y_resolution, x_resolution, _stamp(data[33:]))


# Which decoder reads a framing's administration data: `WaveformFraming.admin_layout` chooses it, so a family
# that frames its blocks like the 123 but numbers its fields differently gets its own decoder, and a family no
# decoder is written for is refused rather than read with the 123's offsets.
ADMIN_LAYOUTS: dict[str, Callable[[bytes, WaveformFraming], TraceAdmin]] = {"123": _decode_admin_123,
                                                                            "190": _decode_admin_190}


def decode_admin(data: bytes, *, framing: Framing = "123") -> TraceAdmin:
    """The administration block of a QW reply, read as `framing` writes it."""
    widths = waveform_framing(framing)
    try:
        decode = ADMIN_LAYOUTS[widths.admin_layout]
    except KeyError:
        raise ProtocolError(f"the {widths.admin_layout!r} waveform administration layout is not yet supported "
                            "by this MetriDeck") from None
    return decode(data, widths)


def decode_samples(data: bytes, *, framing: Framing = "123", trend: bool = False) -> SampleBlock:
    """Format byte (bit 7 signed, bits 6-4 the sample combination, bits 2-0 the width of one value), the three
    markers, count, samples.

    Bits 6-4 say what one step of the trace holds: `000` one sample, `100` a min/max pair, `110` a
    min/max/average triplet and `111` a step whose values are all equal - a pair on a trace request and a
    triplet on a TrendPlot one, which is how appendix G's own interpreter reads it (pp. 75-76: `MinMax.Samples
    = 1` for "Min=Max=111", `= 2` for "Min=Max=Ave=111" when the query was a TrendPlot trace). The 190
    reference names the combinations on p. 68. A 123's format byte has bits 5 and 3 clear, so only `000` and
    `100` are admitted for that family: the 190's other combinations are not read as 123 samples, and bit 3,
    which neither manual gives a meaning, is refused for both.

    `trend` is the request's context, and it only decides what `111` means. A 190 scope trace is single 16-bit
    values only with `waveform options = normal` and glitch detect off; every other scope configuration, and
    ScopeRecord mode, answers the same trace number with an 8-bit min/max pair (p. 41) - the same shape a 123
    min/max capture keeps."""
    fmt = data[0] if data else 0
    width, combination = fmt & 7, (fmt >> 4) & 0b111
    allowed = {0b000, 0b100, 0b110, 0b111} if framing == "190" else {0b000, 0b100}
    start = 3 + 3 * width
    if not width or fmt & 0x08 or combination not in allowed or len(data) < start:
        raise ProtocolError("Fluke returned an unsupported waveform sample format")
    triplets = combination == 0b110 or (combination == 0b111 and trend)
    signed, minmax = bool(fmt & 0x80), combination != 0
    overload, underload, invalid = (int.from_bytes(data[i:i + width], "big", signed=signed)
                                    for i in range(1, start - 2, width))
    count = int.from_bytes(data[start - 2:start], "big")            # steps, not values
    n_values = count * (3 if triplets else 2 if minmax else 1)
    if len(data) != start + n_values * width:
        raise ProtocolError("Fluke waveform sample count does not match its block length")
    octets = np.frombuffer(data, np.uint8, offset=start).reshape(-1, width).astype(np.int64)
    values = octets @ (256 ** np.arange(width - 1, -1, -1, dtype=np.int64))
    if signed:
        values[values >= 1 << (8 * width - 1)] -= 1 << (8 * width)
    return SampleBlock(signed, minmax, width, overload, underload, invalid, values, triplets)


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


def build_setup(nodes: list[SetupNode]) -> bytes:
    """Encode setup nodes into a QS/PS block (`#0`, nodes with 0x20/0xA0 headers, CR)."""
    parts = [b"#0"]
    for node in nodes:
        header = 0xA0 if node.last else 0x20
        parts.append(
            bytes([header, node.id])
            + len(node.data).to_bytes(2, "big")
            + node.data
            + bytes([sum(node.data) & 0xFF])
        )
    parts.append(b"\r")
    return b"".join(parts)


def edit_setup(raw: bytes, changes: dict[int, bytes]) -> bytes:
    """Replace the data of each given node id in a raw setup block and recompute its checksum."""
    nodes = parse_setup(raw)
    known = {node.id for node in nodes}
    missing = [node_id for node_id in changes if node_id not in known]
    if missing:
        raise ValueError(f"Unknown setup node id(s): {', '.join(map(str, missing))}")
    updated = [
        SetupNode(node.id, changes[node.id], node.last) if node.id in changes else node
        for node in nodes
    ]
    return build_setup(updated)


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


def decode_fbrle2d(payload: bytes, width: int = 320, height: int = 240) -> np.ndarray:
    """An assembled `QP 0,12,B` (or 190-II `QP 0,0`) FBRLE2D color screen dump as a `(height, width, 3)` uint8
    RGB image.

    Layout verified on a real Fluke 190-202 (`V11.46`, `tests/fluke/fixtures/190-202/qp_fbrle2d.bin`):
      - bytes 0..8:   magic `b"FBRLE2D\\x00"`
      - bytes 8..15:  timestamp (2-byte BE year, month, day, hour, minute, second)
      - bytes 15..591: 192 x 3-byte RGB palette (first 96 color entries, next 96 greyscale/spare)
      - bytes 591..:  2D run-length stream for `width * height` pixels:
          * `op < 0x80`: one literal pixel of palette index `op`
          * `op == 0xFF`, `n`: copy `n + 2` pixels from one row above (`-width`)
          * `op == 0xFE`, `n`: copy `n + 2` pixels from two rows above (`-2 * width`)
          * `0x80 <= op <= 0xFD`, `n`: repeat palette index `op & 0x7F` for `n + 2` pixels
    """
    header_len = 8 + 7 + 192 * 3
    if len(payload) < header_len or payload[:8] != b"FBRLE2D\x00":
        raise ProtocolError("Fluke FBRLE2D screen reply has an invalid header")
    palette = np.frombuffer(payload, dtype=np.uint8, offset=15, count=192 * 3).reshape(192, 3)
    stream = payload[header_len:]
    expected = width * height
    out = bytearray()
    i = 0
    end = len(stream)
    while i < end:
        op = stream[i]
        i += 1
        if op < 0x80:
            out.append(op)
            continue
        if i >= end:
            raise ProtocolError("Fluke FBRLE2D screen reply is truncated in a run length")
        count = stream[i] + 2
        i += 1
        if op == 0xFF:
            if len(out) < width:
                raise ProtocolError("Fluke FBRLE2D screen reply references a row above the first row")
            for _ in range(count):
                out.append(out[-width])
        elif op == 0xFE:
            if len(out) < 2 * width:
                raise ProtocolError("Fluke FBRLE2D screen reply references two rows above the top")
            for _ in range(count):
                out.append(out[-2 * width])
        else:
            out.extend(bytes([op & 0x7F]) * count)
        if len(out) > expected:
            raise ProtocolError(f"Fluke FBRLE2D screen reply overflowed {width} x {height} pixels")
    if len(out) != expected:
        raise ProtocolError(f"Fluke FBRLE2D screen reply decoded {len(out)} pixels, expected {expected}")
    indices = np.frombuffer(out, dtype=np.uint8).reshape(height, width)
    return palette[indices].copy()


def png_bytes(image: np.ndarray) -> bytes:
    """Encode a screen image as PNG: 2D bool `(H, W)` as 1-bit grayscale (black on white), or 3D uint8
    `(H, W, 3)` as 8-bit truecolor RGB."""
    arr = np.asarray(image)

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    if arr.ndim == 3 and arr.shape[2] == 3:
        height, width, _ = arr.shape
        rgb = np.ascontiguousarray(arr, dtype=np.uint8)
        scanlines = b"".join(b"\x00" + rgb[y].tobytes() for y in range(height))
        header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)   # 8 bit, RGB truecolor
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines))
                + chunk(b"IEND", b""))

    height, width = arr.shape
    rows = np.packbits(~np.asarray(arr, bool), axis=1)               # in PNG grayscale, 1 is white
    scanlines = b"".join(b"\x00" + row.tobytes() for row in rows)    # 0: no filter
    header = struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)   # 1 bit, grayscale
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines))
            + chunk(b"IEND", b""))
