"""Tests for declarative YAML SCPI profiles, protocols, quirks, safe_state, limits, and rollback."""
from __future__ import annotations

import pytest

from metrideck.drivers.loader import DriverRegistry
from metrideck.drivers.protocols import (
    ElectronicLoad,
    Measurement,
    PowerReading,
    PowerStimulus,
    ScalarMeter,
)
from metrideck.drivers.scpi_profile import (
    ScpiProfileDriver,
    _FakeClock,
    make_fake_profile_driver,
    parse_profile_dict,
    parse_scpi_measurement,
)
from metrideck.errors import DsoError
from metrideck.transport import FakeScpiTransport

BUNDLED_IDS = (
    "owon-xdm1041",
    "siglent-sdm3045x",
    "siglent-spd3303x",
    "owon-spe6103",
    "siglent-sdl1020x",
)


def _fresh_registry() -> DriverRegistry:
    reg = DriverRegistry()
    reg.reload(include_user_profiles=False, include_entry_points=False)
    return reg


def test_all_bundled_profiles_load_and_match_protocols():
    reg = _fresh_registry()
    for model_id in BUNDLED_IDS:
        entry = reg.get(model_id)
        assert entry is not None, f"missing bundled profile {model_id}"
        assert entry.profile is not None
        assert entry.model.tested_firmware is None  # strict untested labeling

        drv = make_fake_profile_driver(entry.profile)
        try:
            assert drv.identify()
            if entry.profile.archetype == "scalar_meter":
                assert isinstance(drv, ScalarMeter)
                # H3: default readings must be ("primary",) so polling never cycles relays
                assert entry.profile.readings == ("primary",)
            elif entry.profile.archetype == "power_stimulus":
                assert isinstance(drv, PowerStimulus)
            elif entry.profile.archetype == "electronic_load":
                assert isinstance(drv, ElectronicLoad)
        finally:
            drv.close()


def test_owon_xdm1041_fixed_raw_freq_reply_and_conditional_quirk():
    """M10: Test against fixed raw replies (not self-inverting fake) for both buggy & clean firmware."""
    reg = _fresh_registry()
    profile = reg.get("owon-xdm1041").profile
    assert profile is not None

    # Buggy firmware (V3.8): raw "1000000" -> scaled by 0.001 -> 1000.0 Hz
    tr_v38 = FakeScpiTransport(
        lambda cmd: "OWON,XDM1041,SN1,V3.8.0" if cmd == "*IDN?" else ("1000000" if "FREQ" in cmd else "3.301")
    )
    drv_v38 = ScpiProfileDriver(profile, tr_v38, sleep=lambda _s: None, verify_idn=True)
    try:
        freq = drv_v38.read_measurement("freq")
        assert isinstance(freq, Measurement)
        assert freq.value == pytest.approx(1000.0, rel=1e-6)
        assert freq.unit == "Hz"
    finally:
        drv_v38.close()

    # Newer non-buggy firmware (V3.10 & V4.1): raw "1000.0" -> scale stays 1.0 -> 1000.0 Hz (Nit #9)
    for clean_fw in ("OWON,XDM1041,SN1,V3.10.0", "OWON,XDM1041,SN1,V4.1.0"):
        tr_clean = FakeScpiTransport(
            lambda cmd, fw=clean_fw: fw if cmd == "*IDN?" else ("1000.0" if "FREQ" in cmd else "3.301")
        )
        drv_clean = ScpiProfileDriver(profile, tr_clean, sleep=lambda _s: None, verify_idn=True)
        try:
            freq_clean = drv_clean.read_measurement("freq")
            assert freq_clean.value == pytest.approx(1000.0, rel=1e-6)
        finally:
            drv_clean.close()

    # Overload token handling (anchored regex + 9.9E+37 threshold)
    ol_tr = FakeScpiTransport(lambda cmd: "9.9E+37" if "MEAS" in cmd else "OWON,XDM1041,SN,V3.8")
    ol_drv = ScpiProfileDriver(profile, ol_tr, sleep=lambda _s: None)
    try:
        res = ol_drv.read_measurement("vdc")
        assert res.overload is True
        assert res.value is None
    finally:
        ol_drv.close()


