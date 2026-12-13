"""What each supported instrument model is and can do."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .. import hardware as hw
from .fluke.f123 import READING_FIELDS


@dataclass(frozen=True)
class ModelDescription:
    id: str
    display_name: str
    connection: Literal["usb", "serial"]
    channels: tuple[str, ...]
    captures: frozenset[str]
    readings: tuple[str, ...]
    actions: frozenset[str]         # metrideck CLI commands; only checked for models other than the Hantek
    has_generator: bool
    decodable_setup: bool
    addable: bool                   # may be added to the instrument registry


MODELS: dict[str, ModelDescription] = {m.id: m for m in (
    ModelDescription(
        id="dso2d15", display_name="Hantek DSO2D15", connection="usb", channels=("CH1", "CH2"),
        captures=frozenset({"normal"}),
        readings=tuple(f"ch{c}.{i}" for c in (1, 2) for i in hw.MEASURE_ITEMS),
        # listed here, not read from `cli.main`: importing the CLI from this module would invite a cycle
        actions=frozenset({"acquire", "arb", "burst", "capture", "check", "find", "fluke", "gen", "get",
                           "info", "instruments", "log", "measure", "mod", "raw", "service", "set", "spectrum",
                           "stats", "status", "trigger", "watch"}),
        has_generator=True, decodable_setup=False, addable=False),
    ModelDescription(
        id="fluke123", display_name="Fluke 123", connection="serial", channels=("A", "B"),
        captures=frozenset({"normal", "minmax", "trend"}),
        readings=tuple(READING_FIELDS),
        actions=frozenset({"capture", "measure", "watch", "fluke", "log"}),
        has_generator=False, decodable_setup=True, addable=True),
    # The Fluke 190 Series II, both shapes of it (ruling R5). Never addable: it is reached through a service
    # slot or a port named on the command line, and a scan that hears a 190 leaves it alone. Its trace numbers,
    # reading slots and the rules that differ from a 123's are the profile's (`profiles.PROFILES`);
    # `tests/fluke/test_190_layers.py` keeps this description and that profile agreeing.
    ModelDescription(
        id="fluke190", display_name="Fluke 190 Series II", connection="serial",
        channels=("A", "B", "C", "D"),
        captures=frozenset({"normal", "trend"}),           # p. 41 gives its scope traces no min/max record
        readings=("R1", "R2", "R3", "R4"),                 # four display slots, not a pair of fields per input
        # the 123's commands, and `freeze` for the meter's own HOLD; a Series II answers no `CV`
        actions=frozenset({"capture", "measure", "watch", "fluke", "log", "freeze"}),
        has_generator=False, decodable_setup=False, addable=False),
    ModelDescription(
        id="fluke190-2ch", display_name="Fluke 190 Series II (2 channels)", connection="serial",
        channels=("A", "B"),
        captures=frozenset({"normal", "trend"}),
        readings=("R1", "R2", "R3", "R4"),                 # four displays whatever its number of inputs (p. 29)
        actions=frozenset({"capture", "measure", "watch", "fluke", "log", "freeze"}),
        has_generator=False, decodable_setup=False, addable=False),
    # The owner's Fluke 199C (`FLUKE 199C;V08.04;2009-11-05`), addable: the scan knows it by its `ID` reply, as
    # it knows the 123. Two readings, named R1 and R2 like a 190's slots, but its TrendPlot records are the
    # trends of those readings (QW 11 and QW 21), and its TrendPlot is stopped by any QM or QW (the meter layer's
    # `RecordingWouldStop` guard). Its numbers are `profiles.PROFILE_199C`; the replies are in
    # `tests/fluke/fixtures/199c/` (the README there). `tests/fluke/test_199c_layers.py` keeps the two agreeing.
    ModelDescription(
        id="fluke199c", display_name="Fluke 199C", connection="serial", channels=("A", "B"),
        captures=frozenset({"normal", "trend"}),           # no min/max record is asked for by number (refused)
        readings=("R1", "R2"),                             # two display slots, as the 199C's QM table names them
        actions=frozenset({"capture", "measure", "watch", "fluke", "log", "freeze"}),
        has_generator=False, decodable_setup=True, addable=True),
)}
