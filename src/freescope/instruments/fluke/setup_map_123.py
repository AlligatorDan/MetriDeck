"""Decode the Fluke 123's setup nodes into readable settings.

Only what the bench session established is decoded (docs/hardware-notes.md, F5b). A code that was never
seen on the bench is shown as "unknown (0x..)", the hex of its bytes, and never guessed. A node that is
not in the block leaves its keys out. The trigger level stays a raw count because its zero and scale
are unknown.
"""
from __future__ import annotations

from decimal import Decimal

from .codec import parse_setup

_PROBE = {0x01: ("1:1", 1), 0x03: ("10:1", 10)}
_RANGE_MANTISSA = {0x04: Decimal("0.5"), 0x08: Decimal(1), 0x10: Decimal(2)}
_VOLTS = 0x01                                   # node 12, byte 1 (0x03 is ohms)
# Bench-mapped 2026-12-02 (docs/hardware-notes.md, F5b): 252 signed big-endian counts per vertical division.
POSITION_COUNTS_PER_DIV = 252


def _unknown(data: bytes) -> str:
    return f"unknown (0x{data.hex()})"


def _eng(value: Decimal, units: list[tuple[str, str]]) -> str:
    """`value` with the largest unit it reaches, e.g. 0.0005 -> "500 mV"; `units` run from the
    largest, as (unit, size) pairs. Decimal keeps 0.5 x 10 exactly 5."""
    for unit, size in units:
        if value >= Decimal(size) or (unit, size) == units[-1]:
            return f"{format((value / Decimal(size)).normalize(), 'f')} {unit}"
    raise AssertionError("unreachable")        # pragma: no cover


_VOLT_UNITS = [("V", "1"), ("mV", "0.001"), ("µV", "0.000001")]
_TIME_UNITS = [("s", "1"), ("ms", "0.001"), ("µs", "0.000001"), ("ns", "0.000000001")]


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
    """Numeric volts per division per channel (1 = A, 2 = B) when in volts mode and decodable."""
    nodes = {node.id: node.data for node in parse_setup(raw)}
    function = nodes.get(12)
    if function is None or len(function) <= 1 or function[1] != _VOLTS:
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
    # B's probe (node 21) is read by symmetry with A's (node 11): it only ever held 0x01 on the bench.
    probes = {"A": _probe(nodes, 11), "B": _probe(nodes, 21)}
    for name, probe in probes.items():
        if probe:
            settings[f"{name} probe"] = probe[0]

    # Ranges are volts per division only in volts mode (node 12, byte 1); in ohms they are not volts.
    function = nodes.get(12)
    if function is not None and len(function) > 1 and function[1] == _VOLTS:
        for name, node in (("A", 14), ("B", 24)):
            probe = probes[name]
            if probe is not None and (text := _range(nodes, node, probe[1])) is not None:
                settings[f"{name} range"] = text

    for name, node in (("A", 13), ("B", 23)):
        data = nodes.get(node)
        if data is not None:
            pos = _position_divs(nodes, node)
            settings[f"{name} position"] = _unknown(data) if pos is None else _format_position(pos)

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

    data = nodes.get(103)
    if data is not None:
        settings["Trigger level (raw)"] = str(int.from_bytes(data, "big")) if data else _unknown(data)
    return settings
