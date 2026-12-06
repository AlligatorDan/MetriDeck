"""Decode the Fluke 199C's setup nodes into the readable settings a capture and `settings()` show.

Only what the owner's recorded `QS` replies establish is decoded (`tests/fluke/fixtures/199c/README.md`). Nodes are
found by their id (`codec.parse_setup`), never by their place in the block. A numeric node is 5 bytes: a 4-byte
signed big-endian mantissa, then a signed exponent byte, the value being mantissa x 10^exponent. A node that is
missing from the block leaves its key out; a node of the wrong length, or a code not in the table, is shown as its
bytes ("unknown (0x..)") and never guessed. The positions are not mapped on this meter, so none are returned.
"""
from __future__ import annotations

from decimal import Decimal

from .codec import parse_setup
from .setup_map_123 import _TIME_UNITS, _VOLT_UNITS, _eng, _unknown

_NUMBER_LENGTH = 5                              # a numeric node: 4-byte mantissa, 1-byte exponent
_RANGE_NODES = {"A": 14, "B": 24}               # each input's volts per division
# Bench fact (qs_scope_200us.bin, qs_scope_1ms.bin): a range node holds 0.8 x volts per division, with a 1:1
# probe. 0.4 = 500 mV/div, 0.8 = 1 V/div, 1.6 = 2 V/div, 4 = 5 V/div. The rule is assumed beyond those points.
_RANGE_NODE_SCALE = Decimal("0.8")
# Bench fact (qs_scope_200us.bin: node 111 = 0.0024 s, 200 us/div): the node is the seconds across the screen,
# which is 12 divisions wide.
_TIMEBASE_NODE = 111
_SCREEN_DIVISIONS = 12
_TRIGGER_NODE = 102                             # 1 byte
_TRIGGER_SOURCES = {0x00: "A", 0x01: "B", 0x02: "Ext"}
_READING_1_NODE = 51                            # 5 bytes; the kind of reading is byte 3 (index 2)
_READING_1_KINDS = {0x03: "V rms", 0x04: "V peak-to-peak"}


def _nodes(raw: bytes) -> dict[int, bytes]:
    return {node.id: node.data for node in parse_setup(raw)}


def _number(data: bytes) -> Decimal | None:
    """A numeric node's value, or None when the node is not 5 bytes long."""
    if len(data) != _NUMBER_LENGTH:
        return None
    mantissa = int.from_bytes(data[:4], "big", signed=True)
    exponent = int.from_bytes(data[4:], "big", signed=True)
    return Decimal(mantissa).scaleb(exponent)


def _volts_per_div(data: bytes) -> Decimal | None:
    value = _number(data)
    return None if value is None else value / _RANGE_NODE_SCALE


def _range_text(data: bytes) -> str:
    volts = _volts_per_div(data)
    return _unknown(data) if volts is None else _eng(volts, _VOLT_UNITS) + "/div"


def _timebase_text(data: bytes) -> str:
    seconds = _number(data)
    return _unknown(data) if seconds is None else _eng(seconds / _SCREEN_DIVISIONS, _TIME_UNITS) + "/div"


def decode_scales(raw: bytes) -> dict[int, float]:
    """Volts per division per channel (1 = A, 2 = B), for each range node that decodes; the rest are left out."""
    nodes = _nodes(raw)
    scales: dict[int, float] = {}
    for channel, letter in ((1, "A"), (2, "B")):
        node = _RANGE_NODES[letter]
        volts = _volts_per_div(nodes[node]) if node in nodes else None
        if volts is not None:
            scales[channel] = float(volts)
    return scales


def decode_positions(raw: bytes) -> dict[int, float]:
    """The vertical positions are not mapped on the 199C yet (no node has been decoded to them): always empty."""
    return {}


def decode_settings(raw: bytes) -> dict[str, str]:
    """The settings in a whole `QS` reply, by name, in a fixed order."""
    nodes = _nodes(raw)
    settings: dict[str, str] = {}
    for letter, node in _RANGE_NODES.items():
        if node in nodes:
            settings[f"{letter} range"] = _range_text(nodes[node])
    if _TIMEBASE_NODE in nodes:
        settings["Timebase"] = _timebase_text(nodes[_TIMEBASE_NODE])
    if _TRIGGER_NODE in nodes:
        data = nodes[_TRIGGER_NODE]
        source = _TRIGGER_SOURCES.get(data[0]) if len(data) == 1 else None
        settings["Trigger source"] = source or _unknown(data)
    if _READING_1_NODE in nodes:
        data = nodes[_READING_1_NODE]
        kind = _READING_1_KINDS.get(data[2]) if len(data) == _NUMBER_LENGTH else None
        settings["Reading 1"] = kind or _unknown(data)
    return settings