def test_spd3303x_real_syst_stat_hex_bitmask_and_timing():
    """H2: SPD3303X reads output state from SYSTem:STATus? hex bitfield (bit 4=CH1, bit 5=CH2)."""
    reg = _fresh_registry()
    profile = reg.get("siglent-spd3303x").profile
    assert profile is not None
    assert profile.pacing_ms >= 50
    assert profile.commands["set_output"].settle_ms >= 300
    assert profile.commands["set_output"].query is None  # never sends unsupported OUTPut? {ch}

    # Test against fixed real hardware replies (0x0010 = CH1 ON, CH2 OFF)
    raw_replies = {
        "*IDN?": "Siglent Technologies,SPD3303X-E,SN01,1.01",
        "MEASure:VOLTage? CH1": "5.001",
        "MEASure:CURRent? CH1": "0.250",
        "CH1:VOLTage?": "5.000",
        "CH1:CURRent?": "0.500",
        "MEASure:VOLTage? CH2": "0.000",
        "MEASure:CURRent? CH2": "0.000",
        "CH2:VOLTage?": "3.300",
        "CH2:CURRent?": "0.500",
        "SYSTem:STATus?": "0010",  # bare hex (no 0x prefix): bit 4 = CH1 ON, bit 5 = CH2 OFF (Non-blocking #6)
    }
    tr = FakeScpiTransport(lambda cmd: raw_replies.get(cmd))
    drv_real = ScpiProfileDriver(profile, tr, sleep=lambda _s: None, verify_idn=True)
    try:
        r1 = drv_real.read_output("CH1")
        r2 = drv_real.read_output("CH2")
        assert r1.output_on is True
        assert r2.output_on is False
        assert "SYSTem:STATus?" in tr.commands
        assert not any(c.startswith("OUTPut?") for c in tr.commands)
    finally:
        drv_real.close()

    # Verify virtual clock pacing & 300 ms output settle delay
    drv = make_fake_profile_driver(profile, virtual_clock=True)
    clock = drv._fake_clock
    assert isinstance(clock, _FakeClock)
    try:
        drv.set_voltage("CH1", 5.0)
        drv.set_current("CH1", 0.5)
        drv.set_output("CH1", True)
        assert any(s >= 0.30 for s in clock.sleeps_s)
        assert any(0.04 <= s <= 0.06 for s in clock.sleeps_s)
        reading = drv.read_output("CH1")
        assert isinstance(reading, PowerReading)
        assert reading.output_on is True
    finally:
        drv.close()


def test_safe_state_continues_turning_off_remaining_channels_when_one_fails():
    """C2: If CH1 fails during safe_state(), CH2 MUST still be turned OFF before raising."""
    reg = _fresh_registry()
    profile = reg.get("siglent-spd3303x").profile
    assert profile is not None

    seen: list[str] = []

    def handler(cmd: str) -> str | None:
        seen.append(cmd)
        if cmd == "OUTPut CH1,OFF":
            raise DsoError("CH1 timeout")
        return None

    tr = FakeScpiTransport(handler)
    drv = ScpiProfileDriver(profile, tr, sleep=lambda _s: None)
    try:
        with pytest.raises(DsoError, match="CH1"):
            drv.safe_state()
        assert "OUTPut CH1,OFF" in seen
        assert "OUTPut CH2,OFF" in seen
    finally:
        drv.close()


