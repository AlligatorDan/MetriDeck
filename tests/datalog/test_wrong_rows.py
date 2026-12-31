"""What a log says about its values: their unit, their time, and why there is none."""
from __future__ import annotations

import csv
import json
import math
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from metrideck.datalog import CsvLogWriter, LogDefinition, LogRunner, ReadingRef, export_log_parquet, header_units
from metrideck.datalog.definition import TriggerRule
from metrideck.datalog.sources import OpenLcrSource, ScpiProfileSource, ScpiScopeSource
from metrideck.drivers.scpi_profile import CommandSpec, ScpiProfile
from metrideck.instruments.openlcr.driver import OpenLCR
from metrideck.instruments.openlcr.fake import CapacitorDut, FakeLCRLink, InductorDut

from .test_correlation import STARTED, ScriptedSource, StepClock

REF = ReadingRef("fluke123", "A.main")


def _run(tmp_path, source, readings=(REF,), rows=3, **definition):
    d = LogDefinition(name="Run", readings=tuple(readings), interval_s=1.0, max_rows=rows, **definition)
    clock, sources = StepClock(), {source.id: source}
    source.clock = clock
    writer = CsvLogWriter(tmp_path, d, sources, started=STARTED, units=header_units(d, sources))
    marks: list[int] = []
    runner = LogRunner(d, sources, writer, clock=clock.now, now=clock.pc,
                       on_notice=lambda kind, event: marks.append(event["row"]) if kind == "bookmark" else None)
    stop = SimpleNamespace(is_set=lambda: False, set=lambda: None,
                           wait=lambda s=None: clock.advance(max(s or 0, 0)) and False)
    runner.stop_event = stop
    assert runner.run() == "rows"
    table = list(csv.DictReader(writer.csv_path.read_text(encoding="utf-8").splitlines()))
    events = [json.loads(line) for line in writer.journal_path.read_text(encoding="utf-8").splitlines()]
    return table, events, marks


class SlowSource(ScriptedSource):
    def read(self, readings):
        self.clock.advance(0.7)                                 # the instrument takes its time
        return super().read(readings)


def test_the_time_of_a_row_is_when_it_was_asked_for(tmp_path):
    """It was when the last instrument had answered, while `elapsed_s` was from before."""
    table, _events, _marks = _run(tmp_path, SlowSource("fluke123", series={"A.main": [1.0, 2.0, 3.0]}))
    for row in table:
        after = timedelta(seconds=float(row["elapsed_s"]))
        assert row["time"].startswith((STARTED + after).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]), row


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_a_value_that_is_no_number_is_an_empty_cell_with_a_reason(tmp_path, value):
    table, events, _marks = _run(tmp_path, ScriptedSource("fluke123", series={"A.main": [1.0, value, 3.0]}))
    column = next(name for name in table[0] if name.startswith("fluke123"))
    assert [row[column] and float(row[column]) for row in table] == [1.0, "", 3.0]
    errors = [e for e in events if e["kind"] == "error"]
    assert len(errors) == 1 and errors[0]["row"] == 1 and "no number" in errors[0]["reason"]


def test_what_is_still_so_after_the_cooldown_counts_again(tmp_path):
    """The lid was opened during the cooldown and stayed open: nothing ever said so."""
    lid = ReadingRef("fixture", "lid")
    values = [1.0, 0.0, 1.0, 1.0, 1.0, 1.0]
    rule = replace(TriggerRule.parse("fixture:lid is open:bookmark"), cooldown_rows=2)
    d = LogDefinition(name="Lid", readings=(lid,), interval_s=1.0, max_rows=len(values),
                      triggers=(rule,)).with_places({lid: {"closed": 0, "open": 1}})
    _table, _events, marks = _run(tmp_path, ScriptedSource("fixture", series={"lid": values}), (lid,), len(values),
                                  triggers=d.triggers)
    assert marks == [0, 3]


# ---- OpenLCR ------------------------------------------------------------------------------------------------------------
def test_with_auto_the_log_says_what_was_measured(tmp_path):
    """The column held farads and then henries, and nothing said which."""
    link = FakeLCRLink(CapacitorDut(100e-6))
    source = OpenLcrSource(OpenLCR(link), "openlcr")
    assert source.read(["primary"])["primary"][0] == pytest.approx(100e-6, rel=0.05)
    assert source.slot_sources() == {"primary": ("C", "F")}
    link.set_dut(InductorDut(100e-6))
    source._meter.set_func("L")
    source.read(["primary", "secondary", "z"])
    shown = source.slot_sources()
    assert shown["primary"] == ("L", "H") and set(shown) == {"primary", "secondary"}


def test_a_reading_that_is_not_stable_is_logged_with_a_note():
    meter = OpenLCR(FakeLCRLink(CapacitorDut(100e-6)))
    reading = replace(meter.measure(), state="settling")
    source = OpenLcrSource(SimpleNamespace(measure=lambda: reading), "openlcr")
    value, note = source.read(["primary"])["primary"]
    assert value is not None and "'settling', not stable" in note


# ---- profiles and scopes --------------------------------------------------------------------------------------------------
def _driver(transport=None, **commands):
    profile = ScpiProfile("psu", "PSU", "power_stimulus", "serial",
                          commands={name: CommandSpec(query="?", unit=unit) for name, unit in commands.items()})
    return SimpleNamespace(profile=profile, transport=transport or SimpleNamespace())


def test_the_unit_in_a_profile_beats_the_usual_one():
    """A supply that reports milliamperes had a column in amperes."""
    source = ScpiProfileSource(_driver(read_current="mA", read_voltage="", speed="rpm"))
    assert source.units(["CH1.current", "CH1.voltage", "power", "speed", "other"]) == {
        "CH1.current": "mA", "CH1.voltage": "V", "power": "W", "speed": "rpm", "other": None}


@pytest.mark.parametrize("make", [lambda driver: ScpiProfileSource(driver, "psu"), lambda driver: ScpiScopeSource(driver, "scope")])
def test_why_the_instrument_is_gone_is_known(make):
    gone = SimpleNamespace(lost=True, service_lost="the service was stopped", service_taken_over="taken over by MetriDeck")
    source = make(SimpleNamespace(**{**vars(_driver(gone)), "model_id": "x", "display_name": "x"}))
    assert source.lost == "the service was stopped" and source.taken_over == "taken over by MetriDeck"
    direct = make(SimpleNamespace(**{**vars(_driver(SimpleNamespace(lost=True))), "model_id": "x", "display_name": "x"}))
    assert direct.lost == "connection lost" and direct.taken_over is None


# ---- Parquet --------------------------------------------------------------------------------------------------------------
def test_a_word_in_a_log_stays_a_word(tmp_path):
    """"NA" and "null" in a column of words became empty cells."""
    pq = pytest.importorskip("pyarrow.parquet")
    path = tmp_path / "log.csv"
    path.write_text("n,word,value\n1,NA,1.5\n2,null,\n3,nan,2.5\n4,,3.5\n", encoding="utf-8")
    table = pq.read_table(export_log_parquet(path)).to_pydict()
    assert table["word"][:3] == ["NA", "null", "nan"] and table["word"][3] in ("", None)
    assert table["value"] == [1.5, None, 2.5, 3.5]
