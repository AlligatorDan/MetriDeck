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
    connection: Literal["usb", "serial", "tcp", "visa"]
    channels: tuple[str, ...]
    captures: frozenset[str]
    readings: tuple[str, ...]
    actions: frozenset[str]         # metrideck CLI commands; only checked for models other than the Hantek
    has_generator: bool
    decodable_setup: bool
    addable: bool                   # may be added to the instrument registry
    tested_firmware: str | None = None   # None: protocol-compatible sibling, not hardware-verified
    capabilities: frozenset[str] = frozenset()

    @property
    def has_multimeter(self) -> bool:
        """An oscilloscope that is a multimeter, too, one at a time. (A ScopeMeter's readings are of its own kind.)"""
        return {"waveform_source", "scalar_meter"} <= self.capabilities


_FLUKE_120_ACTIONS = frozenset({"capture", "measure", "watch", "fluke", "log"})
_FLUKE_190C_ACTIONS = frozenset({"capture", "measure", "watch", "fluke", "log", "freeze"})


def _fluke_120_model(model_id: str, display_name: str, *, tested_firmware: str | None = None) -> ModelDescription:
    return ModelDescription(
        id=model_id, display_name=display_name, connection="serial", channels=("A", "B"),
        captures=frozenset({"normal", "minmax", "trend"}),
        readings=tuple(READING_FIELDS),
        actions=_FLUKE_120_ACTIONS,
        has_generator=False, decodable_setup=True, addable=True,
        tested_firmware=tested_firmware)


def _fluke_190c_model(model_id: str, display_name: str, *, tested_firmware: str | None = None) -> ModelDescription:
    return ModelDescription(
        id=model_id, display_name=display_name, connection="serial", channels=("A", "B"),
        captures=frozenset({"normal", "trend"}),           # no min/max record is asked for by number (refused)
        readings=("R1", "R2"),                             # two display slots, as the 199C's QM table names them
        actions=_FLUKE_190C_ACTIONS,
        has_generator=False, decodable_setup=True, addable=True,
        tested_firmware=tested_firmware)


MODELS: dict[str, ModelDescription] = {m.id: m for m in (
    ModelDescription(
        id="dso2d15", display_name="Hantek DSO2D15", connection="usb", channels=("CH1", "CH2"),
        captures=frozenset({"normal"}),
        readings=tuple(f"ch{c}.{i}" for c in (1, 2) for i in hw.MEASURE_ITEMS),
        # listed here, not read from `cli.main`: importing the CLI from this module would invite a cycle
        actions=frozenset({"acquire", "arb", "burst", "capture", "check", "demo-script", "drivers", "find", "fluke", "gen",
                           "get", "import", "info", "instruments", "io", "lcr", "load", "log", "mask", "measure", "meter", "mod",
                           "psu", "raw", "report", "run", "safe", "service", "set", "spectrum", "stats", "status", "trigger", "watch"}),
        has_generator=True, decodable_setup=False, addable=False,
        tested_firmware="3.0.0(230831.00)"),
    # Fluke 120 ScopeMeter family: 123 is hardware-tested (V02.04); 124 and 125 are protocol-compatible siblings
    # sharing the same serial protocol and setup/trace framing.
    _fluke_120_model("fluke123", "Fluke 123", tested_firmware="V02.04"),
    _fluke_120_model("fluke124", "Fluke 124"),
    _fluke_120_model("fluke125", "Fluke 125"),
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
    # Two-channel Fluke 190 Series II: hardware-tested on a Fluke 190-202 (`FLUKE 190-202;V11.46;2017-07-25`,
    # USB VCP), with 4 configurable reading slots (`R1`..`R4`, 18 kinds), TrendPlot on `QW 11/21/51/61` with the
    # `RecordingWouldStop` guard, full-color `FBRLE2D` screenshots (`QP 0,12,B`), `RP` replay, and full remote
    # setup read/write (`setup_map_190`).
    ModelDescription(
        id="fluke190-2ch", display_name="Fluke 190 Series II (2 channels)", connection="serial",
        channels=("A", "B"),
        captures=frozenset({"normal", "trend"}),
        readings=("R1", "R2", "R3", "R4"),                 # all 4 slots verified live on Fluke 190-202
        actions=frozenset({"capture", "measure", "watch", "fluke", "log", "freeze"}),
        has_generator=False, decodable_setup=True, addable=True,
        tested_firmware="V11.46"),
    # Fluke 190C / 215C / 225C ScopeMeter family: 199C is hardware-tested (`FLUKE 199C;V08.04;2009-11-05`),
    # with TrendPlot records on QW 11/21 and the `RecordingWouldStop` guard on QM/QW. 192C, 196C, 215C, and
    # 225C share the 190C protocol and are explicitly marked protocol-compatible (`tested_firmware=None`).
    _fluke_190c_model("fluke199c", "Fluke 199C", tested_firmware="V08.04"),
    _fluke_190c_model("fluke192c", "Fluke 192C"),
    _fluke_190c_model("fluke196c", "Fluke 196C"),
    _fluke_190c_model("fluke215c", "Fluke 215C"),
    _fluke_190c_model("fluke225c", "Fluke 225C"),
    # FNIRSI LC1020E running OpenLCR USB-CDC firmware (`OpenLCR v1.0.0` and `v1.1.2`, hardware-tested).
    ModelDescription(
        id="openlcr", display_name="FNIRSI LC1020E (OpenLCR)", connection="serial",
        channels=(),
        captures=frozenset(),
        readings=("primary", "secondary", "z", "theta"),
        actions=frozenset({"lcr", "log"}),
        has_generator=False, decodable_setup=False, addable=True,
        tested_firmware="OpenLCR v1.1.2",
        capabilities=frozenset({"lcr_sweeper", "scalar_meter"})),
)}


_ALL_MODELS_CACHE: tuple[int, dict[str, ModelDescription]] | None = None


def all_models() -> dict[str, ModelDescription]:
    """Built-in models merged with bundled/user YAML SCPI profiles and `metrideck.drivers` plugins.

    Built-in `MODELS` entries always take precedence over dynamic registrations. Cached by
    `REGISTRY.generation` so Desk paint/refresh loops avoid rebuilding on every frame.
    """
    global _ALL_MODELS_CACHE
    from ..drivers.loader import REGISTRY

    REGISTRY.ensure_loaded()
    gen = REGISTRY.generation
    cached = _ALL_MODELS_CACHE
    if cached is not None and cached[0] == gen:
        return dict(cached[1])
    merged: dict[str, ModelDescription] = dict(MODELS)
    for model_id, reg in REGISTRY.all().items():
        if model_id not in MODELS:
            merged[model_id] = reg.model
    _ALL_MODELS_CACHE = (gen, merged)
    return dict(merged)


def get_model(model_id: str) -> ModelDescription | None:
    """Resolve a model description across built-ins, YAML profiles, and driver plugins."""
    if model_id in MODELS:
        return MODELS[model_id]
    return all_models().get(model_id)