def test_preserved_restores_setpoints_and_never_masks_body_exception():
    """C2: preserved() snapshots & restores V/I setpoints and never masks an exception from the body."""
    reg = _fresh_registry()
    profile = reg.get("siglent-spd3303x").profile
    assert profile is not None
    drv = make_fake_profile_driver(profile)
    try:
        drv.set_voltage("CH1", 3.3)
        drv.set_current("CH1", 0.25)
        drv.set_output("CH1", False)

        # Normal exit restores original setpoints (3.3 V / 0.25 A) and output OFF
        with drv.preserved():
            drv.set_voltage("CH1", 12.0)
            drv.set_current("CH1", 1.5)
            drv.set_output("CH1", True)
            assert drv.read_output("CH1").output_on is True

        restored = drv.read_output("CH1")
        assert restored.output_on is False
        assert restored.voltage_set_v == pytest.approx(3.3, abs=1e-3)
        assert restored.current_set_a == pytest.approx(0.25, abs=1e-3)

        # Exception inside body: restores setpoints, forces outputs OFF, AND never masks body exception
        with pytest.raises(RuntimeError, match="body boom"):
            with drv.preserved():
                drv.set_voltage("CH1", 24.0)
                drv.set_output("CH1", True)
                raise RuntimeError("body boom")

        after_err = drv.read_output("CH1")
        assert after_err.output_on is False
        assert after_err.voltage_set_v == pytest.approx(3.3, abs=1e-3)
    finally:
        drv.close()

    # Even if teardown raises while body raised, original body error still propagates (C2)
    fail_off = False

    def failing_handler(cmd: str) -> str | None:
        if fail_off and "OUTPut" in cmd:
            raise DsoError("teardown link dead")
        if cmd == "SYSTem:STATus?":
            return "0x0000"
        if "?" in cmd:
            return "5.000"
        return None

    drv2 = ScpiProfileDriver(profile, FakeScpiTransport(failing_handler), sleep=lambda _s: None)
    try:
        with pytest.raises(ValueError, match="original failure"):
            with drv2.preserved():
                fail_off = True
                raise ValueError("original failure")
    finally:
        drv2.close()


def test_sdl1020x_real_scpi_mode_words_per_mode_levels_and_limits():
    """H4 & M7: SDL1020X maps CC/CV/CR/CP to CURRent/VOLTage/RESistance/POWer and enforces per-mode level & limits."""
    reg = _fresh_registry()
    profile = reg.get("siglent-sdl1020x").profile
    assert profile is not None
    drv = make_fake_profile_driver(profile)
    try:
        drv.set_mode("CV")
        drv.set_level(12.0)
        assert ":SOURce:FUNCtion VOLTage" in drv.transport.commands
        assert ":SOURce:VOLTage:LEVel:IMMediate 12.0000" in drv.transport.commands

        drv.set_mode("CC")
        drv.set_level(1.25)
        assert ":SOURce:FUNCtion CURRent" in drv.transport.commands
        assert ":SOURce:CURRent:LEVel:IMMediate 1.2500" in drv.transport.commands

        drv.set_input(True)
        rd = drv.read_input()
        assert rd.input_on is True
        assert rd.mode == "CC"
        assert rd.current_a == pytest.approx(1.25, abs=0.05)

        # Limits & NaN/inf/negative rejection (M7)
        with pytest.raises(ValueError, match="exceeds"):
            drv.set_level(99.0)  # > 30 A CC limit
        with pytest.raises(ValueError, match="finite"):
            drv.set_level(float("nan"))
        with pytest.raises(ValueError, match="finite"):
            drv.set_level(float("inf"))
        with pytest.raises(ValueError, match=">= 0"):
            drv.set_level(-1.0)

        drv.safe_state()
        assert drv.read_input().input_on is False
        assert drv._canonical_load_mode("") == ""
    finally:
        drv.close()


