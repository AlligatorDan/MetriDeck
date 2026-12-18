"""Decoding the Fluke 199C's setup nodes (`setup_map_199c`), from its recorded `QS` replies in `fixtures/199c/`.

Nodes are found by their id, never by their place in the block, so the synthetic blocks below put them in other
orders and leave some out.
"""
from __future__ import annotations

from pathlib import Path

from metrideck.instruments.fluke.codec import edit_setup, parse_setup
from metrideck.instruments.fluke.setup_map_199c import (
    WRITABLE_199C, decode_positions, decode_scales, decode_settings,
)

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
        "Timebase": "200 µs/div", "Acquisition": "glitch detect", "Trigger position": "-2.00 div",
        "Trigger source": "B", "Trigger level": "+0.96 div", "Trigger slope": "rising", "Trigger mode": "free run",
        "Reading 1": "V rms",
    }
    assert decode_scales(raw) == {1: 0.5, 2: 2.0}


def test_a_1ms_scope_setup_decodes_to_what_the_meter_showed():
    raw = _fixture("qs_scope_1ms.bin")
    assert decode_settings(raw) == {
        "A": "on", "A coupling": "DC", "A probe": "10:1", "A range": "1 V/div", "A position": "0.00 div",
        "B": "on", "B coupling": "DC", "B probe": "10:1", "B range": "5 V/div", "B position": "-1.00 div",
        "Timebase": "1 ms/div", "Acquisition": "glitch detect", "Trigger position": "-1.96 div",
        "Trigger source": "A",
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
        "Timebase": "200 µs/div", "Acquisition": "glitch detect", "Trigger position": "-2.00 div",
        "Trigger source": "B", "Trigger level": "+1.08 div", "Trigger slope": "rising", "Trigger mode": "free run",
        "Reading 1": "V rms",
    }
    assert decode_scales(raw) == {1: 0.5, 2: 2.0}


def test_a_trigger_source_code_not_in_the_table_is_shown_as_its_bytes():
    raw = _block((11, b"\x03"), (14, bytes.fromhex("00000004ff")), (102, b"\x07"))
    assert decode_settings(raw) == {
        "A probe": "10:1", "A range": "500 mV/div", "Trigger source": "unknown (0x07)",
    }


def test_every_reading_kind_the_picker_writes_decodes_in_reading_1():
    """The bench, 2026-12-14: after the desk set R1 to A · Hz (node 51 = 80 01 0b 0a 08), the settings read
    "Reading 1: unknown (0x80010b0a08)". Every kind the reading picker writes decodes by name."""
    for payload, name in (("8001030101", "V rms"), ("8002020101", "V AC"), ("8001200101", "V AC PWM"),
                          ("8001040101", "V peak-to-peak"), ("80010b0a08", "Hz")):
        assert decode_settings(_block((51, bytes.fromhex(payload))))["Reading 1"] == name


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


import pytest

def test_decode_and_encode_reading_slots_199c_verified_bytes():
    from metrideck.instruments.fluke.setup_map_199c import (
        READING_KINDS_199C,
        decode_reading_slots_199c,
        encode_reading_slot_199c,
        parse_reading_spec_199c,
    )

    raw_meter = _fixture("qs_meter.bin")
    assert decode_reading_slots_199c(raw_meter) == {"R1": ("A", "V rms"), "R2": ("A", "Hz")}
    assert decode_reading_slots_199c(_fixture("qs_scope_1ms.bin")) == {
        "R1": ("A", "V peak-to-peak"),
        "R2": ("A", "Hz"),
    }

    assert parse_reading_spec_199c("A · V rms") == ("A", "V rms")
    assert parse_reading_spec_199c("B · Hz") == ("B", "Hz")
    assert parse_reading_spec_199c("V AC PWM", source="b") == ("B", "V AC PWM")

    nodes = {n.id: n.data for n in parse_setup(raw_meter)}
    # Verify exact bytes for all 5 bench-verified kinds on R1 and R2
    assert encode_reading_slot_199c("R1", "A", "V rms", nodes) == {51: bytes.fromhex("8001030101")}
    assert encode_reading_slot_199c("R1", "A", "V AC", nodes) == {51: bytes.fromhex("8001020101")}
    assert encode_reading_slot_199c("R1", "A", "V AC PWM", nodes) == {51: bytes.fromhex("8001200101")}
    assert encode_reading_slot_199c("R1", "A", "V peak-to-peak", nodes) == {51: bytes.fromhex("8001040101")}
    assert encode_reading_slot_199c("R2", "A", "Hz", nodes) == {52: bytes.fromhex("80010b0a08")}
    assert set(READING_KINDS_199C) == {"V rms", "V AC", "V AC PWM", "V peak-to-peak", "Hz"}

    # Selecting source B automatically enables input B (node 20 bit 0x80) if B was off
    b_off_nodes = dict(nodes)
    b_off_nodes[20] = b"\x00\x00"
    edits = encode_reading_slot_199c("R2", "B", "Hz", b_off_nodes)
    assert edits == {52: bytes.fromhex("80020b0a08"), 20: b"\x80\x00"}

    # Unmapped kind or wrong slot refuses cleanly without guessing
    with pytest.raises(ValueError, match="verified kinds"):
        encode_reading_slot_199c("R1", "A", "V DC", nodes)
    with pytest.raises(ValueError, match="reading slot"):
        encode_reading_slot_199c("R3", "A", "Hz", nodes)


