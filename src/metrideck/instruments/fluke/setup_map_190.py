"""Decode and encode the two-channel Fluke 190 Series II setup nodes (bench-verified on a Fluke 190-202,
`V11.46`, `tests/fluke/fixtures/190-202/` and `docs/hardware-notes.md` section "Fluke 190-202 ScopeMeter").

Key differences from `setup_map_199c` verified live on hardware:
- Four display reading slots: `R1` (node 51), `R2` (node 52), `R3` (node 56), `R4` (node 57), with 18
  bench-verified measurement kinds (plus turning a slot off).
- Timebase (node 111) uses a 1-2-4 ladder (`2 ns/div` .. `4 s/div`), not 1-2-5.
- External trigger source (node 102) is `0x04` (not `0x02`), and trigger slope (node 109) adds `0x40` ("dual").
- Channel control (nodes 10, 20) byte 1 selects bandwidth limit (`0x00` Full, `0x01` 10 kHz, `0x02` 20 MHz).
- Acquisition mode (node 35) selects `0x80` glitch detect (300 8-bit min/max pairs), `0x00` normal
  (3000 16-bit full-resolution samples), or `0x40` smooth (3000 16-bit smoothed samples).
- Display style (node 48), trigger type (node 100), cursors (node 70), and instrument view (nodes 40, 43)
  are decoded and writable.
- AUTO (node 115) does NOT block `PS`: writing `node 115 = 0x00` switches AUTO -> MANUAL directly in one
  setup block (no stored-register recall hack needed). Invalid setups are still accepted with ack 0 and
  cause the meter to fall back into full AUTO (`0x73`), which post-write readback catches.
"""
from __future__ import annotations

from decimal import Decimal

from .codec import parse_setup
from .setup_map_123 import _TIME_UNITS, _VOLT_UNITS, _eng, _unknown
from .setup_map_199c import (
    _CHANNEL_NODES,
    _DIV_4_PICKS,
    _NUMBER_LENGTH,
    _PROBE_CODES,
    _RANGE_1_TO_1_VALUES,
    _SCREEN_DIVISIONS,
    _TIMEBASE_NODE,
    _TRIG_POS_MAX,
    _TRIG_POS_MIN,
    _TRIG_POS_PICKS,
    _TRIGGER_LEVEL_NODE,
    _TRIGGER_MODE_CODES,
    _TRIGGER_MODE_NODE,
    _TRIGGER_MODES,
    _TRIGGER_POS_NODE,
    _TRIGGER_SLOPE_NODE,
    _TRIGGER_SOURCE_NODE,
    _divs_2byte,
    _encode_bit,
    _encode_divs_2byte,
    _encode_number,
    _encode_range,
    _encode_trigger_mode,
    _encode_trigger_position,
    _number,
    _probe_info,
    _volts_per_div,
    decode_positions,
    decode_scales,
)
from .writable import SettingUnavailable, WritableSetting, format_divs, parse_unit_value

AUTO_NODE_190 = 115
AUTO_OFF_190 = b"\x00"
DEPENDENT_NODES_190 = frozenset({81, 130, 140})

_ACQUISITION_NODE = 35
_VIEW_MODE_NODE = 40
_METER_VIEW_NODE = 43
_DISPLAY_NODE = 48
_DMM_FLAGS_NODE = 60
_DMM_PROBE_NODE = 63
_DMM_RANGE_NODE = 64
_DMM_SCALE_NODE = 66
_DMM_FUNC_NODE = 67
_CURSOR_NODE = 70
_RECORDER_NODE = 84
_TRIGGER_TYPE_NODE = 100
_RUN_STOP_NODE = 114

_BANDWIDTH_190: dict[int, str] = {0x00: "Full", 0x01: "10 kHz", 0x02: "20 MHz"}
_BANDWIDTH_CODES_190: dict[str, int] = {v: k for k, v in _BANDWIDTH_190.items()}

_ACQUISITION_190: dict[int, str] = {
    0x80: "glitch detect",
    0x00: "normal",
    0x40: "smooth",
}
_ACQUISITION_CODES_190: dict[str, int] = {v: k for k, v in _ACQUISITION_190.items()}

_DISPLAY_190: dict[int, str] = {
    0x01: "normal",
    0x00: "dots",
    0x02: "persistence short",
    0x03: "persistence medium",
    0x04: "persistence long",
    0x05: "persistence infinite",
}
_DISPLAY_CODES_190: dict[str, int] = {v: k for k, v in _DISPLAY_190.items()}