def test_readback_verify_mismatch_and_none_raise_dso_error():
    """M8: Readback verification fails on both wrong number AND None/overload readback."""
    profile = parse_profile_dict(
        {
            "id": "test-psu",
            "display_name": "Test PSU",
            "archetype": "power_stimulus",
            "connection": "tcp",
            "idn_match": "TEST",
            "channels": ["CH1"],
            "limits": {"CH1": {"v_max": 30.0, "i_max": 3.0}},
            "commands": {
                "set_voltage": {
                    "write": "VOLT {value}",
                    "query": "VOLT?",
                    "readback_verify": True,
                },
                "set_current": {"write": "CURR {value}"},
                "set_output": {"write": "OUTP {on_off}"},
            },
        }
    )
    # Wrong numeric readback
    drv1 = ScpiProfileDriver(profile, FakeScpiTransport(lambda cmd: "1.000" if cmd == "VOLT?" else None), sleep=lambda _s: None)
    try:
        with pytest.raises(DsoError, match="readback"):
            drv1.set_voltage("CH1", 5.0)
    finally:
        drv1.close()

    # Empty / overload (None) readback must ALSO fail (M8)
    drv2 = ScpiProfileDriver(profile, FakeScpiTransport(lambda cmd: "" if cmd == "VOLT?" else None), sleep=lambda _s: None)
    try:
        with pytest.raises(DsoError, match="readback"):
            drv2.set_voltage("CH1", 5.0)
    finally:
        drv2.close()


def test_idn_match_mismatch_raises_on_wrong_instrument():
    """M6: Pointing a PSU profile at a DMM must fail identity verification."""
    reg = _fresh_registry()
    profile = reg.get("siglent-spd3303x").profile
    assert profile is not None
    wrong_tr = FakeScpiTransport(lambda cmd: "OWON,XDM1041,SN1,V3.8" if cmd == "*IDN?" else None)
    with pytest.raises(DsoError, match="does not match"):
        ScpiProfileDriver(profile, wrong_tr, sleep=lambda _s: None, verify_idn=True)


def test_parse_scpi_measurement_regex_offset_and_header_prefix():
    spec = parse_profile_dict(
        {
            "id": "regex-dmm",
            "display_name": "Regex DMM",
            "archetype": "scalar_meter",
            "connection": "serial",
            "readings": ["temp"],
            "commands": {
                "read_temp": {
                    "query": "TEMP?",
                    "unit": "C",
                    "regex": r"T=([-+]?[0-9.]+)",
                    "scale": 1.0,
                    "offset": -273.15,
                },
                "read_plain": {
                    "query": "CH1:VOLT?",
                    "unit": "V",
                },
            },
        }
    ).commands
    m = parse_scpi_measurement("T=300.15 K", spec["read_temp"])
    assert m.value == pytest.approx(27.0, abs=1e-6)
    assert m.unit == "C"

    # Header-prefixed reply like "CH1:VOLT 5.0" must extract 5.0, not 1 from CH1
    m2 = parse_scpi_measurement("CH1:VOLT 5.0", spec["read_plain"])
    assert m2.value == pytest.approx(5.0, abs=1e-6)


@pytest.mark.parametrize(
    "bad_data",
    [
        {},
        {"id": "x", "display_name": "X", "archetype": "scalar_meter", "connection": "bluetooth", "commands": {"a": {"query": "A?"}}},
        {"id": "x", "display_name": "X", "archetype": "telepathy", "connection": "tcp", "commands": {"a": {"query": "A?"}}},
        {"id": "x", "display_name": "X", "archetype": "scalar_meter", "connection": "tcp", "commands": {"foo": {"settle_ms": 10}}},
        # M9: unknown template placeholder & bad format spec caught at load time
        {"id": "x", "display_name": "X", "archetype": "power_stimulus", "connection": "tcp", "commands": {"set_voltage": {"write": "{chan}:VOLT {value}"}}},
        {"id": "x", "display_name": "X", "archetype": "power_stimulus", "connection": "tcp", "commands": {"set_voltage": {"write": "{ch}:VOLT {value:.4q}"}}},
    ],
)
def test_malformed_profile_raises_value_error(bad_data):
    with pytest.raises(ValueError):
        parse_profile_dict(bad_data)
