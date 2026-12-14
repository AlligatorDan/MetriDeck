"""Decode and encode the Fluke 123's setup nodes (`docs/hardware-notes.md`, F5b and F5c).

Only what the bench sessions established is decoded: a code that was never seen on the bench is shown as
"unknown (0x..)", the hex of its bytes, and never guessed. A node that is not in the block leaves its keys
out. The trigger level is a signed big-endian count, 252 counts per vertical division above screen centre
(F5c). `WRITABLE_123` holds exactly the values the bench wrote and checked on 2026-12-10 and 2026-12-11.
"""
from __future__ import annotations

from decimal import Decimal

from .codec import parse_setup
from .units import _TIME_UNITS, _VOLT_UNITS, _eng, _unknown
from .writable import SettingUnavailable, WritableSetting, format_divs, parse_unit_value

_PROBE = {0x01: ("1:1", 1), 0x03: ("10:1", 10), 0x10: ("20:1", 20), 0x04: ("100:1", 100),
          0x11: ("200:1", 200), 0x05: ("1000:1", 1000)}          # F5c, in the order offered
_PROBE_CODES: dict[str, int] = {label: code for code, (label, _) in _PROBE.items()}
_RANGE_MANTISSA = {0x04: Decimal("0.5"), 0x08: Decimal(1), 0x10: Decimal(2)}
_MANTISSA_CODES = {mantissa: code for code, mantissa in _RANGE_MANTISSA.items()}
_VOLTS = 0x01                                   # node 12, byte 1 (0x03 is ohms)
# Bench-mapped 2026-12-02 (docs/hardware-notes.md, F5b): 252 signed big-endian counts per vertical division.
POSITION_COUNTS_PER_DIV = 252

# The readings of node 12 / 22, bytes 0-2 (F5c, in the order offered). Bytes 3-5 are the previous reading.
_READINGS: dict[bytes, str] = {
    bytes.fromhex("010101"): "V DC",
    bytes.fromhex("020101"): "V AC",
    bytes.fromhex("030101"): "V AC+DC",
    bytes.fromhex("040101"): "V peak-to-peak",
    bytes.fromhex("070001"): "crest factor",
    bytes.fromhex("0a0e01"): "duty cycle +",
    bytes.fromhex("0b0a01"): "Hz",
    bytes.fromhex("0d0701"): "pulse width +",
    bytes.fromhex("021101"): "dB V AC",
    bytes.fromhex("011101"): "dB V DC",
    bytes.fromhex("010f01"): "dBm 50 Ω",
}
_READING_CODES: dict[str, bytes] = {text: code for code, text in _READINGS.items()}
READING_FUNCTIONS_123: tuple[str, ...] = tuple(_READINGS.values())
READING_UNITS_123: dict[str, str] = {
    "V DC": "V",
    "V AC": "V",
    "V AC+DC": "V",
    "V peak-to-peak": "V",
    "crest factor": "",
    "duty cycle +": "%",
    "Hz": "Hz",
    "pulse width +": "s",
    "dB V AC": "dBV",
    "dB V DC": "dBV",
    "dBm 50 Ω": "dBm",
}

# Every 1-2-5 step the bench wrote and checked, at 1:1 (F5c).
_RANGE_1_TO_1_VALUES: tuple[str, ...] = (
    "5 mV/div", "10 mV/div", "20 mV/div", "50 mV/div", "100 mV/div", "200 mV/div", "500 mV/div",
    "1 V/div", "2 V/div", "5 V/div", "10 V/div", "20 V/div", "50 V/div", "100 V/div", "200 V/div",
    "500 V/div",
)
_TIMEBASE_VALUES: tuple[str, ...] = (
    "20 ns/div", "50 ns/div", "100 ns/div", "200 ns/div", "500 ns/div",
    "1 µs/div", "2 µs/div", "5 µs/div", "10 µs/div", "20 µs/div", "50 µs/div", "100 µs/div",
    "200 µs/div", "500 µs/div",
    "1 ms/div", "2 ms/div", "5 ms/div", "10 ms/div", "20 ms/div", "50 ms/div", "100 ms/div",
    "200 ms/div", "500 ms/div",
    "1 s/div", "2 s/div",
)
# -3.5 .. +3.5 div every 0.5, plus the two ends the bench checked (±3.96 div, F5c), in value order.
_DIV_4_PICKS: tuple[str, ...] = tuple(
    sorted({format_divs(Decimal(n) * Decimal("0.5")) for n in range(-7, 8)}
           | {format_divs(Decimal("-3.96")), format_divs(Decimal("3.96"))},
           key=lambda text: Decimal(text.removesuffix(" div")))
)
_DIV_GRID = (Decimal("-3.96"), Decimal("3.96"), Decimal("0.04"))