_TRIGGER_TYPES_190: dict[int, str] = {0x00: "edge", 0x01: "video", 0x02: "pulse width"}
_TRIGGER_TYPE_CODES_190: dict[str, int] = {v: k for k, v in _TRIGGER_TYPES_190.items()}

_TRIGGER_SOURCES_190: dict[int, str] = {0x00: "A", 0x01: "B", 0x04: "Ext"}
_TRIGGER_SOURCE_CODES_190: dict[str, int] = {v: k for k, v in _TRIGGER_SOURCES_190.items()}

_TRIGGER_SLOPES_190: dict[int, str] = {0x80: "rising", 0x00: "falling", 0x40: "dual"}
_TRIGGER_SLOPE_CODES_190: dict[str, int] = {v: k for k, v in _TRIGGER_SLOPES_190.items()}

_CURSOR_TYPES_190: dict[int, str] = {
    0x01: "vertical",
    0x02: "horizontal",
    0x03: "rise time",
    0x04: "fall time",
}
_CURSOR_TYPE_CODES_190: dict[str, int] = {v: k for k, v in _CURSOR_TYPES_190.items()}
_CURSOR_SOURCES_190: dict[int, str] = {0x00: "A", 0x01: "B"}
_CURSOR_SOURCE_CODES_190: dict[str, int] = {v: k for k, v in _CURSOR_SOURCES_190.items()}
_CURSOR_READOUTS_190: dict[int, str] = {0x00: "T", 0x01: "1/T"}
_CURSOR_READOUT_CODES_190: dict[str, int] = {v: k for k, v in _CURSOR_READOUTS_190.items()}

_TIMEBASE_VALUES_190: tuple[str, ...] = (
    "2 ns/div", "5 ns/div", "10 ns/div", "20 ns/div", "40 ns/div", "50 ns/div",
    "100 ns/div", "200 ns/div", "400 ns/div",
    "1 µs/div", "2 µs/div", "4 µs/div", "10 µs/div", "20 µs/div", "40 µs/div",
    "100 µs/div", "200 µs/div", "400 µs/div",
    "1 ms/div", "2 ms/div", "4 ms/div", "10 ms/div", "20 ms/div", "40 ms/div",
    "100 ms/div", "200 ms/div", "400 ms/div",
    "1 s/div", "2 s/div", "4 s/div",
)

# Four reading slots (`R1`..`R4`): nodes 51, 52, 56, 57.
READING_SLOT_NODES_190: tuple[tuple[str, int], ...] = (
    ("Reading 1", 51),
    ("Reading 2", 52),
    ("Reading 3", 56),
    ("Reading 4", 57),
)
READING_SLOT_MAP_190: dict[str, int] = {"R1": 51, "R2": 52, "R3": 56, "R4": 57}
READING_SOURCES_190: dict[str, int] = {"A": 0x01, "B": 0x02}
_READING_SOURCE_NAMES_190: dict[int, str] = {code: name for name, code in READING_SOURCES_190.items()}

# All 18 measurement kinds bench-verified on a real Fluke 190-202 (`V11.46`) via live PS -> QS -> QM.
# Each entry is `(kind_byte, sub3, sub4)` as written into bytes 2..4 of nodes 51, 52, 56, 57.
READING_KINDS_190: dict[str, tuple[int, int, int]] = {
    "V DC": (0x01, 0x01, 0x01),
    "V AC": (0x02, 0x01, 0x01),
    "V rms": (0x03, 0x01, 0x01),
    "V peak-to-peak": (0x04, 0x01, 0x01),
    "V peak max": (0x05, 0x01, 0x01),
    "V peak min": (0x06, 0x01, 0x01),
    "V AC PWM": (0x20, 0x01, 0x01),
    "Hz": (0x0b, 0x0a, 0x08),
    "Duty cycle +": (0x09, 0x0e, 0x01),
    "Duty cycle -": (0x0a, 0x0e, 0x01),
    "Pulse width +": (0x0c, 0x07, 0x07),
    "Pulse width -": (0x0d, 0x07, 0x07),
    "Phase": (0x0e, 0x0b, 0x09),
    "Watt": (0x13, 0x04, 0x04),
    "VA": (0x12, 0x15, 0x04),
    "VAR": (0x11, 0x14, 0x04),
    "Power factor": (0x18, 0x00, 0x04),
    "dB": (0x21, 0x16, 0x0a),
}
_READING_KIND_NAMES_190: dict[int, str] = {code: name for name, (code, _, _) in READING_KINDS_190.items()}
READING_UNITS_190: dict[str, str] = {
    "V DC": "V",
    "V AC": "V",
    "V rms": "V",
    "V peak-to-peak": "V",
    "V peak max": "V",
    "V peak min": "V",
    "V AC PWM": "V",
    "Hz": "Hz",
    "Duty cycle +": "%",
    "Duty cycle -": "%",
    "Pulse width +": "s",
    "Pulse width -": "s",
    "Phase": "°",
    "Watt": "Watt",
    "VA": "VA",
    "VAR": "VAR",
    "Power factor": "",
    "dB": "dB",
}

