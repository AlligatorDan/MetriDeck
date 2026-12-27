"""`ReadingRef` and `LogDefinition`: parsing, the one validation rule, and presets."""
import json
import math

import pytest

from metrideck.datalog import LogDefinition, ReadingRef
from metrideck.datalog.definition import validate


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
    {"interval_s": "1.0"},                          # a number-shaped string is not a number
    {"interval_s": True},                           # a flag is not a cadence
    {"duration_s": 0.0},                            # must be > 0
    {"duration_s": -5.0},                           # negative
    {"duration_s": math.nan},                       # not finite
    {"duration_s": "60"},                           # a number-shaped string is not a number
    {"duration_s": True},                           # a flag is not a duration
    {"duration_s": 5j},                             # not a real number at all
    {"max_rows": 0},                                # at least one row
    {"max_rows": 2.5},                              # not an integer
    {"max_rows": "100"},                            # the runner cannot count with a string
    {"max_rows": True},                             # a flag is not a row count
    {"waveform_every": 0},                          # at least one row per waveform
    {"waveform_every": "10"},                       # the runner cannot take a modulo of a string
    {"waveform_every": True},                       # a flag is not a row count
    {"readings": ()},                               # nothing to log
    {"readings": (ReadingRef("hantek", "ch1.freq"), ReadingRef("hantek", "ch1.freq"))},   # duplicate
    {"readings": (ReadingRef("hantek", "ch1.nosuch"),)},          # not a reading of dso2d15
    {"readings": (ReadingRef("fluke123", "A.nosuch"),)},          # not a reading of fluke123
])
def test_definition_validation(changes):
    with pytest.raises(ValueError):
        definition(**changes)


def test_the_cadence_fields_of_an_accepted_definition_are_numbers():
    """Whatever the shared validator accepts, the runner can do arithmetic with straight away."""
    d = definition(interval_s=1, duration_s=30, max_rows=5, waveform_every=2)
    assert isinstance(d.interval_s, float) and d.interval_s == 1.0
    assert isinstance(d.duration_s, float) and d.duration_s == 30.0
    assert isinstance(d.max_rows, int) and not isinstance(d.max_rows, bool)
    assert isinstance(d.waveform_every, int) and not isinstance(d.waveform_every, bool)
    assert d.duration_s / d.interval_s == 30.0
    assert 5 % d.waveform_every == 1


@pytest.mark.parametrize("changes", [
    {"interval_s": "0.5"},                                  # quoted by hand in a preset
    {"interval_s": "nope"},
    {"interval_s": True},
    {"duration_s": "60"},
    {"duration_s": True},
    {"max_rows": "100"},
    {"waveform_every": "10"},
])
def test_malformed_presets_are_refused(tmp_path, changes):
    """A preset edited by hand carries JSON types, and the runner must never see a string cadence."""
    good = definition(interval_s=1.0, duration_s=60.0, max_rows=100, waveform_every=10)
    path = tmp_path / "bench.preset.json"
    good.save_preset(path)
    data = json.loads(path.read_text(encoding="utf-8")) | changes
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        LogDefinition.load_preset(path)
    with pytest.raises(ValueError):
        LogDefinition.from_json(data)


def test_duration_and_rows_together_are_accepted():
    d = definition(duration_s=60.0, max_rows=100, waveform_every=10)
    assert (d.duration_s, d.max_rows, d.waveform_every) == (60.0, 100, 10)


def test_readings_of_a_configured_instrument_are_checked_against_its_model(monkeypatch, tmp_path):
    registry = tmp_path / "instruments.json"
    registry.write_text('{"format": 1, "instruments": [{"id": "meter1", "model": "fluke123",'
                        ' "port": "COM9"}]}', encoding="utf-8")
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(registry))
    assert definition(readings=(ReadingRef("meter1", "A.main"),)).readings          # fine
    with pytest.raises(ValueError, match="A.nope"):
        definition(readings=(ReadingRef("meter1", "A.nope"),))


def test_the_channels_of_an_io_board_are_not_looked_up_in_a_file_that_may_be_old(monkeypatch, tmp_path):
    """They are checked by the description in force, once the board is open."""
    from auxio.rig import TEXT
    from metrideck.drivers.loader import REGISTRY

    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "fixture.yaml").write_text(TEXT, encoding="utf-8")
    monkeypatch.setenv("METRIDECK_PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    (tmp_path / "instruments.json").write_text('{"format": 1, "instruments": [{"id": "fixture", "model": "bench-fixture",'
                                               ' "port": "COM7"}]}', encoding="utf-8")
    REGISTRY.reload()
    try:
        assert REGISTRY.get("bench-fixture").model.readings == ("dut_power", "fan", "t_board", "lid")
        for name in ("dut_power", "cover"):
            assert definition(readings=(ReadingRef("fixture", name),)).readings
            assert validate(definition(readings=(ReadingRef("fixture", name),)), models={"fixture": "bench-fixture"})
    finally:
        monkeypatch.delenv("METRIDECK_PROFILES_DIR")
        REGISTRY.reload()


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
