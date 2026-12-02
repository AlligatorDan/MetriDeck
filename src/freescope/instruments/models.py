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
    actions: frozenset[str]         # freescope-cli commands; only checked for models other than the Hantek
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
                           "info", "instruments", "log", "measure", "mod", "raw", "set", "spectrum", "stats",
                           "status", "trigger", "watch"}),
        has_generator=True, decodable_setup=False, addable=False),
    ModelDescription(
        id="fluke123", display_name="Fluke 123", connection="serial", channels=("A", "B"),
        captures=frozenset({"normal", "minmax", "trend"}),
        readings=tuple(READING_FIELDS),
        actions=frozenset({"capture", "measure", "watch", "fluke", "log"}),
        has_generator=False, decodable_setup=True, addable=True),
)}