def _signed(byte: int) -> int:
    return byte - 256 if byte > 127 else byte


def _scaled(data: bytes) -> Decimal | None:
    """byte 1 x 10^(byte 2 as a signed int8), or None when the node is not 3 bytes or byte 1 is 0."""
    return Decimal(data[1]).scaleb(_signed(data[2])) if len(data) == 3 and data[1] else None


def _channel(nodes: dict[int, bytes], node: int) -> tuple[str, str] | None:
    """A channel's on/off and coupling (node 10 for A, 20 for B)."""
    data = nodes.get(node)
    if data is None:
        return None
    if not data:
        return _unknown(data), _unknown(data)
    return "on" if data[0] & 0x80 else "off", "AC" if data[0] & 0x40 else "DC"


def _probe(nodes: dict[int, bytes], node: int) -> tuple[str, int | None] | None:
    data = nodes.get(node)
    if data is None:
        return None
    code = _PROBE.get(data[0]) if len(data) == 1 else None
    return code if code else (_unknown(data), None)


def _ranges_shown(function: bytes | None) -> bool:
    """True when node 12 says the ranges are volts per division: its bytes 0-2 are one of the bench's
    reading codes (F5c), or its byte 1 is the volts byte of the 2026-11-30 mapping (F5b). In ohms mode
    (`01 03 03`) they are not volts and stay hidden."""
    if function is None:
        return False
    if len(function) >= 3 and function[:3] in _READINGS:
        return True
    return len(function) > 1 and function[1] == _VOLTS


def _range_volts(nodes: dict[int, bytes], node: int, factor: int | None) -> Decimal | None:
    """Numeric volts per division for a channel range node (14 for A, 24 for B), probe factor applied."""
    data = nodes.get(node)
    if data is None or len(data) != 3:
        return None
    mantissa = _RANGE_MANTISSA.get(data[1])
    if mantissa is None or factor is None:
        return None
    return mantissa * Decimal(factor) * Decimal(1).scaleb(_signed(data[2]))


def _range(nodes: dict[int, bytes], node: int, factor: int | None) -> str | None:
    data = nodes.get(node)
    if data is None:
        return None
    volts = _range_volts(nodes, node, factor)
    return _unknown(data) if volts is None else _eng(volts, _VOLT_UNITS) + "/div"


def decode_scales(raw: bytes) -> dict[int, float]:
    """Numeric volts per division per channel (1 = A, 2 = B) when the ranges are volts and decodable."""
    nodes = {node.id: node.data for node in parse_setup(raw)}
    if not _ranges_shown(nodes.get(12)):
        return {}
    scales: dict[int, float] = {}
    for channel, probe_node, range_node in ((1, 11, 14), (2, 21, 24)):
        probe = _probe(nodes, probe_node)
        if probe is None:
            continue
        volts = _range_volts(nodes, range_node, probe[1])
        if volts is not None:
            scales[channel] = float(volts)
    return scales


def _position_divs(nodes: dict[int, bytes], node: int) -> float | None:
    """Zero-marker position in divisions above screen centre (None when missing or not 2 bytes)."""
    data = nodes.get(node)
    if data is None or len(data) != 2:
        return None
    return int.from_bytes(data, "big", signed=True) / POSITION_COUNTS_PER_DIV


def _format_position(divs: float) -> str:
    rounded = round(divs, 2)
    return "0.00 div" if rounded == 0 else f"{rounded:+.2f} div"


