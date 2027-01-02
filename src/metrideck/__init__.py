"""MetriDeck: open-source Python bench automation suite for oscilloscopes, Fluke ScopeMeters, LCR meters, SCPI instrumentation, and bench fixtures."""
from __future__ import annotations

from typing import Any

from .auxio.driver import IoDriver
from .auxio.types import Reading
from .datalog import ScpiProfileSource, ScpiScopeSource, TriggerRule, export_log_parquet
from .drivers import (
    REGISTRY as DRIVER_REGISTRY,
    DriverRegistration,
    ElectronicLoad,
    LcrSweeper,
    LoadReading,
    Measurement,
    PowerReading,
    PowerStimulus,
    ScalarMeter,
    ScpiProfile,
    ScpiProfileDriver,
    SignalGenerator,
    WaveformSource,
)
from .errors import (CheckFailed, ControlDenied, ControlEnded, DsoError, ExchangeFailed, Interrupted, InvalidMeasurement,
                     NoTrigger, NotInControl, PlanFailed, Preempted, ProtocolError, SafeStateError, SafeStateLatched, ScopeBusy,
                     ScopeNotFound, ScopeTimeout, SettingMismatch, StaleDecision, UncertainExecution,
                     VerificationFailed, WaitsForItself)
from .importers import ImportFormatError, ImportedCapture, import_capture
from .instruments import registry as _registry
from .instruments.fluke.profiles import PROFILES as _FLUKES
from .instruments.openlcr import BatchResult, BatchSession, BatchSpec, FakeLCR, OpenLCR, SweepResult
from .instruments.scpi_scopes import FakeHantek2xx2, FakeRigolDHO, FakeSiglentHD, Hantek2xx2, RigolDHO, ScpiScopeBase, SiglentHD
from .mask import MaskResult
from .names import program_name
from .scope import Identity, Scope
from .service.bench import BenchResult, ask_the_service, failure
from .service.client import RemoteScpiTransport
from .outputs.driver import LoadDriver, SupplyDriver
from .storage import CaptureStore, load_capture_data, save_capture_data
from .transport import FakeScpiTransport, SerialScpiTransport, TcpSocketTransport, Transport, VisaTransport
from .waveform import Capture, Trace


def open_instrument(
    target: str | _registry.InstrumentConfig,
    *,
    address: str | None = None,
    fake: bool = False,
    timeout_ms: int = 3000,
    options: dict[str, Any] | None = None,
    clock: Any = None,
):
    """Open any registered SCPI profile, driver plugin, or configured instrument by id/model. `clock`: one for several
    simulated supplies, loads and boards, so that time passes for all of them alike (it can be called, and has `sleep`)."""
    inst_id: str | None = None
    if isinstance(target, _registry.InstrumentConfig):
        inst_id = target.id
        model_id = target.model
        endpoint = address or target.address or target.port
        merged_opts = {**target.options_dict, **(options or {})}
    else:
        cfg = _registry.find_instrument(target)
        if cfg is not None:
            inst_id = cfg.id
            model_id = cfg.model
            endpoint = address or cfg.address or cfg.port
            merged_opts = {**cfg.options_dict, **(options or {})}
        else:
            model_id = target
            endpoint = address
            merged_opts = dict(options or {})
    if model_id == "dso2d15":
        return Scope.open(fake=fake, timeout_ms=timeout_ms)
    if model_id == "openlcr":
        return OpenLCR.connect(inst_id, fake=fake, expect_port=endpoint if inst_id else None)
    if model_id in _FLUKES:
        if fake:
            from .instruments.fluke.simulated import simulated_meter

            return simulated_meter(model_id)
        from .instruments.fluke import Fluke123

        return Fluke123.connect(inst_id or model_id, expect_port=endpoint if inst_id else None)
    return DRIVER_REGISTRY.open_driver(
        model_id,
        endpoint,
        fake=fake,
        timeout_ms=timeout_ms,
        options=merged_opts,
        instrument_id=inst_id if address is None else None,
        clock=clock if fake else None,
    )


def bench_safe_state(*, name: str = "") -> list[BenchResult]:
    """One Safe State for the whole bench: every supply and load off and every I/O board at its safe values, whoever
    controls them. One result for each output, what may still be on first; then it raises `SafeStateError`, which has them
    all in `results`. Everything stays locked until each instrument is enabled again (`rearm`). `name`: who asked for it (default: the file
    name of this program)."""
    results = list(ask_the_service(name or program_name()).results)
    if (error := failure(results)) is not None:
        raise error
    return results


__all__ = [
    "BatchResult", "BatchSession", "BatchSpec", "BenchResult", "Capture", "CaptureStore", "CheckFailed", "ControlDenied", "ControlEnded",
    "DRIVER_REGISTRY",
    "DriverRegistration", "DsoError", "ElectronicLoad", "ExchangeFailed", "FakeHantek2xx2", "FakeLCR", "FakeRigolDHO",
    "FakeScpiTransport", "FakeSiglentHD", "Hantek2xx2", "Identity", "ImportFormatError", "ImportedCapture", "Interrupted", "InvalidMeasurement", "IoDriver",
    "LcrSweeper", "LoadDriver", "LoadReading", "MaskResult", "Measurement", "NoTrigger", "NotInControl", "OpenLCR", "PlanFailed", "PowerReading", "PowerStimulus", "Preempted",
    "ProtocolError", "Reading", "RemoteScpiTransport", "RigolDHO", "SafeStateError", "SafeStateLatched", "ScalarMeter", "Scope", "ScopeBusy",
    "ScopeNotFound", "ScopeTimeout", "ScpiProfile", "ScpiProfileDriver", "ScpiProfileSource", "ScpiScopeBase",
    "ScpiScopeSource", "SerialScpiTransport", "SettingMismatch", "SiglentHD", "SignalGenerator",
    "StaleDecision", "SupplyDriver", "SweepResult", "TcpSocketTransport", "Trace", "Transport", "TriggerRule", "UncertainExecution", "VerificationFailed", "VisaTransport",
    "WaitsForItself", "WaveformSource", "export_log_parquet", "import_capture", "load_capture_data", "open_instrument",
    "bench_safe_state", "save_capture_data",
]
