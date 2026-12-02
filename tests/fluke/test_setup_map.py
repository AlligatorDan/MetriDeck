"""Decoding the setup nodes mapped on the bench (docs/hardware-notes.md, F5b). Each recording in
`setup_map/` is named for the one change made on the meter before it was read; the expected settings
below follow from that change and the node map. Nothing is decoded that F5b did not establish."""
from pathlib import Path

import pytest

from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.codec import SetupNode, parse_setup
from freescope.instruments.fluke.setup_map_123 import decode_settings

MAP = Path(__file__).parent / "setup_map"

OWNER = {"TrendPlot": "off", "A": "on", "B": "on", "A coupling": "DC", "B coupling": "DC",
         "A probe": "1:1", "B probe": "1:1", "A range": "500 mV/div", "B range": "2 V/div",
         "Timebase": "500 µs/div", "Trigger source": "B", "Trigger slope": "rising",
         "Trigger level (raw)": "104"}


def owner(**changes):
    return {**OWNER, **changes}


def without(settings, *keys):
    return {k: v for k, v in settings.items() if k not in keys}


A_2V_B_5V = {"A range": "2 V/div", "B range": "5 V/div"}
EXPECTED = {
    "00_trend_on_baseline.bin": owner(TrendPlot="on"),
    "01_trend_off.bin": owner(),
    "02_a_range_1V.bin": owner(**{"A range": "1 V/div"}),
    "03_a_range_2V.bin": owner(**{"A range": "2 V/div"}),
    "04_b_range_5V.bin": owner(**A_2V_B_5V),
    "05_a_coupling_menu_AC.bin": owner(**A_2V_B_5V, **{"A coupling": "AC"}),
    "06_a_meter_coupling_ACDC.bin": owner(**A_2V_B_5V),
    "07_b_off.bin": owner(**A_2V_B_5V, B="off"),
    "08_b_on.bin": owner(**A_2V_B_5V),
    "09_timebase_1ms.bin": owner(**A_2V_B_5V, Timebase="1 ms/div"),
    "10_trigger_source_A.bin": owner(**A_2V_B_5V, Timebase="1 ms/div", **{
        "Trigger source": "A", "Trigger level (raw)": "438"}),
    "11_trigger_slope_falling.bin": owner(**A_2V_B_5V, Timebase="1 ms/div", **{
        "Trigger source": "A", "Trigger slope": "falling", "Trigger level (raw)": "438"}),
    "12_trigger_level_up1div.bin": owner(**A_2V_B_5V, Timebase="1 ms/div", **{
        "Trigger source": "A", "Trigger slope": "falling", "Trigger level (raw)": "762"}),
    # ohms mode: B off, the ranges are not volts, the timebase and the trigger changed
    "13_meter_ohms.bin": without(owner(B="off", Timebase="20 µs/div", **{
        "Trigger source": "A", "Trigger level (raw)": "72"}), "A range", "B range"),
    "14_back_to_scope_vdc.bin": owner(B="off", Timebase="1 ms/div", **{
        "A range": "200 mV/div", "B range": "5 V/div", "Trigger source": "A",
        "Trigger level (raw)": "72"}),
    "15_a_probe_10to1.bin": owner(B="off", Timebase="1 ms/div", **{
        "A probe": "10:1", "A range": "2 V/div", "B range": "5 V/div", "Trigger source": "A",
        "Trigger level (raw)": "72"}),
    "16_restored_owner.bin": owner(),
}


def test_every_recording_has_an_expectation():
    assert {p.name for p in MAP.glob("*.bin")} == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_recorded_block_decodes_to_the_expected_settings(name):
    assert decode_settings((MAP / name).read_bytes()) == EXPECTED[name]


def test_settings_come_in_the_documented_order():
    assert list(decode_settings((MAP / "01_trend_off.bin").read_bytes())) == [
        "TrendPlot", "A", "B", "A coupling", "B coupling", "A probe", "B probe", "A range", "B range",
        "Timebase", "Trigger source", "Trigger slope", "Trigger level (raw)"]


# ---- codes the bench never showed, and nodes that are not there -----------------------------------------

def rebuild(raw, edits=None, drop=()):
    """The block `raw` with some nodes' data replaced (`edits`: id to bytes) or removed, checksums fixed."""
    out = bytearray(b"#0")
    for node in (n for n in parse_setup(raw) if n.id not in drop):
        data = (edits or {}).get(node.id, node.data)
        out += bytes([0xA0 if node.last else 0x20, node.id]) + len(data).to_bytes(2, "big")
        out += data + bytes([sum(data) & 0xff])
    return bytes(out) + b"\r"


BASE = (MAP / "01_trend_off.bin").read_bytes()