def test_scopemeter_configure_reading_199c_123_and_190(tmp_path):
    from metrideck.errors import FlukeError, RecordingWouldStop
    from metrideck.instruments.fluke import sim190, sim199c
    from metrideck.instruments.fluke.codec import edit_setup
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
    from metrideck.instruments.fluke.setup_map_199c import AUTO_BLOCKER_MESSAGE, decode_reading_slots_199c
    from metrideck.instruments.fluke.sim123 import fake_link as fake_link_123

    # 1. Fluke 199C with AUTO on (fixture default node 115 = 0x1f) refuses before sending PS
    link199 = sim199c.fake_link(mode="scope")
    meter199 = FlukeScopeMeter(link199)
    with pytest.raises(FlukeError) as exc_info:
        meter199.configure_reading("R2", "B · Hz", tmp_path / "b199")
    assert AUTO_BLOCKER_MESSAGE in str(exc_info.value)

    # 2. Fluke 199C with AUTO off (node 115 = 0x00) backs up, writes node 52 + enables B, verifies readback
    link199._port.setup = edit_setup(link199._port.setup, {115: b"\x00", 20: b"\x00\x00"})
    res = meter199.configure_reading("R2", "B · Hz", tmp_path / "b199")
    assert res.backup.is_file()
    assert res.settings["B"] == "on"
    assert decode_reading_slots_199c(meter199.setup().raw)["R2"] == ("B", "Hz")

    # 3. Fluke 199C recording refuses with RecordingWouldStop
    link199._port.recording = True
    with pytest.raises(RecordingWouldStop):
        meter199.configure_reading("R1", "A · V AC", tmp_path / "b199")

    # 4. Fluke 123 configures A.main and B.main (enabling B) with backup + readback, refuses A.sub
    link123 = fake_link_123()
    meter123 = FlukeScopeMeter(link123)
    res123 = meter123.configure_reading("A.main", "Hz", tmp_path / "b123")
    assert res123.backup.is_file()
    assert res123.settings["A reading"] == "Hz"
    res123_b = meter123.configure_reading("B.main", "V AC", tmp_path / "b123")
    assert res123_b.settings["B"] == "on"
    assert res123_b.settings["B reading"] == "V AC"
    with pytest.raises(ValueError, match="A.sub"):
        meter123.configure_reading("A.sub", "Hz", tmp_path / "b123")

    # 5. Fluke 190 Series II refuses clearly as unmapped
    meter190 = FlukeScopeMeter(sim190.fake_link())
    with pytest.raises(FlukeError, match="not mapped"):
        meter190.configure_reading("R1", "A · V rms", tmp_path / "b190")


def test_node_35_decodes_as_the_acquisition_mode():
    """Node 35 is the acquisition mode, with the 190's words (hardware-notes 199C-7): 80 glitch detect, 00 normal."""
    assert decode_settings(_fixture("qs_scope_200us.bin"))["Acquisition"] == "glitch detect"
    assert decode_settings(_fixture("qs_normal_200us.bin"))["Acquisition"] == "normal"
    assert decode_settings(edit_setup(_fixture("qs_scope_200us.bin"), {35: b"\x01"}))["Acquisition"] == "unknown (0x01)"


def test_acquisition_is_writable_with_the_190_words():
    setting = WRITABLE_199C["Acquisition"]
    assert (setting.kind, setting.values) == ("choice", ("glitch detect", "normal", "smooth"))
    assert setting.encode("smooth", {}) == {35: b"\x40"}
    assert list(WRITABLE_199C).index("Acquisition") == list(WRITABLE_199C).index("Timebase") + 1