def decode_positions(raw: bytes) -> dict[int, float]:
    """Zero-marker vertical position in divisions above screen centre per channel (1 = A, 2 = B)."""
    nodes = {node.id: node.data for node in parse_setup(raw)}
    positions: dict[int, float] = {}
    for channel, node in ((1, 13), (2, 23)):
        pos = _position_divs(nodes, node)
        if pos is not None:
            positions[channel] = pos
    return positions


def active_channels(settings: dict[str, str]) -> str:
    """Pick the meter channels ("A", "B", "AB", or "" when both are off) from decoded QS settings."""
    a = str(settings.get("A", "")).strip().lower()
    b = str(settings.get("B", "")).strip().lower()
    if a == "off" and b == "off":
        return ""
    if a == "off":
        return "B"
    if b == "off":
        return "A"
    return "AB"


def decode_settings(raw: bytes) -> dict[str, str]:
    """The settings in a whole `QS` reply (`Fluke123.setup().raw`), in a fixed order."""
    nodes = {node.id: node.data for node in parse_setup(raw)}
    settings: dict[str, str] = {}

    data = nodes.get(31)
    if data is not None:
        settings["TrendPlot"] = ("on" if data[0] & 0x20 else "off") if data else _unknown(data)

    channels = {"A": _channel(nodes, 10), "B": _channel(nodes, 20)}
    for name, channel in channels.items():
        if channel:
            settings[name] = channel[0]
    for name, channel in channels.items():
        if channel:
            settings[f"{name} coupling"] = channel[1]
    # B's probe (node 21) is read by symmetry with A's (node 11): F5c verified all six ratios on both inputs.
    probes = {"A": _probe(nodes, 11), "B": _probe(nodes, 21)}
    for name, probe in probes.items():
        if probe:
            settings[f"{name} probe"] = probe[0]

    # Ranges are volts per division when node 12 says so (F5c's readings, or F5b's volts byte);
    # in ohms they are not volts.
    if _ranges_shown(nodes.get(12)):
        for name, node in (("A", 14), ("B", 24)):
            probe = probes[name]
            if probe is not None and (text := _range(nodes, node, probe[1])) is not None:
                settings[f"{name} range"] = text

    for name, node in (("A", 13), ("B", 23)):
        data = nodes.get(node)
        if data is not None:
            pos = _position_divs(nodes, node)
            settings[f"{name} position"] = _unknown(data) if pos is None else _format_position(pos)

    # The present reading (node 12 / 22, bytes 0-2); bytes 3-5 are the previous reading and stay hidden.
    for name, node in (("A", 12), ("B", 22)):
        data = nodes.get(node)
        if data is not None:
            settings[f"{name} reading"] = _READINGS[data[:3]] if len(data) == 6 and data[:3] in _READINGS \
                else _unknown(data)

    data = nodes.get(111)
    if data is not None:
        screen = _scaled(data)                  # the 10-division screen, in seconds
        settings["Timebase"] = _unknown(data) if screen is None else _eng(screen / 10, _TIME_UNITS) + "/div"

    data = nodes.get(102)
    if data is not None:
        settings["Trigger source"] = {b"\x00": "A", b"\x01": "B"}.get(data, _unknown(data))

    data = nodes.get(101)
    if data is not None:
        settings["Trigger slope"] = ("rising" if data[1] & 0x80 else "falling") if len(data) > 1 else _unknown(data)

    # The trigger mode (F5c): node 110 byte 1 says single shot and roll; free run and on trigger are
    # node 101 byte 1's 0x20 bit. The meter sets byte 0 bit 0x80 of node 110 after a single shot.
    # A mode is recognised only with node 110 at 2 bytes AND node 101 at 2 bytes or more (the brief);
    # anything else is shown as the unknown hex of node 110.
    data = nodes.get(110)
    if data is not None:
        slope = nodes.get(101)
        if len(data) == 2 and slope is not None and len(slope) > 1:
            if data[1] == 0x01:
                settings["Trigger mode"] = "single shot"
            elif data[1] == 0x02:
                settings["Trigger mode"] = "roll"
            elif data[1] == 0x00:
                settings["Trigger mode"] = "free run" if slope[1] & 0x20 else "on trigger"
            else:
                settings["Trigger mode"] = _unknown(data)
        else:
            settings["Trigger mode"] = _unknown(data)

    data = nodes.get(103)
    if data is not None:
        if len(data) == 2:
            divs = Decimal(int.from_bytes(data, "big", signed=True)) / POSITION_COUNTS_PER_DIV
            settings["Trigger level"] = format_divs(divs)
        else:
            settings["Trigger level"] = _unknown(data)
    return settings