def test_the_rebuild_helper_is_faithful():
    assert rebuild(BASE) == BASE
    node = next(n for n in parse_setup(rebuild(BASE, {14: b"\x00\x08\x00"})) if n.id == 14)
    assert node == SetupNode(14, b"\x00\x08\x00", False)


@pytest.mark.parametrize("edits, key, shown", [
    ({11: b"\x02"}, "A probe", "unknown (0x02)"),
    ({21: b"\x00"}, "B probe", "unknown (0x00)"),
    ({14: b"\x00\x20\x00"}, "A range", "unknown (0x002000)"),
    ({24: b"\x00\x01\x00"}, "B range", "unknown (0x000100)"),
    ({102: b"\x02"}, "Trigger source", "unknown (0x02)"),
    ({111: b"\x00\x00\xfd"}, "Timebase", "unknown (0x0000fd)"),
    ({111: b"\x00\x05\xfd\x00"}, "Timebase", "unknown (0x0005fd00)"),
])
def test_an_unseen_code_is_shown_as_unknown_not_guessed(edits, key, shown):
    assert decode_settings(rebuild(BASE, edits))[key] == shown


def test_a_range_with_an_unknown_probe_is_unknown():
    settings = decode_settings(rebuild(BASE, {11: b"\x02"}))
    assert settings["A range"] == "unknown (0x000400)"
    assert settings["B range"] == "2 V/div"


def test_a_node_that_is_too_short_is_shown_as_unknown():
    assert decode_settings(rebuild(BASE, {111: b"\x00"}))["Timebase"] == "unknown (0x00)"


def test_a_missing_node_leaves_its_keys_out():
    settings = decode_settings(rebuild(BASE, drop=(31, 20, 111, 103)))
    for key in ("TrendPlot", "B", "B coupling", "Timebase", "Trigger level (raw)"):
        assert key not in settings
    assert settings["A"] == "on" and settings["B range"] == "2 V/div"
    assert settings["Trigger source"] == "B"


def test_ranges_are_left_out_when_the_function_node_is_missing_or_not_volts():
    assert not {"A range", "B range"} & set(decode_settings(rebuild(BASE, drop=(12,))))
    ohms = decode_settings(rebuild(BASE, {12: b"\x01\x03\x01\x01\x00\x00"}))
    assert not {"A range", "B range"} & set(ohms)


@pytest.mark.parametrize("a_range, probe, shown", [
    (b"\x00\x04\x00", b"\x01", "500 mV/div"),
    (b"\x00\x04\x00", b"\x03", "5 V/div"),             # 0.5 x 10 must not print 5.000000001
    (b"\x00\x10\x01", b"\x03", "200 V/div"),
    (b"\x00\x08\xfe", b"\x01", "10 mV/div"),
    (b"\x00\x04\xfd", b"\x01", "500 µV/div"),
    (b"\x00\x10\xff", b"\x03", "2 V/div"),
])
def test_range_formatting(a_range, probe, shown):
    assert decode_settings(rebuild(BASE, {14: a_range, 11: probe}))["A range"] == shown


@pytest.mark.parametrize("node, shown", [
    (b"\x00\x05\xfd", "500 µs/div"), (b"\x00\x01\xfe", "1 ms/div"), (b"\x00\x02\xfc", "20 µs/div"),
    (b"\x00\x01\xff", "10 ms/div"), (b"\x00\x01\x00", "100 ms/div"), (b"\x00\x02\x01", "2 s/div"),
    (b"\x00\x05\xfa", "500 ns/div"),
])
def test_timebase_formatting(node, shown):
    assert decode_settings(rebuild(BASE, {111: node}))["Timebase"] == shown


# ---- on the model ---------------------------------------------------------------------------------------

def test_settings_on_the_model_decode_the_present_setup():
    with Fluke123.open(None, fake=True) as meter:
        assert meter.settings() == decode_settings(meter.setup().raw)
        assert meter.settings()["Timebase"] == "500 µs/div"


def test_decode_scales_returns_numeric_volts_per_div_with_probe_applied():
    from freescope.instruments.fluke.setup_map_123 import decode_scales

    assert decode_scales((MAP / "01_trend_off.bin").read_bytes()) == {1: 0.5, 2: 2.0}
    assert decode_scales((MAP / "15_a_probe_10to1.bin").read_bytes()) == {1: 2.0, 2: 5.0}
    assert decode_scales((MAP / "13_meter_ohms.bin").read_bytes()) == {}
    assert decode_scales(rebuild(BASE, drop=(12,))) == {}
    assert decode_scales(rebuild(BASE, {14: b"\x00\x20\x00"})) == {2: 2.0}
    assert decode_scales(rebuild(BASE, {11: b"\x02"})) == {2: 2.0}
