"""The compiled profile of a supply or load: everything the engine relies on is checked once, at load time."""
from __future__ import annotations

import copy
import math

import pytest
import yaml

from metrideck.drivers import loader
from metrideck.drivers.protocols import SafeStateResult
from metrideck.drivers.scpi_profile import parse_profile_dict
from metrideck.errors import ProtocolError
from metrideck.outputs.profile import compiled, decode_results, validate_results


def _raw(name: str) -> dict:
    return yaml.safe_load((loader._BUNDLED_PROFILES_DIR / f"{name}.yaml").read_text(encoding="utf-8"))


def _supply(**changes) -> dict:
    data = _raw("siglent_spd3303x")
    data.update(copy.deepcopy(changes))
    return data


def _compile(data: dict):
    return compiled(parse_profile_dict(data, source="test"))


@pytest.mark.parametrize("name", ["siglent_spd3303x", "siglent_sdl1020x", "owon_spe6103"])
def test_every_bundled_supply_and_load_compiles(name):
    p = _compile(_raw(name))
    assert p.outputs and all(isinstance(ch, str) for ch in p.outputs)


def test_a_channel_limit_overrides_the_default_one_bound_at_a_time():
    p = _compile(_supply(limits={"default": {"v_max": 30.0, "i_max": 3.0}, "CH1": {"v_max": 10.0}}))
    assert p.limit("CH1", "v_max") == 10.0
    assert p.limit("CH1", "i_max") == 3.0          # not lost because CH1 names only its voltage
    assert p.limit("CH2", "v_max") == 30.0


def test_a_settable_channel_without_a_limit_is_refused():
    with pytest.raises(ValueError, match="CH2.*i_max"):
        _compile(_supply(limits={"CH1": {"v_max": 32.0, "i_max": 3.2}, "CH2": {"v_max": 32.0}}))


def test_a_load_mode_without_a_limit_is_refused():
    data = _raw("siglent_sdl1020x")
    del data["limits"]["CP"]
    with pytest.raises(ValueError, match="CP"):
        _compile(data)


def test_a_protected_profile_needs_an_identity_pattern():
    with pytest.raises(ValueError, match="idn_match"):
        _compile(_supply(idn_match=""))


def test_the_owon_profile_accepts_only_the_model_its_limits_are_for():
    p = _compile(_raw("owon_spe6103"))
    assert p.identity_ok("OWON,SPE6103,123,V1.0")
    for other in ("OWON,SPE3103,123,V1.0", "OWON,SPE6102,123,V1.0", "OWON,SPE3102,123,V1.0"):
        assert not p.identity_ok(other)


def test_channel_names_may_not_differ_only_in_case():
    with pytest.raises(ValueError, match="twice"):
        _compile(_supply(channels=["CH1", "ch1"], limits={"default": {"v_max": 1.0, "i_max": 1.0}}))


@pytest.mark.parametrize("change", [{"scale": 1000.0}, {"offset": 0.5}])
def test_a_setting_with_a_scale_is_refused(change):
    """It went out as it was given: 5 V as 5 mV, or the other way round."""
    data = _supply()
    data["commands"]["set_voltage"].update(change)
    with pytest.raises(ValueError, match="set_voltage.*only readings"):
        _compile(data)


@pytest.mark.parametrize("tol", [0.0, -1.0, math.inf, math.nan])
def test_a_readback_tolerance_must_be_a_positive_finite_number(tol):
    data = _supply()
    data["commands"]["set_voltage"]["verify_tol"] = tol
    with pytest.raises(ValueError, match="verify_tol"):
        _compile(data)


@pytest.mark.parametrize("reply, on", [("0x0010", True), ("0010", True), ("0x0000", False), (" 0x20 ", False)])
def test_the_state_of_a_bitmask_output_is_read_strictly(reply, on):
    assert _compile(_supply()).parse_state("CH1", reply) is on


@pytest.mark.parametrize("reply", ["ERR -113", "0x10 junk", "", "0x", "16.0", "ON"])
def test_anything_else_is_no_state_at_all(reply):
    with pytest.raises(ProtocolError):
        _compile(_supply()).parse_state("CH1", reply)


@pytest.mark.parametrize("reply, on", [("1", True), ("0", False), ("ON", True), ("off", False), (" 1\n", True)])
def test_a_plain_state_reply(reply, on):
    assert _compile(_raw("siglent_sdl1020x")).parse_state("input", reply) is on


@pytest.mark.parametrize("reply", ["1.0", "2", "ONE", "1;0", "ERR"])
def test_a_plain_state_reply_that_is_not_one(reply):
    with pytest.raises(ProtocolError):
        _compile(_raw("siglent_sdl1020x")).parse_state("input", reply)


def test_a_switch_only_output_has_no_state_to_read():
    p = _compile(_supply())
    assert not p.reportable("CH3") and p.reportable("CH1")
    with pytest.raises(ProtocolError):
        p.parse_state("CH3", "0x0000")


