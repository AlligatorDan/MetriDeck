"""Decode and encode the Fluke 199C's setup nodes (`docs/hardware-notes.md` section 199C-6).

Nodes are found by their id (`codec.parse_setup`), never by their place in the block. A numeric node is 5 bytes:
a 4-byte signed big-endian mantissa, then a signed exponent byte, the value being mantissa x 10^exponent, stored
normalized (trailing zeros stripped from the mantissa). A node that is missing from the block leaves its key out;
a node of the wrong length, or a code not in the table, is shown as its bytes ("unknown (0x..)") and never guessed.
"""
from __future__ import annotations

from decimal import Decimal

from .codec import parse_setup
from .setup_map_123 import _TIME_UNITS, _VOLT_UNITS, _eng, _unknown
from .writable import SettingUnavailable, WritableSetting, format_divs, parse_unit_value

_NUMBER_LENGTH = 5
_RANGE_NODE_SCALE = Decimal("0.8")
_SCREEN_DIVISIONS = Decimal(12)
_POSITION_COUNTS_PER_DIV = Decimal(250)

_CHANNEL_NODES = {"A": (10, 11, 14, 13), "B": (20, 21, 24, 23)}  # (on/coupling, probe, range, position)
_PROBE_199C: dict[int, tuple[str, int]] = {
    0x02: ("1:1", 1),
    0x03: ("10:1", 10),
    0x10: ("20:1", 20),
    0x04: ("100:1", 100),
    0x11: ("200:1", 200),
    0x05: ("1000:1", 1000),
}
_PROBE_CODES: dict[str, int] = {label: code for code, (label, _) in _PROBE_199C.items()}

_TIMEBASE_NODE = 111
_ACQUISITION_NODE = 35
# The acquisition mode, in the 190 map's words (hardware-notes 199C-7, bench 2026-12-17): glitch detect sends
# 300 min/max pairs per input; normal and smooth send up to 3,000 signed 16-bit samples, by timebase.
ACQUISITION_199C: dict[int, str] = {0x80: "glitch detect", 0x00: "normal", 0x40: "smooth"}
_ACQUISITION_CODES: dict[str, int] = {word: code for code, word in ACQUISITION_199C.items()}
_TRIGGER_SOURCE_NODE = 102
_TRIGGER_LEVEL_NODE = 103
_TRIGGER_SLOPE_NODE = 109
_TRIGGER_MODE_NODE = 105
_TRIGGER_POS_NODE = 113
_AUTO_NODE = 115

_TRIGGER_SOURCES = {0x00: "A", 0x01: "B", 0x02: "Ext"}
_TRIGGER_SOURCE_CODES = {v: k for k, v in _TRIGGER_SOURCES.items()}
_TRIGGER_SLOPES = {0x80: "rising", 0x00: "falling"}
_TRIGGER_SLOPE_CODES = {v: k for k, v in _TRIGGER_SLOPES.items()}
_TRIGGER_MODES = {0x00: "free run", 0x01: "on trigger", 0x02: "single shot"}
_TRIGGER_MODE_CODES = {"free run": 0x00, "on trigger": 0x01}

_READING_1_NODE = 51

# Node 51 (R1) / node 52 (R2) payloads, as read off front-panel changes (`docs/hardware-notes.md` 199C-6, the
# Reading 1 / 2 row): byte 0 = 0x80 (on), byte 1 = source (0x01 A, 0x02 B), byte 2 = kind, bytes 3-4 = sub-options.
# Observed, not yet written from a PC on the bench: no PS of node 52, of source B, of Hz (sub-options 0a 08), or of
# one slot on alone has been sent to the meter (the watch fixtures only show both slots' byte 0 changing together).
# The 199C takes an invalid setup by falling into full AUTO, which `configure_reading` checks for after its PS.
READING_SLOT_NODES_199C: dict[str, int] = {"R1": 51, "R2": 52}
READING_SOURCES_199C: dict[str, int] = {"A": 0x01, "B": 0x02}
_READING_SOURCE_NAMES_199C: dict[int, str] = {code: name for name, code in READING_SOURCES_199C.items()}
READING_KINDS_199C: dict[str, tuple[int, int, int]] = {
    "V rms": (0x03, 0x01, 0x01),
    "V AC": (0x02, 0x01, 0x01),
    "V AC PWM": (0x20, 0x01, 0x01),
    "V peak-to-peak": (0x04, 0x01, 0x01),
    "Hz": (0x0b, 0x0a, 0x08),
}
_READING_KIND_NAMES_199C: dict[int, str] = {code: name for name, (code, _, _) in READING_KINDS_199C.items()}
READING_UNITS_199C: dict[str, str] = {
    "V rms": "V",
    "V AC": "V",
    "V AC PWM": "V",
    "V peak-to-peak": "V",
    "Hz": "Hz",
}

