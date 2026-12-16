"""MetriDeck driver layer: capability protocols, YAML SCPI profiles, and plugin registry."""
from __future__ import annotations

from .loader import ENTRY_POINT_GROUP, REGISTRY, DriverRegistration, DriverRegistry, registration_from_profile
from .protocols import (
    ElectronicLoad,
    InstrumentLink,
    LcrSweeper,
    LoadReading,
    Measurement,
    PowerReading,
    PowerStimulus,
    ScalarMeter,
    SignalGenerator,
    WaveformSource,
)
from .scpi_profile import (
    CommandSpec,
    ScpiProfile,
    ScpiProfileDriver,
    load_profile_file,
    make_fake_profile_driver,
    parse_profile_dict,
    parse_scpi_measurement,
)

__all__ = [
    "CommandSpec",
    "DriverRegistration",
    "DriverRegistry",
    "ENTRY_POINT_GROUP",
    "ElectronicLoad",
    "InstrumentLink",
    "LcrSweeper",
    "LoadReading",
    "Measurement",
    "PowerReading",
    "PowerStimulus",
    "REGISTRY",
    "ScalarMeter",
    "ScpiProfile",
    "ScpiProfileDriver",
    "SignalGenerator",
    "WaveformSource",
    "load_profile_file",
    "make_fake_profile_driver",
    "parse_profile_dict",
    "parse_scpi_measurement",
    "registration_from_profile",
]
