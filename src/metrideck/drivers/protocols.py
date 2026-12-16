"""Headless instrument capability protocols (zero Qt/PySide6 dependencies).

Drivers and declarative YAML SCPI profiles implement one or more of these `@runtime_checkable`
protocols so the CLI, Python API, `datalog`, Desk UI, and Phase 4 workflow runner interact with
instruments by capability rather than hardcoding vendor classes.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ..waveform import Capture


@dataclass(frozen=True)
class Measurement:
    """One scalar reading with explicit physical unit and overload/fault state."""

    value: float | None
    unit: str = ""
    mode: str = ""
    overload: bool = False
    raw: str = ""


@dataclass(frozen=True)
class PowerReading:
    """Measured output state of one programmable DC power-supply channel."""

    channel: str
    voltage_v: float | None
    current_a: float | None
    power_w: float | None = None
    output_on: bool | None = None
    voltage_set_v: float | None = None
    current_set_a: float | None = None


@dataclass(frozen=True)
class LoadReading:
    """Measured input state of an electronic DC load."""

    voltage_v: float | None
    current_a: float | None
    power_w: float | None = None
    input_on: bool | None = None
    mode: str = ""


@runtime_checkable
class InstrumentLink(Protocol):
    """Minimal transport/link lifecycle contract managed by `InstrumentSlot`."""

    identity: str | None
    lost: bool

    def close(self) -> None: ...


@runtime_checkable
class WaveformSource(Protocol):
    """Oscilloscope or ScopeMeter capable of acquiring multi-channel waveforms."""

    channels: tuple[str, ...]

    def capture(self, channels: Any = None, **kwargs: Any) -> Capture: ...

    def settings(self) -> dict[str, str]: ...

    def set_settings(self, changes: dict[str, str]) -> dict[str, str]: ...


@runtime_checkable
class ScalarMeter(Protocol):
    """Bench DMM or scalar meter reporting named numeric measurements."""

    reading_fields: tuple[str, ...]

    def read_measurements(self) -> dict[str, Measurement]: ...

    def close(self) -> None: ...


@runtime_checkable
class LcrSweeper(Protocol):
    """LCR meter supporting spot readings and frequency sweeps."""

    def measure(self) -> Any: ...

    def close(self) -> None: ...


@runtime_checkable
class SignalGenerator(Protocol):
    """DDS / AWG signal source with explicit fail-safe shutdown."""

    def set_output(self, on: bool) -> None: ...

    def safe_state(self) -> None: ...


@runtime_checkable
class PowerStimulus(Protocol):
    """Programmable DC power supply with guaranteed `safe_state()` and `preserved()` rollback."""

    channels: tuple[str, ...]

    def set_voltage(self, channel: str, volts: float) -> None: ...

    def set_current(self, channel: str, amps: float) -> None: ...

    def set_output(self, channel: str, on: bool) -> None: ...

    def read_output(self, channel: str) -> PowerReading: ...

    def safe_state(self) -> None: ...

    def preserved(self) -> contextlib.AbstractContextManager[Any]: ...

    def close(self) -> None: ...


@runtime_checkable
class ElectronicLoad(Protocol):
    """Programmable DC electronic load with guaranteed `safe_state()` and `preserved()` rollback."""

    def set_mode(self, mode: str) -> None: ...

    def set_level(self, value: float) -> None: ...

    def set_input(self, on: bool) -> None: ...

    def read_input(self) -> LoadReading: ...

    def safe_state(self) -> None: ...

    def preserved(self) -> contextlib.AbstractContextManager[Any]: ...

    def close(self) -> None: ...


__all__ = [
    "ElectronicLoad",
    "InstrumentLink",
    "LcrSweeper",
    "LoadReading",
    "Measurement",
    "PowerReading",
    "PowerStimulus",
    "ScalarMeter",
    "SignalGenerator",
    "WaveformSource",
]