_RANGE_1_TO_1_VALUES: tuple[str, ...] = (
    "2 mV/div", "5 mV/div", "10 mV/div", "20 mV/div", "50 mV/div", "100 mV/div",
    "200 mV/div", "500 mV/div", "1 V/div", "2 V/div", "5 V/div", "10 V/div",
    "20 V/div", "50 V/div", "100 V/div",
)
_TIMEBASE_VALUES: tuple[str, ...] = (
    "5 ns/div", "10 ns/div", "20 ns/div", "50 ns/div", "100 ns/div", "200 ns/div", "500 ns/div",
    "1 µs/div", "2 µs/div", "5 µs/div", "10 µs/div", "20 µs/div", "50 µs/div", "100 µs/div", "200 µs/div", "500 µs/div",
    "1 ms/div", "2 ms/div", "5 ms/div", "10 ms/div", "20 ms/div", "50 ms/div", "100 ms/div", "200 ms/div", "500 ms/div",
    "1 s/div", "2 s/div", "5 s/div",
)
_DIV_4_PICKS: tuple[str, ...] = tuple(format_divs(Decimal(n) * Decimal("0.5")) for n in range(-8, 9))
_TRIG_POS_PICKS: tuple[str, ...] = tuple(
    format_divs(Decimal(n)) for n in (*range(-12, 13), 20, 50, 100, 200, 500, 1000)
)
_TRIG_POS_MIN = Decimal("-12")
_TRIG_POS_MAX = Decimal("1000")

AUTO_BLOCKER_MESSAGE = (
    "Turn AUTO off on the meter, or recall a setup you stored with AUTO off, to change settings from here"
)
DEPENDENT_NODES_199C = frozenset({81, 130, 140})

# The way out of AUTO without touching the meter (`docs/hardware-notes.md` 199C-6, "Turning AUTO off remotely"):
# `RS n` of a register that holds a setup stored with AUTO off turns AUTO off, and the meter then takes edited
# setups again. Register 15 is the one the bench meter keeps its manual setup in; the desk recalls it, then
# writes the setup AUTO had chosen with AUTO off (as the meter's MANUAL key leaves it) and the change asked for.
AUTO_OFF_REGISTER_199C = 15
AUTO_NODE_199C = _AUTO_NODE
AUTO_OFF_199C = b"\x00"


def auto_on_199c(nodes: dict[int, bytes]) -> bool:
    """True unless node 115 (AUTO) is present and 0x00 (off)."""
    return nodes.get(_AUTO_NODE) != AUTO_OFF_199C


def auto_register_help_199c(register: int) -> str:
    """How to give MetriDeck its way out of AUTO, in one sentence, for the end of a refusal."""
    return (f"to let MetriDeck leave AUTO by itself, turn AUTO off on the meter once (MANUAL) and store that setup "
            f"in register {register} (the Fluke panel's Meter menu: Store setup, {register})")


def _nodes(raw: bytes) -> dict[int, bytes]:
    return {node.id: node.data for node in parse_setup(raw)}


def _number(data: bytes) -> Decimal | None:
    """A numeric node's value, or None when the node is not 5 bytes long."""
    if len(data) != _NUMBER_LENGTH:
        return None
    mantissa = int.from_bytes(data[:4], "big", signed=True)
    exponent = int.from_bytes(data[4:], "big", signed=True)
    return Decimal(mantissa).scaleb(exponent)


