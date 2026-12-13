"""Decoding the Fluke 199C's setup nodes (`setup_map_199c`), from its recorded `QS` replies in `fixtures/199c/`.

Nodes are found by their id, never by their place in the block, so the synthetic blocks below put them in other
orders and leave some out.
"""
from __future__ import annotations

from pathlib import Path

from metrideck.instruments.fluke.codec import parse_setup
from metrideck.instruments.fluke.setup_map_199c import decode_positions, decode_scales, decode_settings

FIXTURES = Path(__file__).parent / "fixtures" / "199c"


def _block(*nodes: tuple[int, bytes]) -> bytes:
    """A `QS` reply made of these nodes in this order; the last one carries the 0xA0 closing mark."""
    out = bytearray(b"#0")
    for index, (node_id, data) in enumerate(nodes):
        head = 0xA0 if index == len(nodes) - 1 else 0x20
        out += bytes([head, node_id]) + len(data).to_bytes(2, "big") + data + bytes([sum(data) & 0xFF])
    return bytes(out) + b"\r"


def _nodes(raw: bytes) -> list[tuple[int, bytes]]:
    return [(node.id, node.data) for node in parse_setup(raw)]


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_a_200us_scope_setup_decodes_to_what_the_meter_showed():
    raw = _fixture("qs_scope_200us.bin")
    assert decode_settings(raw) == {
        "A": "on", "A coupling": "DC", "A probe": "10:1", "A range": "500 mV/div", "A position": "0.00 div",
        "B": "on", "B coupling": "DC", "B probe": "10:1", "B range": "2 V/div", "B position": "-1.00 div",
        "Timebase": "200 µs/div", "Trigger position": "-2.00 div", "Trigger source": "B",
        "Trigger level": "+0.96 div", "Trigger slope": "rising", "Trigger mode": "free run",
        "Reading 1": "V rms",
    }
    assert decode_scales(raw) == {1: 0.5, 2: 2.0}


def test_a_1ms_scope_setup_decodes_to_what_the_meter_showed():
    raw = _fixture("qs_scope_1ms.bin")
    assert decode_settings(raw) == {
        "A": "on", "A coupling": "DC", "A probe": "10:1", "A range": "1 V/div", "A position": "0.00 div",
        "B": "on", "B coupling": "DC", "B probe": "10:1", "B range": "5 V/div", "B position": "-1.00 div",
        "Timebase": "1 ms/div", "Trigger position": "-1.96 div", "Trigger source": "A",
        "Trigger level": "+0.48 div", "Trigger slope": "rising", "Trigger mode": "free run",
        "Reading 1": "V peak-to-peak",
    }
    assert decode_scales(raw) == {1: 1.0, 2: 5.0}


def test_positions_are_mapped_on_the_199c():
    assert decode_positions(_fixture("qs_scope_200us.bin")) == {1: 0.0, 2: -1.0}
    assert decode_positions(_fixture("qs_scope_1ms.bin")) == {1: 0.0, 2: -1.0}


def test_a_meter_mode_setup_decodes_and_still_holds_the_scope_ranges():
    """qs_meter.bin was recorded in meter mode (README), and its block still carries the scope's ranges, timebase
    and trigger, which decode as they do in a scope setup. Its node 12 (the function) is not in the block."""
    raw = _fixture("qs_meter.bin")
    assert decode_settings(raw) == {
        "A": "on", "A coupling": "DC", "A probe": "10:1", "A range": "500 mV/div", "A position": "0.00 div",
        "B": "on", "B coupling": "DC", "B probe": "10:1", "B range": "2 V/div", "B position": "-1.00 div",
        "Timebase": "200 µs/div", "Trigger position": "-2.00 div", "Trigger source": "B",
        "Trigger level": "+1.08 div", "Trigger slope": "rising", "Trigger mode": "free run",
        "Reading 1": "V rms",
    }
    assert decode_scales(raw) == {1: 0.5, 2: 2.0}


def test_a_trigger_source_code_not_in_the_table_is_shown_as_its_bytes():
    raw = _block((11, b"\x03"), (14, bytes.fromhex("00000004ff")), (102, b"\x07"))
    assert decode_settings(raw) == {
        "A probe": "10:1", "A range": "500 mV/div", "Trigger source": "unknown (0x07)",
    }


def test_a_timebase_missing_from_the_block_leaves_its_key_out():
    raw = _block(
        (11, b"\x03"), (14, bytes.fromhex("00000004ff")),
        (21, b"\x03"), (24, bytes.fromhex("00000010ff")),
        (102, b"\x01"),
    )
    settings = decode_settings(raw)
    assert "Timebase" not in settings
    assert settings["Trigger source"] == "B"
    assert decode_scales(raw) == {1: 0.5, 2: 2.0}


def test_a_node_of_the_wrong_length_is_shown_as_its_bytes():
    raw = _block((111, b"\x00\x00\x18"), (11, b"\x03"), (14, bytes.fromhex("00000004ff")))
    assert decode_settings(raw)["Timebase"] == "unknown (0x000018)"
    assert decode_settings(raw)["A range"] == "500 mV/div"
    assert decode_scales(raw) == {1: 0.5}


def test_unknown_probe_leaves_range_unknown_and_omits_scale():
    raw = _block((11, b"\x0e"), (14, bytes.fromhex("00000004ff")))
    settings = decode_settings(raw)
    assert settings["A probe"] == "unknown (0x0e)"
    assert settings["A range"] == "unknown (0x00000004ff)"
    assert decode_scales(raw) == {}


def test_the_nodes_are_found_by_id_not_by_their_place_in_the_block():
    nodes = _nodes(_fixture("qs_scope_1ms.bin"))
    reordered = _block(*reversed(nodes))
    assert decode_settings(reordered) == decode_settings(_fixture("qs_scope_1ms.bin"))
    assert decode_scales(reordered) == {1: 1.0, 2: 5.0}
