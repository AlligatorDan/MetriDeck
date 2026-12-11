"""R9-10: the driver's three state refusals raise one typed exception, `SettingUnavailable`, with the
same message texts they have always raised. Because it subclasses `ValueError`, every existing caller
and test keeps working; the hardware test wrapper skips on this type alone, never on message fragments."""
import pytest

from freescope.instruments.fluke.setup_map_199c import WRITABLE_199C
from freescope.instruments.fluke.writable import SettingUnavailable, parse_value


def test_setting_unavailable_is_a_value_error():
    assert issubclass(SettingUnavailable, ValueError)


def test_reading_using_b_raises_setting_unavailable():
    """Site 1: `setup_map_199c._encode_b_on` - `B` off while a reading uses input B."""
    nodes = {51: b"\x80\x02\x03\x01\x01"}          # reading 1 on, takes input B
    with pytest.raises(SettingUnavailable) as caught:
        WRITABLE_199C["B"].encode("off", nodes)
    assert str(caught.value) == (
        "Reading 1 uses input B: move it to input A on the meter first")


def test_trigger_level_with_ext_source_raises_setting_unavailable():
    """Site 2: `setup_map_199c._encode_trigger_level` - the trigger source is Ext."""
    with pytest.raises(SettingUnavailable) as caught:
        WRITABLE_199C["Trigger level"].encode("+0.50 div", {102: b"\x02"})
    assert str(caught.value) == (
        "Trigger level cannot be set while Trigger source is Ext")


def test_range_on_an_unoffered_probe_raises_setting_unavailable():
    """Site 3: `writable.parse_value`'s probe branch - the current probe is not an offered voltage ratio."""
    with pytest.raises(SettingUnavailable) as caught:
        parse_value(WRITABLE_199C["A range"], "2 V/div", {"A probe": "current clamp"})
    assert str(caught.value) == (
        "cannot set A range: A probe is 'current clamp'")