def _encode_number(value: Decimal) -> bytes:
    """Encode `value` as a normalized 5-byte Fluke number (4-byte signed mantissa + 1-byte signed exponent)."""
    d = value.normalize()
    if d == 0:
        return b"\x00\x00\x00\x00\x00"
    tup = d.as_tuple()
    assert isinstance(tup.exponent, int)
    mantissa = int("".join(map(str, tup.digits)))
    if tup.sign:
        mantissa = -mantissa
    return mantissa.to_bytes(4, "big", signed=True) + tup.exponent.to_bytes(1, "big", signed=True)


def _probe_info(nodes: dict[int, bytes], node_id: int) -> tuple[str, int | None] | None:
    data = nodes.get(node_id)
    if data is None:
        return None
    code = _PROBE_199C.get(data[0]) if len(data) == 1 else None
    return code if code else (_unknown(data), None)


def _volts_per_div(data: bytes, factor: int | None) -> Decimal | None:
    if factor is None:
        return None
    value = _number(data)
    return None if value is None else value / _RANGE_NODE_SCALE * Decimal(factor) / Decimal(10)


def _divs_2byte(data: bytes) -> Decimal | None:
    if len(data) != 2:
        return None
    return Decimal(int.from_bytes(data, "big", signed=True)) / _POSITION_COUNTS_PER_DIV


def _encode_divs_2byte(text: str, node_id: int) -> dict[int, bytes]:
    divs = Decimal(text.removesuffix(" div").strip())
    counts = round(divs * _POSITION_COUNTS_PER_DIV)
    return {node_id: counts.to_bytes(2, "big", signed=True)}


def decode_scales(raw: bytes) -> dict[int, float]:
    """Volts per division per channel (1 = A, 2 = B), for each range node that decodes; the rest are left out."""
    nodes = _nodes(raw)
    scales: dict[int, float] = {}
    for channel, letter in ((1, "A"), (2, "B")):
        _, probe_node, range_node, _ = _CHANNEL_NODES[letter]
        probe = _probe_info(nodes, probe_node)
        if probe is None or range_node not in nodes:
            continue
        volts = _volts_per_div(nodes[range_node], probe[1])
        if volts is not None:
            scales[channel] = float(volts)
    return scales


def decode_positions(raw: bytes) -> dict[int, float]:
    """Zero-marker vertical position in divisions above screen centre per channel (1 = A, 2 = B)."""
    nodes = _nodes(raw)
    positions: dict[int, float] = {}
    for channel, letter in ((1, "A"), (2, "B")):
        pos_node = _CHANNEL_NODES[letter][3]
        if pos_node in nodes:
            divs = _divs_2byte(nodes[pos_node])
            if divs is not None:
                positions[channel] = float(divs)
    return positions


def screen_seconds_199c(raw: bytes) -> float | None:
    """The time one screen spans (node 111: 12 divisions of the timebase), in seconds; None when the node is
    missing, unreadable or not positive. A trace with fewer steps than this time holds is a partial sweep."""
    data = _nodes(raw).get(_TIMEBASE_NODE)
    seconds = _number(data) if data is not None else None
    return float(seconds) if seconds is not None and seconds > 0 else None


