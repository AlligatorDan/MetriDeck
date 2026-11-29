"""Control a Hantek DSO2000-series oscilloscope (DSO2D15) over USB."""
from .errors import (CheckFailed, DsoError, InvalidMeasurement, NoTrigger, Preempted, ProtocolError,
                     ScopeBusy, ScopeNotFound, ScopeTimeout, SettingMismatch)
from .scope import Identity, Scope
from .waveform import Capture, Trace

__all__ = ["Scope", "Identity", "Capture", "Trace", "DsoError", "ScopeNotFound", "ScopeTimeout",
           "ProtocolError", "NoTrigger", "InvalidMeasurement", "SettingMismatch", "CheckFailed",
           "ScopeBusy", "Preempted"]
