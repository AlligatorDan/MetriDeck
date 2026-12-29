"""A log says what its numbers are in, or that nobody knows."""
from __future__ import annotations

import numpy as np
import pytest

from metrideck.cli_fluke import _write_trend_csv
from metrideck.datalog import ScpiProfileSource
from metrideck.drivers.protocols import Measurement
from metrideck.drivers.scpi_profile import CommandSpec, parse_scpi_measurement
from metrideck.instruments.fluke import TrendRecord
from metrideck.instruments.openlcr.fake import FakeLCRLink
from metrideck.instruments.openlcr.protocol import OpenLcrError

from .test_wrong_rows import _driver


def test_the_log_says_that_the_unit_of_primary_is_not_known():
    driver = _driver(read_primary="", read_vdc="V")
    driver.read_measurements = lambda names: {name: Measurement(1.5, unit="V" if name == "vdc" else "") for name in names}
    source = ScpiProfileSource(driver)
    assert source.units(["primary", "vdc"]) == {"primary": None, "vdc": "V"}
    source.read(["primary", "vdc"])
    assert source.slot_sources() == {"primary": ("whatever the instrument is set to", None)}


def test_a_unit_that_comes_with_the_reading_is_kept():
    got = parse_scpi_measurement("3.3 mA", CommandSpec(query="READ?"))
    assert (got.value, got.unit) == (pytest.approx(3.3e-3), "A")


def test_lists_of_different_length_are_written_in_full(tmp_path):
    record = TrendRecord.__new__(TrendRecord)
    for name, value in {"unit": "V", "step_s": 1.0, "minimum": np.array([1.0, 2.0]), "maximum": np.array([3.0, 4.0, 5.0])}.items():
        object.__setattr__(record, name, value)
    _write_trend_csv(record, tmp_path / "t.csv")
    assert (tmp_path / "t.csv").read_text().split() == ["time_s,min", "[V],max", "[V]", "0,1,3", "1,2,4", "2,,5"]


def test_the_simulated_lcr_meter_says_what_it_cannot_do():
    link = FakeLCRLink()
    with pytest.raises(OpenLcrError, match="simulated LC1020E does not do CAL:DUMP"):
        link.query("CAL:DUMP?")
    assert "undefined command" in link.query("NONSENSE?")