def decode_settings(raw: bytes) -> dict[str, str]:
    """The settings in a whole `QS` reply, by name, in a fixed order."""
    nodes = _nodes(raw)
    settings: dict[str, str] = {}

    for letter, (ch_node, probe_node, range_node, pos_node) in _CHANNEL_NODES.items():
        if ch_node in nodes:
            data = nodes[ch_node]
            if data:
                settings[letter] = "on" if data[0] & 0x80 else "off"
                settings[f"{letter} coupling"] = "AC" if data[0] & 0x40 else "DC"
            else:
                settings[letter] = _unknown(data)
                settings[f"{letter} coupling"] = _unknown(data)
        probe = _probe_info(nodes, probe_node)
        if probe is not None:
            settings[f"{letter} probe"] = probe[0]
        if probe is not None and range_node in nodes:
            data = nodes[range_node]
            volts = _volts_per_div(data, probe[1])
            settings[f"{letter} range"] = _unknown(data) if volts is None else _eng(volts, _VOLT_UNITS) + "/div"
        if pos_node in nodes:
            data = nodes[pos_node]
            divs = _divs_2byte(data)
            settings[f"{letter} position"] = _unknown(data) if divs is None else format_divs(divs)

    tb_s: Decimal | None = None
    if _TIMEBASE_NODE in nodes:
        data = nodes[_TIMEBASE_NODE]
        seconds = _number(data)
        if seconds is not None:
            tb_s = seconds / _SCREEN_DIVISIONS
            settings["Timebase"] = _eng(tb_s, _TIME_UNITS) + "/div"
        else:
            settings["Timebase"] = _unknown(data)

    if _ACQUISITION_NODE in nodes:
        data = nodes[_ACQUISITION_NODE]
        acquisition = ACQUISITION_199C.get(data[0]) if len(data) == 1 else None
        settings["Acquisition"] = acquisition or _unknown(data)

    if _TRIGGER_POS_NODE in nodes:
        data = nodes[_TRIGGER_POS_NODE]
        trig_s = _number(data)
        if trig_s is not None and tb_s is not None and tb_s > 0:
            settings["Trigger position"] = format_divs(trig_s / tb_s)
        else:
            settings["Trigger position"] = _unknown(data)

    if _TRIGGER_SOURCE_NODE in nodes:
        data = nodes[_TRIGGER_SOURCE_NODE]
        source = _TRIGGER_SOURCES.get(data[0]) if len(data) == 1 else None
        settings["Trigger source"] = source or _unknown(data)

    if _TRIGGER_LEVEL_NODE in nodes:
        data = nodes[_TRIGGER_LEVEL_NODE]
        divs = _divs_2byte(data)
        settings["Trigger level"] = _unknown(data) if divs is None else format_divs(divs)

    if _TRIGGER_SLOPE_NODE in nodes:
        data = nodes[_TRIGGER_SLOPE_NODE]
        slope = _TRIGGER_SLOPES.get(data[0]) if len(data) == 1 else None
        settings["Trigger slope"] = slope or _unknown(data)

    if _TRIGGER_MODE_NODE in nodes:
        data = nodes[_TRIGGER_MODE_NODE]
        mode = _TRIGGER_MODES.get(data[0]) if len(data) >= 1 else None
        settings["Trigger mode"] = mode or _unknown(data)

    if _READING_1_NODE in nodes:
        data = nodes[_READING_1_NODE]
        # every kind the reading picker writes (Hz read back as "unknown" on the bench, 2026-12-14)
        kind = _READING_KIND_NAMES_199C.get(data[2]) if len(data) == _NUMBER_LENGTH else None
        settings["Reading 1"] = kind or _unknown(data)

    return settings


# ---- encoders and writable table -------------------------------------------------------------------------

def _encode_bit(node_id: int, mask: int, set_bit: bool, nodes: dict[int, bytes]) -> dict[int, bytes]:
    data = bytearray(nodes[node_id])
    if set_bit:
        data[0] |= mask
    else:
        data[0] &= ~mask & 0xFF
    return {node_id: bytes(data)}


