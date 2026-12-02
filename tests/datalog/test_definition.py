"""`ReadingRef` and `LogDefinition`: parsing, the one validation rule, and presets."""
import math
from pathlib import Path

import pytest

from freescope.datalog import LogDefinition, ReadingRef


def definition(**changes) -> LogDefinition:
    base = dict(name="Bench log", readings=(ReadingRef("hantek", "ch1.freq"),), interval_s=1.0)
    return LogDefinition(**{**base, **changes})


# ---- ReadingRef --------------------------------------------------------------------------------------------

def test_reading_ref_parse_and_column():
    assert ReadingRef.parse("hantek:ch1.freq") == ReadingRef("hantek", "ch1.freq")
    assert ReadingRef.parse("fluke123:A.main") == ReadingRef("fluke123", "A.main")
    assert ReadingRef("hantek", "ch1.freq").column == "hantek.ch1.freq"
    assert ReadingRef("fluke123", "A.max_time").column == "fluke123.A.max_time"
    # a reading may itself contain a colon: only the first splits instrument from reading
    assert ReadingRef.parse("fluke123:A.main:x") == ReadingRef("fluke123", "A.main:x")


@pytest.mark.parametrize("text", ["nocolon", ":ch1.freq", "hantek:", ""])
def test_reading_ref_parse_refuses(text):
    with pytest.raises(ValueError):
        ReadingRef.parse(text)


# ---- the one validation rule -----------------------------------------------------------------------------

def test_a_plain_definition_is_accepted():
    d = definition()
    assert d.duration_s is None and d.max_rows is None and d.waveform_every is None


@pytest.mark.parametrize("changes", [
    {"interval_s": math.nan},                       # not finite
    {"interval_s": math.inf},                       # not finite
    {"interval_s": 0.1},                            # below the 0.2 s floor
    {"duration_s": 0.0},                            # must be > 0
    {"duration_s": -5.0},                           # negative
    {"duration_s": math.nan},                       # not finite
    {"max_rows": 0},                                # at least one row
    {"max_rows": 2.5},                              # not an integer
    {"waveform_every": 0},                          # at least one row per waveform
    {"readings": ()},                               # nothing to log
    {"readings": (ReadingRef("hantek", "ch1.freq"), ReadingRef("hantek", "ch1.freq"))},   # duplicate
    {"readings": (ReadingRef("hantek", "ch1.nosuch"),)},          # not a reading of dso2d15
    {"readings": (ReadingRef("fluke123", "A.nosuch"),)},          # not a reading of fluke123
])
def test_definition_validation(changes):
    with pytest.raises(ValueError):
        definition(**changes)


def test_duration_and_rows_together_are_accepted():
    d = definition(duration_s=60.0, max_rows=100, waveform_every=10)
    assert (d.duration_s, d.max_rows, d.waveform_every) == (60.0, 100, 10)


def test_readings_of_a_configured_instrument_are_checked_against_its_model(monkeypatch, tmp_path):
    registry = tmp_path / "instruments.json"
    registry.write_text('{"format": 1, "instruments": [{"id": "meter1", "model": "fluke123",'
                        ' "port": "COM9"}]}', encoding="utf-8")
    monkeypatch.setenv("FREESCOPE_INSTRUMENTS", str(registry))
    assert definition(readings=(ReadingRef("meter1", "A.main"),)).readings          # fine
    with pytest.raises(ValueError, match="A.nope"):
        definition(readings=(ReadingRef("meter1", "A.nope"),))


# ---- presets ----------------------------------------------------------------------------------------------

def test_preset_roundtrip(tmp_path):
    d = LogDefinition(name="Night run", readings=(ReadingRef("hantek", "ch1.freq"),
                                                  ReadingRef("fluke123", "A.main"),
                                                  ReadingRef("fluke123", "A.max_time")),
                      interval_s=2.5, duration_s=3600.0, max_rows=None, waveform_every=100)
    data = d.to_json()
    assert LogDefinition.from_json(data) == d
    path = tmp_path / "night.preset.json"
    d.save_preset(path)
    assert LogDefinition.load_preset(path) == d
    # a preset with an invalid interval refuses to load, through the same rule
    bad = dict(data, interval_s=0.05)
    with pytest.raises(ValueError):
        LogDefinition.from_json(bad)