# ---- encoders and writable table (bench 2026-12-10 and 2026-12-11, docs/hardware-notes.md, F5c) ------------

def _encode_bit(node_id: int, mask: int, set_bit: bool, nodes: dict[int, bytes]) -> dict[int, bytes]:
    data = bytearray(nodes[node_id])
    if set_bit:
        data[0] |= mask
    else:
        data[0] &= ~mask & 0xFF
    return {node_id: bytes(data)}


def _encode_counts_2byte(text: str, node_id: int) -> dict[int, bytes]:
    """A division text as its signed big-endian count at 252 counts per division (F5b/F5c)."""
    divs = Decimal(text.removesuffix(" div").strip())
    counts = round(divs * POSITION_COUNTS_PER_DIV)
    return {node_id: counts.to_bytes(2, "big", signed=True)}


def _encode_range(probe_node: int, range_node: int, text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    """A range text as `00 MM EE`: the volts at 1:1 as m x 10^e (m 0.5, 1 or 2), byte 0 kept from the
    present node (F5c)."""
    probe = _probe(nodes, probe_node)
    if probe is None or probe[1] is None:
        raise ValueError(f"cannot encode range: probe node {probe_node} is missing or unknown")
    parsed = parse_unit_value(text)
    assert parsed is not None and parsed[1] == "v"
    node_volts = parsed[0] / Decimal(probe[1])
    lead, exponent = node_volts.scaleb(-node_volts.adjusted()), node_volts.adjusted()
    if lead == Decimal(5):                       # 5 x 10^e is 0.5 x 10^(e+1)
        mantissa, exponent = Decimal("0.5"), exponent + 1
    elif lead in (Decimal(1), Decimal(2)):
        mantissa = lead
    else:
        raise ValueError(f"cannot encode range: {text!r} is not a verified 1-2-5 value at 1:1")
    return {range_node: bytes([nodes[range_node][0], _MANTISSA_CODES[mantissa], exponent & 0xFF])}


def _encode_timebase(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    """A timebase text as `MM EE` seconds per 10 divisions (byte 0 kept), m x 10^e, m 1, 2 or 5 (F5c)."""
    parsed = parse_unit_value(text)
    assert parsed is not None and parsed[1] == "s"
    screen = parsed[0] * 10
    mantissa, exponent = Decimal(screen).normalize().as_tuple().digits, screen.adjusted()
    if len(mantissa) != 1 or mantissa[0] not in (1, 2, 5):
        raise ValueError(f"cannot encode Timebase: {text!r} is not a verified 1-2-5 step")
    return {111: bytes([nodes[111][0], mantissa[0], exponent & 0xFF])}


def _encode_trigger_mode(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    """Free run / on trigger / single shot (F5c): node 101 byte 1's 0x20 bit and node 110, other bits kept.
    Roll (node 110 `00 02`) is not writable from here; a completed single shot (`80 01`, the meter's done
    bit already set) is, and the guard checks byte 1."""
    data = nodes.get(110)
    if data is None or len(data) != 2 or data[1] not in (0x00, 0x01):
        raise SettingUnavailable(
            "Trigger mode cannot be set in roll mode or TrendPlot: leave it on the meter first")
    if len(nodes.get(101, b"")) < 2:
        raise ValueError("cannot encode Trigger mode: node 101 is missing or too short")
    node_101 = bytearray(nodes[101])
    if text == "free run":
        node_101[1] |= 0x20
        node_110 = bytes([0x00, 0x00])
    elif text == "on trigger":
        node_101[1] &= ~0x20 & 0xFF
        node_110 = bytes([0x00, 0x00])
    else:                                           # "single shot"
        node_101[1] &= ~0x20 & 0xFF
        node_110 = bytes([0x00, 0x01])
    return {101: bytes(node_101), 110: node_110}


def _encode_slope(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    """The slope as node 101 byte 1's 0x80 bit, other bytes and bits kept (F5c)."""
    data = bytearray(nodes[101])
    if text == "rising":
        data[1] |= 0x80
    else:
        data[1] &= ~0x80 & 0xFF
    return {101: bytes(data)}


def _encode_reading(text: str, node_id: int, nodes: dict[int, bytes]) -> dict[int, bytes]:
    """The reading text as the node's first three bytes, the previous reading in bytes 3-5 kept (F5c).
    A node that is missing or not six bytes is refused: an edited node of another length is a layout the
    bench never verified, and the refusal happens before any backup and any PS."""
    data = nodes.get(node_id)
    if data is None or len(data) != 6:
        raise ValueError(f"cannot encode reading: node {node_id} is missing or not 6 bytes")
    return {node_id: _READING_CODES[text] + data[3:]}


def _encode_trigger_level(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    """The level as its signed count (F5c). The meter overwrites a written level while AUTO is on
    (node 115 not `00`), so the write is refused until MANUAL is pressed on the meter."""
    if nodes.get(115) != b"\x00":
        raise SettingUnavailable(
            "Trigger level is set by the meter while AUTO is on: press MANUAL on the meter first")
    return _encode_counts_2byte(text, 103)


WRITABLE_123: dict[str, WritableSetting] = {
    "A coupling": WritableSetting(
        "A coupling", "choice", ("DC", "AC"),
        lambda text, nodes: _encode_bit(10, 0x40, text == "AC", nodes),
    ),
    "B coupling": WritableSetting(
        "B coupling", "choice", ("DC", "AC"),
        lambda text, nodes: _encode_bit(20, 0x40, text == "AC", nodes),
    ),
    "B": WritableSetting(
        "B", "choice", ("on", "off"),
        lambda text, nodes: _encode_bit(20, 0x80, text == "on", nodes),
    ),
    "A probe": WritableSetting(
        "A probe", "choice", tuple(_PROBE_CODES),
        lambda text, nodes: {11: bytes([_PROBE_CODES[text]])},
    ),
    "B probe": WritableSetting(
        "B probe", "choice", tuple(_PROBE_CODES),
        lambda text, nodes: {21: bytes([_PROBE_CODES[text]])},
    ),
    "A range": WritableSetting(
        "A range", "step", _RANGE_1_TO_1_VALUES,
        lambda text, nodes: _encode_range(11, 14, text, nodes),
        probe_of="A probe",
    ),
    "B range": WritableSetting(
        "B range", "step", _RANGE_1_TO_1_VALUES,
        lambda text, nodes: _encode_range(21, 24, text, nodes),
        probe_of="B probe",
    ),
    "A position": WritableSetting(
        "A position", "step", _DIV_4_PICKS,
        lambda text, nodes: _encode_counts_2byte(text, 13),
        grid=_DIV_GRID,
    ),
    "B position": WritableSetting(
        "B position", "step", _DIV_4_PICKS,
        lambda text, nodes: _encode_counts_2byte(text, 23),
        grid=_DIV_GRID,
    ),
    "Timebase": WritableSetting(
        "Timebase", "step", _TIMEBASE_VALUES,
        _encode_timebase,
    ),
    "Trigger source": WritableSetting(
        "Trigger source", "choice", ("A", "B"),
        lambda text, nodes: {102: bytes([0x00 if text == "A" else 0x01])},
    ),
    "Trigger slope": WritableSetting(
        "Trigger slope", "choice", ("rising", "falling"),
        _encode_slope,
    ),
    "Trigger mode": WritableSetting(
        "Trigger mode", "choice", ("free run", "on trigger", "single shot"),
        _encode_trigger_mode,
    ),
    "Trigger level": WritableSetting(
        "Trigger level", "step", _DIV_4_PICKS,
        _encode_trigger_level,
        grid=_DIV_GRID,
    ),
    "A reading": WritableSetting(
        "A reading", "choice", tuple(_READINGS.values()),
        lambda text, nodes: _encode_reading(text, 12, nodes),
    ),
    "B reading": WritableSetting(
        "B reading", "choice", tuple(_READINGS.values()),
        lambda text, nodes: _encode_reading(text, 22, nodes),
    ),
}