def _encode_b_on(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    if text == "off":
        for n, node_id in ((1, 51), (2, 52)):
            data = nodes.get(node_id)
            if data is not None and len(data) >= 2 and (data[0] & 0x80) and data[1] == 0x02:
                raise SettingUnavailable(f"Reading {n} uses input B: move it to input A on the meter first")
    return _encode_bit(20, 0x80, text == "on", nodes)


def _encode_range(probe_node: int, range_node: int, text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    probe = _probe_info(nodes, probe_node)
    if probe is None or probe[1] is None:
        raise ValueError(f"cannot encode range: probe node {probe_node} is missing or unknown")
    parsed = parse_unit_value(text)
    assert parsed is not None and parsed[1] == "v"
    node_val = _RANGE_NODE_SCALE * parsed[0] * Decimal(10) / Decimal(probe[1])
    return {range_node: _encode_number(node_val)}


def _encode_timebase(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    parsed = parse_unit_value(text)
    assert parsed is not None and parsed[1] == "s"
    s_per_div = parsed[0]
    edits: dict[int, bytes] = {_TIMEBASE_NODE: _encode_number(_SCREEN_DIVISIONS * s_per_div)}
    if _TRIGGER_POS_NODE in nodes:
        trig_s = _number(nodes[_TRIGGER_POS_NODE])
        if trig_s is not None:
            divs = trig_s / s_per_div
            if divs < _TRIG_POS_MIN:
                edits[_TRIGGER_POS_NODE] = _encode_number(_TRIG_POS_MIN * s_per_div)
            elif divs > _TRIG_POS_MAX:
                edits[_TRIGGER_POS_NODE] = _encode_number(_TRIG_POS_MAX * s_per_div)
    return edits


def _encode_trigger_position(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    tb_raw = _number(nodes[_TIMEBASE_NODE])
    if tb_raw is None or tb_raw <= 0:
        raise ValueError("cannot encode Trigger position: Timebase is missing or unreadable")
    s_per_div = tb_raw / _SCREEN_DIVISIONS
    divs = Decimal(text.removesuffix(" div").strip())
    return {_TRIGGER_POS_NODE: _encode_number(divs * s_per_div)}


def _encode_trigger_level(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    if nodes.get(_TRIGGER_SOURCE_NODE) == b"\x02":
        raise SettingUnavailable("Trigger level cannot be set while Trigger source is Ext")
    return _encode_divs_2byte(text, _TRIGGER_LEVEL_NODE)


def _encode_trigger_mode(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    data = bytearray(nodes[_TRIGGER_MODE_NODE])
    data[0] = _TRIGGER_MODE_CODES[text]
    return {_TRIGGER_MODE_NODE: bytes(data)}


def write_blocker_199c(nodes: dict[int, bytes]) -> str | None:
    """Refuse writes unless AUTO is known to be off (node 115 present and equal to 0x00)."""
    if auto_on_199c(nodes):
        return AUTO_BLOCKER_MESSAGE
    return None


def parse_reading_spec_199c(measurement: str, source: str | None = None) -> tuple[str, str]:
    """Parse a 199C reading specification (`"V rms"` + `source="A"`, or `"A · V rms"` / `"B: Hz"`)."""
    text = str(measurement or "").strip()
    src = None if source is None or not str(source).strip() else str(source).strip().upper()
    kind = text
    if src is None:
        for sep in (" · ", "·", ":", " "):
            head, found, tail = text.partition(sep)
            if found and head.strip().upper() in READING_SOURCES_199C:
                src = head.strip().upper()
                kind = tail.strip()
                break
    if src not in READING_SOURCES_199C:
        allowed_src = ", ".join(READING_SOURCES_199C)
        raise ValueError(f"unknown 199C reading source {src!r}; choose from {allowed_src}")
    if kind not in READING_KINDS_199C:
        allowed_kinds = ", ".join(READING_KINDS_199C)
        raise ValueError(f"unsupported 199C reading kind {kind!r}; verified kinds are: {allowed_kinds}")
    return src, kind


def decode_reading_slots_199c(raw: bytes) -> dict[str, tuple[str, str] | None]:
    """Decode Display R1 (node 51) and Display R2 (node 52) into `(source, kind)` or `None` when off/unknown."""
    nodes = _nodes(raw)
    out: dict[str, tuple[str, str] | None] = {}
    for slot, node_id in READING_SLOT_NODES_199C.items():
        data = nodes.get(node_id)
        if data is None or len(data) != _NUMBER_LENGTH or not (data[0] & 0x80):
            out[slot] = None
            continue
        src = _READING_SOURCE_NAMES_199C.get(data[1])
        kind = _READING_KIND_NAMES_199C.get(data[2])
        out[slot] = (src, kind) if (src is not None and kind is not None) else None
    return out


def encode_reading_slot_199c(slot: str, source: str, kind: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    """Encode a Fluke 199C reading slot (R1 -> node 51, R2 -> node 52) in the front-panel-observed encoding.

    Enables input B (node 20 bit 0x80) in the same setup when `source == "B"` and input B is currently off.
    Refuses unknown slots, unmapped kinds, or missing/unexpectedly sized nodes rather than guessing bytes.
    """
    node_id = READING_SLOT_NODES_199C.get(slot)
    if node_id is None:
        raise ValueError(f"unknown 199C reading slot {slot!r}; choose from R1, R2")
    src_code = READING_SOURCES_199C.get(source)
    if src_code is None:
        raise ValueError(f"unknown 199C reading source {source!r}; choose from A, B")
    kind_spec = READING_KINDS_199C.get(kind)
    if kind_spec is None:
        allowed = ", ".join(READING_KINDS_199C)
        raise ValueError(f"unsupported 199C reading kind {kind!r}; verified kinds are: {allowed}")
    existing = nodes.get(node_id)
    if existing is None or len(existing) != _NUMBER_LENGTH:
        raise ValueError(f"cannot encode {slot}: node {node_id} is missing or not {_NUMBER_LENGTH} bytes")
    kind_code, sub3, sub4 = kind_spec
    edits: dict[int, bytes] = {node_id: bytes([0x80, src_code, kind_code, sub3, sub4])}
    if source == "B":
        node_20 = nodes.get(20)
        if node_20 is None or len(node_20) < 1:
            raise ValueError("cannot enable input B for reading: node 20 is missing")
        if not (node_20[0] & 0x80):
            edits.update(_encode_bit(20, 0x80, True, nodes))
    return edits


WRITABLE_199C: dict[str, WritableSetting] = {
    "A coupling": WritableSetting(
        "A coupling", "choice", ("DC", "AC"),
        lambda text, nodes: _encode_bit(10, 0x40, text == "AC", nodes),
    ),
    "A probe": WritableSetting(
        "A probe", "choice", tuple(_PROBE_CODES),
        lambda text, nodes: {11: bytes([_PROBE_CODES[text]])},
    ),
    "A range": WritableSetting(
        "A range", "step", _RANGE_1_TO_1_VALUES,
        lambda text, nodes: _encode_range(11, 14, text, nodes),
        probe_of="A probe",
    ),
    "A position": WritableSetting(
        "A position", "step", _DIV_4_PICKS,
        lambda text, nodes: _encode_divs_2byte(text, 13),
        grid=(Decimal("-4"), Decimal("4"), Decimal("0.04")),
    ),
    "B": WritableSetting(
        "B", "choice", ("on", "off"),
        _encode_b_on,
    ),
    "B coupling": WritableSetting(
        "B coupling", "choice", ("DC", "AC"),
        lambda text, nodes: _encode_bit(20, 0x40, text == "AC", nodes),
    ),
    "B probe": WritableSetting(
        "B probe", "choice", tuple(_PROBE_CODES),
        lambda text, nodes: {21: bytes([_PROBE_CODES[text]])},
    ),
    "B range": WritableSetting(
        "B range", "step", _RANGE_1_TO_1_VALUES,
        lambda text, nodes: _encode_range(21, 24, text, nodes),
        probe_of="B probe",
    ),
    "B position": WritableSetting(
        "B position", "step", _DIV_4_PICKS,
        lambda text, nodes: _encode_divs_2byte(text, 23),
        grid=(Decimal("-4"), Decimal("4"), Decimal("0.04")),
    ),
    "Timebase": WritableSetting(
        "Timebase", "step", _TIMEBASE_VALUES,
        _encode_timebase,
    ),
    "Acquisition": WritableSetting(
        "Acquisition", "choice", tuple(_ACQUISITION_CODES),
        lambda text, nodes: {_ACQUISITION_NODE: bytes([_ACQUISITION_CODES[text]])},
    ),
    "Trigger position": WritableSetting(
        "Trigger position", "step", _TRIG_POS_PICKS,
        _encode_trigger_position,
        grid=(_TRIG_POS_MIN, _TRIG_POS_MAX, Decimal("0.04")),
    ),
    "Trigger source": WritableSetting(
        "Trigger source", "choice", ("A", "B", "Ext"),
        lambda text, nodes: {_TRIGGER_SOURCE_NODE: bytes([_TRIGGER_SOURCE_CODES[text]])},
    ),
    "Trigger level": WritableSetting(
        "Trigger level", "step", _DIV_4_PICKS,
        _encode_trigger_level,
        grid=(Decimal("-4"), Decimal("4"), Decimal("0.04")),
    ),
    "Trigger slope": WritableSetting(
        "Trigger slope", "choice", ("rising", "falling"),
        lambda text, nodes: {_TRIGGER_SLOPE_NODE: bytes([_TRIGGER_SLOPE_CODES[text]])},
    ),
    "Trigger mode": WritableSetting(
        "Trigger mode", "choice", ("free run", "on trigger"),
        _encode_trigger_mode,
    ),
}