@pytest.mark.parametrize("reply, value", [("3.3000", 3.3), ("3.3V", 3.3), (" 3.3 V ", 3.3), ("+1.5e0", 1.5)])
def test_a_setpoint_is_read_strictly(reply, value):
    assert _compile(_supply()).parse_setpoint("set_voltage", reply) == pytest.approx(value)


@pytest.mark.parametrize("reply", ["CH1:VOLT 3.3", "ERR 5", "nan", "inf", "3.3 A", "3.3 3.4", ""])
def test_a_setpoint_reply_with_anything_else_in_it_is_refused(reply):
    with pytest.raises(ProtocolError):
        _compile(_supply()).parse_setpoint("set_voltage", reply)


def test_only_the_profiles_own_single_queries_may_be_sent_raw():
    p = _compile(_supply())
    for ok in ("SYSTem:STATus?", "system:status?", "CH2:VOLTage?", "MEASure:CURRent? CH1", "*IDN?"):
        assert p.canonical_query(ok), ok
    for bad in ("OUTPut CH1,ON", "SYSTem:STATus?;OUTPut CH1,ON", "CH9:VOLTage?", "*RST", "OUTPut CH1,ON?",
                "MEAS:VOLT? CH1"):
        assert p.canonical_query(bad) is None, bad


def test_commands_come_out_formatted():
    p = _compile(_supply())
    assert p.switch_command("CH2", True) == "OUTPut CH2,ON"
    assert p.state_query("CH1") == "SYSTem:STATus?"
    assert p.setpoint_write("set_current", "CH1", 0.25) == "CH1:CURRent 0.2500"


@pytest.mark.parametrize("write, value, sent", [
    ("{ch}:VOLTage {value:.3f}", 5 / 3, 1.667), ("{ch}:VOLTage {value}", 5 / 3, 5 / 3), ("{ch}:VOLTage {value:.2e}", 5 / 3, 1.67),
    ("{ch}:VOLTage {value:.1%}", 0.25, 0.25)])      # (not a plain number: as it was asked for)
def test_the_number_that_is_sent_has_the_decimals_of_the_command(write, value, sent):
    data = _supply()
    data["commands"]["set_voltage"]["write"] = write
    assert _compile(data).sent_value("set_voltage", value) == sent


def test_the_window_for_late_commands_has_a_default_and_can_be_set():
    assert _compile(_supply()).late_command_window_s == 3.0
    assert _compile(_supply(late_command_window_ms=500)).late_command_window_s == 0.5
    with pytest.raises(ValueError, match="late_command_window_ms"):
        _compile(_supply(late_command_window_ms=-1))


def test_a_result_has_one_outcome_for_every_output_and_nothing_else():
    good = [SafeStateResult("CH1", "confirmed"), SafeStateResult("CH2", "failed", "x")]
    assert validate_results(good, ("CH1", "CH2")) == good
    for bad in ([good[0]], good + [SafeStateResult("CH9", "confirmed")], good + [good[0]],
                [good[0], SafeStateResult("CH2", "fine")]):
        with pytest.raises(ProtocolError):
            validate_results(bad, ("CH1", "CH2"))


def test_a_malformed_answer_never_confirms_anything():
    raw = [{"channel": "CH1", "outcome": "confirmed"}]           # CH2 is missing
    results = decode_results(raw, ("CH1", "CH2"))
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "failed"), ("CH2", "failed")]
    assert "incomplete" in results[0].detail
    assert decode_results("nonsense", ("CH1",))[0].outcome == "failed"
    assert decode_results([{"channel": "CH1", "outcome": "confirmed", "detail": ""}], ("CH1",))[0].outcome \
        == "confirmed"


@pytest.mark.parametrize("query", ["OUTPut CH1,ON", "MEASure:VOLTage? CH1;OUTPut CH1,ON"])
def test_a_query_that_is_not_a_single_query_is_refused(query):
    data = _supply()
    data["commands"]["read_voltage"]["query"] = query
    with pytest.raises(ValueError, match="not a single query"):
        _compile(data)


def test_a_query_with_a_second_line_is_refused_and_never_taken_raw():
    data = _supply()
    data["commands"]["read_voltage"]["query"] = "MEASure:VOLTage? {ch}\nOUTPut {ch},ON"
    with pytest.raises(ValueError, match="not a single query"):
        _compile(data)
    p = _compile(_supply())
    own = next(q for q in p.queries.values() if q.startswith("MEAS"))
    assert p.canonical_query(own) == p.canonical_query(own.lower()) == own                # what is sent is the profile's own text
    for raw in (own + "\nOUTPut CH1,ON", own + "\r", own + "\x00", own + ";*RST"):
        assert p.canonical_query(raw) is None
