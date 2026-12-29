"""SCPI's "no reading" and "overload" stay that, whatever unit stands behind them; and what the simulated meters answer."""
import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import CommandSpec, make_fake_profile_driver, parse_scpi_measurement
from metrideck.errors import ScopeTimeout


@pytest.mark.parametrize("unit", ["V", "mV"])
@pytest.mark.parametrize("reply", ["9.91E37", "9.91E37 mV", "9.91E+37 V", "9.91E37mV", "+9.91E37 uV"])
def test_not_a_number_is_no_reading(reply, unit):
    m = parse_scpi_measurement(reply, CommandSpec(query="READ?", unit=unit))
    assert (m.value, m.overload) == (None, False)


@pytest.mark.parametrize("reply", ["9.9E37", "9.9E37 mV", "-9.9E37 mV", "9.9E+37V"])
def test_infinite_is_an_overload(reply):
    m = parse_scpi_measurement(reply, CommandSpec(query="READ?", unit="V"))
    assert (m.value, m.overload) == (None, True)


def test_a_plain_value_is_converted():
    assert parse_scpi_measurement("1.5E3 mV", CommandSpec(query="READ?", unit="V")).value == pytest.approx(1.5)


def test_a_simulated_meter_does_not_answer_what_it_does_not_know():
    driver = make_fake_profile_driver(REGISTRY.get("siglent-sdm3045x").profile)
    tr = driver.transport
    with pytest.raises(ScopeTimeout):
        tr.query("MAES:VOLT:DC?")
    tr.write("CONF:VLOT:DC")
    assert tr.unknown == ["MAES:VOLT:DC?", "CONF:VLOT:DC"]


@pytest.mark.parametrize("model", ["siglent-sdm3045x", "owon-xdm1041"])
def test_a_simulated_meter_knows_every_command_of_its_profile(model):
    driver = make_fake_profile_driver(REGISTRY.get(model).profile)
    tr = driver.transport
    for name in driver.profile.commands:
        if name.startswith("read_"):
            driver.read_measurement(name.removeprefix("read_"))
    for function in driver.profile.functions:
        driver.set_function(function)
    assert tr.unknown == []
