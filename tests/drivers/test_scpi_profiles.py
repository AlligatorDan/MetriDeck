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
    make_fake_profile_driver,
    parse_profile_dict,
    parse_scpi_measurement,
)
from metrideck.errors import DsoError, SafeStateError
from metrideck.transport import FakeScpiTransport

BUNDLED_IDS = (
    "owon-xdm1041",
    "siglent-sdm3045x",
    "siglent-spd3303x",
    "owon-spe6103",
    "kiprim-dc310s",
    "siglent-sdl1020x",
    "owon-oel3015",
)


def _fresh_registry() -> DriverRegistry:
    reg = DriverRegistry()
    reg.reload(include_user_profiles=False, include_entry_points=False)
    return reg


@pytest.mark.parametrize(("model", "own", "others"), [
    ("kiprim-dc310s", ["KIPRIM,DC310S,24170001,FV:V5.2.0"],
     ["KIPRIM,DC605S,1,FV:V5.2.0", "KIPRIM,DC310Pro,1,FV:V1.0.0", "KIPRIM,DC620S,1,FV:V2.3.0", "OWON,SPE3103,1,FV:V1.0.0"]),
    ("owon-oel3015", ["OWON,OEL3015,25400385,FV:V1.3.0", "OWON,OEL3015_T,1,FV:V1.5.0"],
     ["OWON,OEL3020,1,FV:V1.5.0", "OWON,OEL1515,1,FV:V1.5.0", "OWON,OEL30150,1,FV:V1.5.0"]),
])
def test_a_relative_with_other_limits_is_not_taken_for_this_model(model, own, others):
    from metrideck.outputs.profile import compiled

    profile = compiled(_fresh_registry().get(model).profile)
    assert all(profile.identity_ok(idn) for idn in own)
    assert not any(profile.identity_ok(idn) for idn in others)


def test_the_oel3015_answers_in_its_own_words():
    """As owners of an OEL1530 saw it: the mode as a whole word in small letters, the input as ON or OFF."""
    from metrideck.outputs.profile import compiled

    load = compiled(_fresh_registry().get("owon-oel3015").profile)
    words = {"CC": "current", "CV": "voltage", "CR": "resistance", "CP": "power"}
    assert {mode: load.parse_mode(word) for mode, word in words.items()} == {mode: mode for mode in words}
    with pytest.raises(DsoError):
        load.parse_mode("dynamic")
    assert load.parse_state("input", "ON") is True and load.parse_state("input", "OFF") is False
    with pytest.raises(DsoError):
        load.parse_state("input", "ERR")
    assert load.parse_setpoint("set_level_cr", "100.00") == 100.0


@pytest.mark.parametrize(("model", "wanted"), [
    ("kiprim-dc310s", {"volts": 30.01}), ("kiprim-dc310s", {"amps": 10.01}),
    ("owon-oel3015", {"mode": "CC", "level": 15.1}), ("owon-oel3015", {"mode": "CV", "level": 301.0}),
    ("owon-oel3015", {"mode": "CR", "level": 7501.0}), ("owon-oel3015", {"mode": "CP", "level": 151.0}),
])
def test_more_than_the_instrument_can_do_is_refused(model, wanted):
    drv = make_fake_profile_driver(_fresh_registry().get(model).profile)
    try:
        with pytest.raises(ValueError):
            drv.apply_input(**wanted) if "mode" in wanted else drv.apply_output("CH1", **wanted)
    finally:
        drv.close()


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


def _heard(drv) -> list[str]:
    seen: list[str] = []
    drv.sim.hook = lambda cmd, _conn: seen.append(cmd)
    return seen


def test_spd3303x_reads_its_outputs_from_the_syst_stat_bitmask():
    """H2: SPD3303X reads output state from the SYSTem:STATus? hex bitfield (bit 4=CH1, bit 5=CH2)."""
    profile = _fresh_registry().get("siglent-spd3303x").profile
    assert profile is not None
    assert profile.pacing_ms >= 50
    assert profile.commands["set_output"].settle_ms >= 300
    assert profile.commands["set_output"].query is None  # never sends unsupported OUTPut? {ch}
    assert profile.parse_state("CH1", "0010") is True     # bare hex, no 0x prefix (Non-blocking #6)
    assert profile.parse_state("CH2", "0010") is False
    assert profile.parse_state("CH2", "0x0030") is True

    drv = make_fake_profile_driver(profile)
    seen = _heard(drv)
    try:
        drv.set_voltage("CH1", 5.0)
        drv.set_current("CH1", 0.5)
        drv.set_output("CH1", True)
        r1, r2 = drv.read_output("CH1"), drv.read_output("CH2")
        assert isinstance(r1, PowerReading)
        assert r1.output_on is True and r2.output_on is False
        assert "SYSTem:STATus?" in seen
        assert not any(c.startswith("OUTPut?") for c in seen)
    finally:
        drv.close()


def test_safe_state_switches_the_other_channels_off_when_one_fails():
    """C2: if CH1 fails in a Safe State, CH2 is still switched OFF before it is reported."""
    profile = _fresh_registry().get("siglent-spd3303x").profile
    drv = make_fake_profile_driver(profile)
    try:
        drv.set_output("CH1", True)
        drv.set_output("CH2", True)
        drv.sim.fail("OUTPut CH1,OFF", when="before", exc=DsoError("CH1 timeout"), count=10)
        with pytest.raises(SafeStateError, match="CH1") as err:
            drv.safe_state()
        assert drv.sim.is_on("CH2") is False
        outcome = {r.channel: r.outcome for r in err.value.results}
        assert outcome["CH1"] == "failed" and outcome["CH2"] != "failed"
    finally:
        drv.abandon()


def test_sdl1020x_real_scpi_mode_words_per_mode_levels_and_limits():
    """H4 & M7: SDL1020X maps CC/CV/CR/CP to CURRent/VOLTage/RESistance/POWer and enforces per-mode limits."""
    profile = _fresh_registry().get("siglent-sdl1020x").profile
    assert profile is not None
    drv = make_fake_profile_driver(profile)
    seen = _heard(drv)
    try:
        drv.set_mode("CV")
        drv.set_level(13.5)                    # (12 V is what it has: that would not be written again)
        assert ":SOURce:FUNCtion VOLTage" in seen
        assert any(c.startswith(":SOURce:VOLTage:LEVel:IMMediate 13.5") for c in seen)

        drv.set_mode("CC")
        drv.set_level(1.25)
        assert ":SOURce:FUNCtion CURRent" in seen
        assert any(c.startswith(":SOURce:CURRent:LEVel:IMMediate 1.25") for c in seen)

        drv.set_input(True)
        rd = drv.read_input()
        assert rd.input_on is True and rd.mode == "CC"

        for bad in (99.0, float("nan"), float("inf"), -1.0):     # > 30 A CC limit, not finite, negative (M7)
            with pytest.raises(ValueError):
                drv.set_level(bad)

        drv.safe_state()
        assert drv.read_input().input_on is False
    finally:
        drv.close()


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