# Dedicated 4 mm banana-jack DMM input functions (`node 40 = 0x02`), bench-verified live on Fluke 190-202 (`V11.46`).
# Each entry is `(node_67_bytes, default_node_63_probe, default_node_64_range, unit)`.
DMM_FUNCTIONS_190: dict[str, tuple[bytes, int, bytes, str]] = {
    "V DC":       (bytes.fromhex("01010110ff"), 0x02, bytes.fromhex("00000005ff"), "V"),
    "V AC":       (bytes.fromhex("02010110ff"), 0x02, bytes.fromhex("00000005ff"), "V"),
    "V AC+DC":    (bytes.fromhex("03010110ff"), 0x02, bytes.fromhex("00000005ff"), "V"),
    "A DC":       (bytes.fromhex("01020210ff"), 0x0b, bytes.fromhex("00000005ff"), "A"),
    "A AC":       (bytes.fromhex("02020210ff"), 0x0b, bytes.fromhex("00000005ff"), "A"),
    "A AC+DC":    (bytes.fromhex("03020210ff"), 0x0b, bytes.fromhex("00000005ff"), "A"),
    "Temp C":     (bytes.fromhex("010c0610ff"), 0x0e, bytes.fromhex("00000005ff"), "°C"),
    "Temp F":     (bytes.fromhex("010d0610ff"), 0x0f, bytes.fromhex("00000005ff"), "°F"),
    "Ohms":       (bytes.fromhex("0103030103"), 0x02, bytes.fromhex("00000c35ff"), "Ω"),
    "Continuity": (bytes.fromhex("1003030103"), 0x02, bytes.fromhex("00000c35ff"), "Ω"),
    "Diode":      (bytes.fromhex("0f01010103"), 0x02, bytes.fromhex("00000c35ff"), "V"),
}
# Bytes 0..2 identify the DMM function; bytes 3..4 hold the active range/scale (which auto-range updates live).
_DMM_FUNC_NAMES_190: dict[bytes, str] = {spec[0][:3]: name for name, spec in DMM_FUNCTIONS_190.items()}
_DMM_ALIASES_190: dict[str, str] = {
    "vdc": "V DC", "v dc": "V DC", "dc": "V DC", "dcv": "V DC",
    "vac": "V AC", "v ac": "V AC", "ac": "V AC", "acv": "V AC",
    "vac+dc": "V AC+DC", "v ac+dc": "V AC+DC", "vrms": "V AC+DC", "v rms": "V AC+DC",
    "adc": "A DC", "a dc": "A DC", "dca": "A DC",
    "aac": "A AC", "a ac": "A AC", "aca": "A AC",
    "aac+dc": "A AC+DC", "a ac+dc": "A AC+DC", "arms": "A AC+DC",
    "temp c": "Temp C", "tempc": "Temp C", "c": "Temp C", "°c": "Temp C", "celsius": "Temp C",
    "temp f": "Temp F", "tempf": "Temp F", "f": "Temp F", "°f": "Temp F", "fahrenheit": "Temp F",
    "ohms": "Ohms", "ohm": "Ohms", "ω": "Ohms", "resistance": "Ohms", "r": "Ohms",
    "continuity": "Continuity", "cont": "Continuity", "beep": "Continuity",
    "diode": "Diode",
}
DMM_CURRENT_PROBES_190: dict[str, int] = {
    "100 V/A": 0x15,
    "10 V/A": 0x14,
    "1 V/A": 0x0b,
    "400 mV/A": 0x0c,
    "100 mV/A": 0x0a,
    "10 mV/A": 0x09,
    "1 mV/A": 0x08,
    "0.1 mV/A": 0x13,
}
_DMM_PROBE_NAMES_190: dict[int, str] = {code: label for label, code in DMM_CURRENT_PROBES_190.items()}


def auto_on_190(nodes: dict[int, bytes]) -> bool:
    """True unless node 115 (AUTO) is present and 0x00 (MANUAL)."""
    return nodes.get(AUTO_NODE_190) != AUTO_OFF_190


