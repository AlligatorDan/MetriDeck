"""Exception hierarchy. Every library error derives from DsoError."""
from __future__ import annotations


class DsoError(Exception):
    """Base class for all hantek_dso2000 errors."""


class ScopeNotFound(DsoError):
    """No DSO2000-series scope was found on USB."""


class ScopeTimeout(DsoError):
    """The scope did not answer in time (unplugged, hung, or unsupported command)."""


class ProtocolError(DsoError):
    """The scope sent something that doesn't match the expected format."""


class NoTrigger(DsoError):
    """No trigger / no waveform data arrived before the timeout (e.g. Normal sweep, no signal)."""


class InvalidMeasurement(DsoError):
    """The scope could not make this measurement (typically: no signal)."""

    def __init__(self, item: str, channel: int, raw: str):
        self.item, self.channel, self.raw = item, channel, raw
        super().__init__(f"CH{channel} {item}: no valid measurement (scope returned {raw!r})")


class SettingMismatch(DsoError):
    """The scope kept a different value than requested (strict mode)."""

    def __init__(self, name: str, requested, actual):
        self.name, self.requested, self.actual = name, requested, actual
        super().__init__(f"{name}: requested {requested!r}, scope is at {actual!r}")


class CheckFailed(DsoError):
    """A pass/fail check failed: value out of limits, or no signal (value is None)."""

    def __init__(self, channel: int, item: str, value: float | None, low: float, high: float, reason: str = ""):
        self.channel, self.item, self.value, self.low, self.high, self.reason = channel, item, value, low, high, reason
        shown = "no signal" if value is None else f"{value:g}"
        msg = f"CH{channel} {item} = {shown}, limits {low:g}..{high:g}"
        super().__init__(f"{msg} ({reason})" if reason else msg)


class ScopeBusy(DsoError):
    """Another client holds the scope; `holder` describes it when known."""

    def __init__(self, message: str, *, holder: dict | None = None):
        self.holder = holder
        super().__init__(message)


class Preempted(DsoError):
    """This client's hold on the scope was taken over; `by` describes the new holder when known."""

    def __init__(self, message: str, *, by: dict | None = None):
        self.by = by
        super().__init__(message)
