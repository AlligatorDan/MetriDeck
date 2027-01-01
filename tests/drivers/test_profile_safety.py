"""Supply and load profiles that the output engine could not trust are refused when they are loaded, and what
the CLI makes of two results for one output."""
from __future__ import annotations

import copy

import pytest
import yaml

from metrideck.drivers import loader
from metrideck.drivers.protocols import SafeStateResult
from metrideck.drivers.scpi_profile import checked_safe_state_results, make_fake_profile_driver, parse_profile_dict


@pytest.mark.parametrize("order", [1, -1])
@pytest.mark.parametrize(("outcomes", "worst"), [(("failed", "confirmed"), "failed"),
                                                 (("unconfirmed", "confirmed"), "unconfirmed"),
                                                 (("off!", "confirmed"), "failed")])
def test_of_two_results_for_one_output_the_worse_counts(outcomes, worst, order):
    results = [SafeStateResult("CH1", outcome) for outcome in outcomes[::order]]
    assert [r.outcome for r in checked_safe_state_results(results, ["CH1"])] == [worst]


def _raw(name: str) -> dict:
    return yaml.safe_load((loader._BUNDLED_PROFILES_DIR / f"{name}.yaml").read_text(encoding="utf-8"))


def _without(data: dict, *path: str) -> dict:
    data = copy.deepcopy(data)
    here = data
    for key in path[:-1]:
        here = here[key]
    del here[path[-1]]
    return data


def _with(data: dict, value, *path: str) -> dict:
    data = copy.deepcopy(data)
    here = data
    for key in path[:-1]:
        here = here[key]
    here[path[-1]] = value
    return data


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (_without(_raw("siglent_spd3303x"), "commands", "set_output"), "set_output"),
        (_without(_raw("siglent_sdl1020x"), "commands", "set_input"), "set_input"),
        (_with(_raw("siglent_spd3303x"), "OUTPut {ch},ON", "commands", "set_output", "write"), "on_off"),
        (_with(_raw("siglent_spd3303x"), "OUTPut {on_off}", "commands", "set_output", "write"), "ch"),
        *((_with(_raw("siglent_spd3303x"), text, "commands", cmd, attr), f"{cmd}.*{attr} must contain {{ch}}")
          for cmd, attr, text in (("set_voltage", "write", "VOLTage {value:.4f}"), ("set_voltage", "query", "VOLTage?"),
                                  ("set_current", "write", "CURRent {value:.4f}"), ("set_current", "query", "CURRent?"),
                                  ("read_voltage", "query", "MEASure:VOLTage?"), ("read_current", "query", "MEASure:CURRent?"))),
        (_with(_raw("siglent_spd3303x"), {"outputs": True}, "safe_state"), "off"),
        (_with(_raw("siglent_spd3303x"), {"output": False}, "safe_state"), "output"),
        (_with(_raw("siglent_sdl1020x"), {"input": "on"}, "safe_state"), "off"),
        (_with(_raw("siglent_spd3303x"), {"vmax": 32.0}, "limits", "CH1"), "vmax"),
        (_with(_raw("siglent_spd3303x"), {"v_max": 32.0}, "limits", "CH9"), "CH9"),
        (_with(_raw("siglent_sdl1020x"), {"i_max": 3.0}, "limits", "CC"), "i_max"),
        (_with(_raw("siglent_spd3303x"), "CH1", "channels"), "channels must be a list"),
        (_with(_raw("siglent_spd3303x"), "CH3", "switch_only_channels"), "switch_only_channels must be a list"),
        (_with(_raw("siglent_spd3303x"), ["CH1", "CH1"], "channels"), "named twice"),
        (_with(_raw("siglent_spd3303x"), {"query": "OUTPut? CH1"}, "commands", "read_output_state"), "same state query"),
        (_with(_raw("siglent_spd3303x"), {"query": "SYSTem:STATus?", "bitmask": {"CH1": 4, "CH2": 4}},
               "commands", "read_output_state"), "same state query"),
    ],
)
def test_unsafe_supply_and_load_profiles_are_rejected(data, why):
    with pytest.raises(ValueError, match=why):
        parse_profile_dict(data)


def test_lowercase_load_limits_are_enforced():
    raw = _raw("siglent_sdl1020x")
    raw["limits"] = {"cc": {"max": 1.0}, "cv": {"max": 1.0}, "cr": {"max": 1.0}, "cp": {"max": 1.0}}
    drv = make_fake_profile_driver(parse_profile_dict(raw))
    with pytest.raises(ValueError, match="exceeds"):
        drv.set_level(5.0, mode="CC")


def test_the_unmeasured_channel_can_be_switched_but_not_set_or_read():
    drv = make_fake_profile_driver(loader.REGISTRY.get("siglent-spd3303x").profile)
    drv.set_output("CH3", True)
    assert drv.sim.is_on("CH3")
    assert "CH3" not in drv.channels
    with pytest.raises(ValueError, match="CH3"):
        drv.set_voltage("CH3", 1.0)
    drv.close()


def test_a_supply_without_channels_has_one_called_ch1():
    raw = _raw("owon_spe6103")
    raw.pop("channels", None)
    drv = make_fake_profile_driver(parse_profile_dict(raw))
    assert drv.channels == ("CH1",)
    with pytest.raises(ValueError, match="CH2"):
        drv.set_voltage("CH2", 85.0)
    with pytest.raises(ValueError, match="exceeds"):
        drv.set_voltage("CH1", 85.0)