def screen_seconds_190(raw: bytes) -> float | None:
    """The time one screen spans (node 111: 12 divisions of the timebase), in seconds; None when the node is
    missing, unreadable or not positive. The 199C's rule (`setup_map_199c.screen_seconds_199c`) on the same node."""
    data = _nodes(raw).get(_TIMEBASE_NODE)
    seconds = _number(data) if data is not None else None
    return float(seconds) if seconds is not None and seconds > 0 else None


def _nodes(raw: bytes) -> dict[int, bytes]:
    return {node.id: node.data for node in parse_setup(raw)}


def _decode_reading_node(data: bytes) -> str:
    """Decode one 5-byte reading slot node (51, 52, 56 or 57): byte 0 bit 0x80 = on, byte 1 = source,
    byte 2 = kind."""
    if len(data) != _NUMBER_LENGTH:
        return _unknown(data)
    if not (data[0] & 0x80):
        return "off"
    source = _READING_SOURCE_NAMES_190.get(data[1], f"source {data[1]}")
    kind = _READING_KIND_NAMES_190.get(data[2])
    if kind is None:
        return f"{source} · {_unknown(data)}"
    return f"{source} · {kind}"


def decode_settings(raw: bytes) -> dict[str, str]:
    """The human-readable settings of a 190 Series II (2-channel) `QS` block."""
    nodes = _nodes(raw)
    settings: dict[str, str] = {}

    for letter, (ch_node, probe_node, range_node, pos_node) in _CHANNEL_NODES.items():
        if ch_node in nodes:
            data = nodes[ch_node]
            if data:
                settings[letter] = "on" if data[0] & 0x80 else "off"
                settings[f"{letter} coupling"] = "AC" if data[0] & 0x40 else "DC"
                if len(data) >= 2:
                    settings[f"{letter} bandwidth"] = _BANDWIDTH_190.get(data[1], _unknown(data[1:2]))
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
        acq = _ACQUISITION_190.get(data[0]) if len(data) == 1 else None
        settings["Acquisition"] = acq or _unknown(data)

    if _DISPLAY_NODE in nodes:
        data = nodes[_DISPLAY_NODE]
        disp = _DISPLAY_190.get(data[0]) if len(data) == 1 else None
        settings["Display"] = disp or _unknown(data)

    if _TRIGGER_POS_NODE in nodes:
        data = nodes[_TRIGGER_POS_NODE]
        trig_s = _number(data)
        if trig_s is not None and tb_s is not None and tb_s > 0:
            settings["Trigger position"] = format_divs(trig_s / tb_s)
        else:
            settings["Trigger position"] = _unknown(data)

    if _TRIGGER_TYPE_NODE in nodes:
        data = nodes[_TRIGGER_TYPE_NODE]
        ttype = _TRIGGER_TYPES_190.get(data[0]) if len(data) == 1 else None
        settings["Trigger type"] = ttype or _unknown(data)

    if _TRIGGER_SOURCE_NODE in nodes:
        data = nodes[_TRIGGER_SOURCE_NODE]
        source = _TRIGGER_SOURCES_190.get(data[0]) if len(data) == 1 else None
        settings["Trigger source"] = source or _unknown(data)

    if _TRIGGER_LEVEL_NODE in nodes:
        data = nodes[_TRIGGER_LEVEL_NODE]
        divs = _divs_2byte(data)
        settings["Trigger level"] = _unknown(data) if divs is None else format_divs(divs)

    if _TRIGGER_SLOPE_NODE in nodes:
        data = nodes[_TRIGGER_SLOPE_NODE]
        slope = _TRIGGER_SLOPES_190.get(data[0]) if len(data) == 1 else None
        settings["Trigger slope"] = slope or _unknown(data)

    if _TRIGGER_MODE_NODE in nodes:
        data = nodes[_TRIGGER_MODE_NODE]
        mode = _TRIGGER_MODES.get(data[0]) if len(data) >= 1 else None
        settings["Trigger mode"] = mode or _unknown(data)

    if _CURSOR_NODE in nodes:
        data = nodes[_CURSOR_NODE]
        if len(data) >= 6:
            if not (data[0] & 0x80):
                settings["Cursors"] = "off"
            else:
                settings["Cursors"] = _CURSOR_TYPES_190.get(data[3], _unknown(data[3:4]))
            settings["Cursor source"] = _CURSOR_SOURCES_190.get(data[2], _unknown(data[2:3]))
            settings["Cursor readout"] = _CURSOR_READOUTS_190.get(data[5], _unknown(data[5:6]))
        else:
            settings["Cursors"] = _unknown(data)

    if _VIEW_MODE_NODE in nodes:
        n40 = nodes[_VIEW_MODE_NODE]
        n43 = nodes.get(_METER_VIEW_NODE, b"\x00")
        if n40 == b"\x02":
            settings["View"] = "DMM"
            if _DMM_FUNC_NODE in nodes:
                n67_data = nodes[_DMM_FUNC_NODE]
                settings["DMM function"] = _DMM_FUNC_NAMES_190.get(
                    n67_data[:3], _unknown(n67_data)
                )
            if _DMM_FLAGS_NODE in nodes and nodes[_DMM_FLAGS_NODE]:
                flags = nodes[_DMM_FLAGS_NODE][0]
                settings["DMM relative"] = "on" if (flags & 0x80) else "off"
                settings["DMM auto-range"] = "on" if (flags & 0x40) else "off"
            if _DMM_PROBE_NODE in nodes and len(nodes[_DMM_PROBE_NODE]) == 1:
                probe_label = _DMM_PROBE_NAMES_190.get(nodes[_DMM_PROBE_NODE][0])
                if probe_label is not None:
                    settings["DMM probe"] = probe_label
        elif n40 == b"\x01" and n43 == b"\x01":
            settings["View"] = "Meter (4-ch)"
        elif n40 == b"\x01":
            settings["View"] = "Scope"
        else:
            settings["View"] = _unknown(n40)

    if AUTO_NODE_190 in nodes:
        settings["AUTO"] = "off" if nodes[AUTO_NODE_190] == AUTO_OFF_190 else "on"

    for label, node_id in READING_SLOT_NODES_190:
        if node_id in nodes:
            settings[label] = _decode_reading_node(nodes[node_id])

    return settings


# ---- encoders and writable table -------------------------------------------------------------------------

def _encode_bandwidth(node_id: int, text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    data = bytearray(nodes[node_id])
    if len(data) < 2:
        raise ValueError(f"cannot encode bandwidth: node {node_id} is shorter than 2 bytes")
    data[1] = _BANDWIDTH_CODES_190[text]
    return {node_id: bytes(data)}


def _encode_b_on_190(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    if text == "off":
        for label, node_id in READING_SLOT_NODES_190:
            data = nodes.get(node_id)
            if data is not None and len(data) >= 2 and (data[0] & 0x80) and data[1] == 0x02:
                raise SettingUnavailable(f"{label} uses input B: move or turn off {label} first")
    return _encode_bit(20, 0x80, text == "on", nodes)


def _encode_timebase_190(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    parsed = parse_unit_value(text)
    assert parsed is not None and parsed[1] == "s"
    s_per_div = parsed[0]
    edits: dict[int, bytes] = {_TIMEBASE_NODE: _encode_number(_SCREEN_DIVISIONS * s_per_div)}
    if _TRIGGER_POS_NODE in nodes:
        if s_per_div >= Decimal("0.04"):
            # Slow/roll timebases (40 ms/div .. 4 s/div) require trigger position at 0 div on 190-202.
            edits[_TRIGGER_POS_NODE] = _encode_number(Decimal(0))
        else:
            trig_s = _number(nodes[_TRIGGER_POS_NODE])
            if trig_s is not None:
                divs = trig_s / s_per_div
                if divs < _TRIG_POS_MIN:
                    edits[_TRIGGER_POS_NODE] = _encode_number(_TRIG_POS_MIN * s_per_div)
                elif divs > _TRIG_POS_MAX:
                    edits[_TRIGGER_POS_NODE] = _encode_number(_TRIG_POS_MAX * s_per_div)
    return edits


def _encode_trigger_position_190(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    edits = _encode_trigger_position(text, nodes)
    screen = _number(nodes[_TIMEBASE_NODE])
    if screen is not None and screen / _SCREEN_DIVISIONS >= Decimal("0.04") and _number(edits[_TRIGGER_POS_NODE]):
        raise SettingUnavailable("Trigger position is fixed at 0 div at 40 ms/div and slower: choose a faster Timebase")
    return edits


def _encode_trigger_level_190(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    if nodes.get(_TRIGGER_SOURCE_NODE) == b"\x04":
        raise SettingUnavailable("Trigger level cannot be set while Trigger source is Ext")
    return _encode_divs_2byte(text, _TRIGGER_LEVEL_NODE)


def _encode_cursors_190(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    existing = nodes.get(_CURSOR_NODE)
    if existing is None or len(existing) < 6:
        raise ValueError(f"cannot encode Cursors: node {_CURSOR_NODE} is missing or too short")
    data = bytearray(existing)
    if text == "off":
        data[0] &= ~0x80
    else:
        data[0] |= 0x80
        data[3] = _CURSOR_TYPE_CODES_190[text]
    return {_CURSOR_NODE: bytes(data)}


def _encode_cursor_source_190(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    existing = nodes.get(_CURSOR_NODE)
    if existing is None or len(existing) < 6:
        raise ValueError(f"cannot encode Cursor source: node {_CURSOR_NODE} is missing or too short")
    data = bytearray(existing)
    data[2] = _CURSOR_SOURCE_CODES_190[text]
    return {_CURSOR_NODE: bytes(data)}


def _encode_cursor_readout_190(text: str, nodes: dict[int, bytes]) -> dict[int, bytes]:
    existing = nodes.get(_CURSOR_NODE)
    if existing is None or len(existing) < 6:
        raise ValueError(f"cannot encode Cursor readout: node {_CURSOR_NODE} is missing or too short")
    data = bytearray(existing)
    data[5] = _CURSOR_READOUT_CODES_190[text]
    return {_CURSOR_NODE: bytes(data)}


def parse_dmm_function_190(name: str) -> str:
    """Resolve a canonical Fluke 190-202 dedicated DMM function name (accepting common aliases like 'vdc')."""
    text = " ".join(str(name or "").strip().split())
    if text in DMM_FUNCTIONS_190:
        return text
    resolved = _DMM_ALIASES_190.get(text.lower())
    if resolved is not None:
        return resolved
    allowed = ", ".join(DMM_FUNCTIONS_190)
    raise ValueError(f"unknown 190 DMM function {name!r}; choose from: {allowed}")


def encode_dmm_190(
    function: str,
    nodes: dict[int, bytes],
    *,
    relative: bool = False,
    auto_range: bool = True,
    probe: str | None = None,
) -> dict[int, bytes]:
    """Encode a dedicated 4 mm DMM input configuration (`node 40 = 0x02`) for Fluke 190-2ch."""
    canonical = parse_dmm_function_190(function)
    for req in (_VIEW_MODE_NODE, _DMM_FLAGS_NODE, _DMM_PROBE_NODE, _DMM_RANGE_NODE, _DMM_FUNC_NODE):
        if req not in nodes:
            raise ValueError(f"cannot configure DMM: node {req} is missing from the setup block")
    n67, n63_code, n64, _unit = DMM_FUNCTIONS_190[canonical]
    if probe is not None:
        if not canonical.startswith("A "):
            raise ValueError(f"--probe is only used with current functions (A DC, A AC, A AC+DC), not {canonical!r}")
        probe_norm = " ".join(str(probe).strip().split())
        match = next((code for label, code in DMM_CURRENT_PROBES_190.items() if label.lower() == probe_norm.lower()), None)
        if match is None:
            allowed = ", ".join(DMM_CURRENT_PROBES_190)
            raise ValueError(f"unknown DMM current probe {probe!r}; choose from: {allowed}")
        n63_code = match
    flags = (0x40 if auto_range else 0x00) | (0x80 if relative else 0x00)
    edits: dict[int, bytes] = {
        _VIEW_MODE_NODE: b"\x02",
        _DMM_FLAGS_NODE: bytes([flags]),
        _DMM_PROBE_NODE: bytes([n63_code]),
        _DMM_RANGE_NODE: n64,
        _DMM_FUNC_NODE: n67,
    }
    if _DMM_SCALE_NODE in nodes:
        edits[_DMM_SCALE_NODE] = b"\x00\x00\x00" + n67[3:5]
    if _CURSOR_NODE in nodes and nodes[_CURSOR_NODE] and (nodes[_CURSOR_NODE][0] & 0x80):
        # Cursors cannot remain enabled in dedicated DMM mode (`node 40 = 0x02`).
        cursor_off = bytearray(nodes[_CURSOR_NODE])
        cursor_off[0] &= ~0x80
        edits[_CURSOR_NODE] = bytes(cursor_off)
    if _RECORDER_NODE in nodes and nodes[_RECORDER_NODE] != b"\x80":
        edits[_RECORDER_NODE] = b"\x80"
        if _RUN_STOP_NODE in nodes:
            edits[_RUN_STOP_NODE] = b"\x00"
    if AUTO_NODE_190 in nodes and auto_on_190(nodes):
        edits[AUTO_NODE_190] = AUTO_OFF_190
    return edits


def encode_scope_view_190(nodes: dict[int, bytes]) -> dict[int, bytes]:
    """Return from dedicated DMM (or 4-ch Meter) mode to Scope mode (`node 40 = 0x01`, `node 43 = 0x00`)."""
    if _VIEW_MODE_NODE not in nodes:
        raise ValueError("cannot switch to Scope view: node 40 is missing from the setup block")
    edits: dict[int, bytes] = {_VIEW_MODE_NODE: b"\x01"}
    if _METER_VIEW_NODE in nodes:
        edits[_METER_VIEW_NODE] = b"\x00"
    return edits


def parse_reading_spec_190(measurement: str, source: str | None = None) -> tuple[str | None, str]:
    """Parse a 190-2ch reading specification (`"V rms"` + `source="A"`, `"A · Hz"`, or `"off"`)."""
    text = str(measurement or "").strip()
    if text.lower() == "off":
        return None, "off"
    src = None if source is None or not str(source).strip() else str(source).strip().upper()
    kind = text
    if src is None:
        for sep in (" · ", "·", ":", " "):
            head, found, tail = text.partition(sep)
            if found and head.strip().upper() in READING_SOURCES_190:
                src = head.strip().upper()
                kind = tail.strip()
                break
    if src not in READING_SOURCES_190:
        allowed_src = ", ".join(READING_SOURCES_190)
        raise ValueError(f"unknown 190 reading source {src!r}; choose from {allowed_src}")
    if kind not in READING_KINDS_190:
        allowed_kinds = ", ".join(READING_KINDS_190)
        raise ValueError(f"unsupported 190 reading kind {kind!r}; verified kinds are: {allowed_kinds}")
    return src, kind


def decode_reading_slots_190(raw: bytes) -> dict[str, tuple[str, str] | None]:
    """Decode Display R1..R4 (nodes 51, 52, 56, 57) into `(source, kind)` or `None` when off/unknown."""
    nodes = _nodes(raw)
    out: dict[str, tuple[str, str] | None] = {}
    for slot, node_id in READING_SLOT_MAP_190.items():
        data = nodes.get(node_id)
        if data is None or len(data) != _NUMBER_LENGTH or not (data[0] & 0x80):
            out[slot] = None
            continue
        src = _READING_SOURCE_NAMES_190.get(data[1])
        kind = _READING_KIND_NAMES_190.get(data[2])
        out[slot] = (src, kind) if (src is not None and kind is not None) else None
    return out


def encode_reading_slot_190(slot: str, source: str | None, kind: str,
                            nodes: dict[int, bytes]) -> dict[int, bytes]:
    """Encode one Fluke 190-2ch reading slot (`R1`..`R4` -> nodes `51, 52, 56, 57`).

    Pass `kind="off"` to disable the slot while preserving its prior source/kind bytes. When `source == "B"`,
    enables input B (node 20 bit 0x80) in the same setup if B is currently off.
    """
    node_id = READING_SLOT_MAP_190.get(slot)
    if node_id is None:
        raise ValueError(f"unknown 190 reading slot {slot!r}; choose from R1, R2, R3, R4")
    existing = nodes.get(node_id)
    if existing is None or len(existing) != _NUMBER_LENGTH:
        raise ValueError(f"cannot encode {slot}: node {node_id} is missing or not {_NUMBER_LENGTH} bytes")
    if kind == "off":
        data = bytearray(existing)
        data[0] &= ~0x80
        return {node_id: bytes(data)}
    src_code = READING_SOURCES_190.get(source or "")
    if src_code is None:
        raise ValueError(f"unknown 190 reading source {source!r}; choose from A, B")
    kind_spec = READING_KINDS_190.get(kind)
    if kind_spec is None:
        allowed = ", ".join(READING_KINDS_190)
        raise ValueError(f"unsupported 190 reading kind {kind!r}; verified kinds are: {allowed}")
    kind_code, sub3, sub4 = kind_spec
    edits: dict[int, bytes] = {node_id: bytes([0x80, src_code, kind_code, sub3, sub4])}
    if nodes.get(_VIEW_MODE_NODE) == b"\x02":
        edits[_VIEW_MODE_NODE] = b"\x01"
        if _METER_VIEW_NODE in nodes:
            edits[_METER_VIEW_NODE] = b"\x00"
    if source == "B":
        node_20 = nodes.get(20)
        if node_20 is None or len(node_20) < 1:
            raise ValueError("cannot enable input B for reading: node 20 is missing")
        if not (node_20[0] & 0x80):
            edits.update(_encode_bit(20, 0x80, True, nodes))
    return edits


WRITABLE_190: dict[str, WritableSetting] = {
    "A coupling": WritableSetting(
        "A coupling", "choice", ("DC", "AC"),
        lambda text, nodes: _encode_bit(10, 0x40, text == "AC", nodes),
    ),
    "A bandwidth": WritableSetting(
        "A bandwidth", "choice", tuple(_BANDWIDTH_CODES_190),
        lambda text, nodes: _encode_bandwidth(10, text, nodes),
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
        _encode_b_on_190,
    ),
    "B coupling": WritableSetting(
        "B coupling", "choice", ("DC", "AC"),
        lambda text, nodes: _encode_bit(20, 0x40, text == "AC", nodes),
    ),
    "B bandwidth": WritableSetting(
        "B bandwidth", "choice", tuple(_BANDWIDTH_CODES_190),
        lambda text, nodes: _encode_bandwidth(20, text, nodes),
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
        "Timebase", "step", _TIMEBASE_VALUES_190,
        _encode_timebase_190,
    ),
    "Acquisition": WritableSetting(
        "Acquisition", "choice", tuple(_ACQUISITION_CODES_190),
        lambda text, nodes: {_ACQUISITION_NODE: bytes([_ACQUISITION_CODES_190[text]])},
    ),
    "Display": WritableSetting(
        "Display", "choice", tuple(_DISPLAY_CODES_190),
        lambda text, nodes: {_DISPLAY_NODE: bytes([_DISPLAY_CODES_190[text]])},
    ),
    "Trigger position": WritableSetting(
        "Trigger position", "step", _TRIG_POS_PICKS,
        _encode_trigger_position_190,
        grid=(_TRIG_POS_MIN, _TRIG_POS_MAX, Decimal("0.04")),
    ),
    "Trigger type": WritableSetting(
        "Trigger type", "choice", tuple(_TRIGGER_TYPE_CODES_190),
        lambda text, nodes: {_TRIGGER_TYPE_NODE: bytes([_TRIGGER_TYPE_CODES_190[text]])},
    ),
    "Trigger source": WritableSetting(
        "Trigger source", "choice", tuple(_TRIGGER_SOURCE_CODES_190),
        lambda text, nodes: {_TRIGGER_SOURCE_NODE: bytes([_TRIGGER_SOURCE_CODES_190[text]])},
    ),
    "Trigger level": WritableSetting(
        "Trigger level", "step", _DIV_4_PICKS,
        _encode_trigger_level_190,
        grid=(Decimal("-4"), Decimal("4"), Decimal("0.04")),
    ),
    "Trigger slope": WritableSetting(
        "Trigger slope", "choice", tuple(_TRIGGER_SLOPE_CODES_190),
        lambda text, nodes: {_TRIGGER_SLOPE_NODE: bytes([_TRIGGER_SLOPE_CODES_190[text]])},
    ),
    "Trigger mode": WritableSetting(
        "Trigger mode", "choice", tuple(_TRIGGER_MODE_CODES),
        _encode_trigger_mode,
    ),
    "Cursors": WritableSetting(
        "Cursors", "choice", ("off", *_CURSOR_TYPE_CODES_190),
        _encode_cursors_190,
    ),
    "Cursor source": WritableSetting(
        "Cursor source", "choice", tuple(_CURSOR_SOURCE_CODES_190),
        _encode_cursor_source_190,
    ),
    "Cursor readout": WritableSetting(
        "Cursor readout", "choice", tuple(_CURSOR_READOUT_CODES_190),
        _encode_cursor_readout_190,
    ),
}


__all__ = [
    "AUTO_NODE_190",
    "AUTO_OFF_190",
    "DEPENDENT_NODES_190",
    "DMM_CURRENT_PROBES_190",
    "DMM_FUNCTIONS_190",
    "READING_KINDS_190",
    "READING_SLOT_MAP_190",
    "READING_SLOT_NODES_190",
    "READING_SOURCES_190",
    "READING_UNITS_190",
    "WRITABLE_190",
    "auto_on_190",
    "decode_positions",
    "decode_reading_slots_190",
    "decode_scales",
    "decode_settings",
    "encode_dmm_190",
    "encode_reading_slot_190",
    "encode_scope_view_190",
    "parse_dmm_function_190",
    "parse_reading_spec_190",
]
