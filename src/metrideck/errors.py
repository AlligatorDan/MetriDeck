"""Exception hierarchy. Every library error derives from DsoError."""
from __future__ import annotations


class DsoError(Exception):
    """Base class for all metrideck errors."""


class ScopeNotFound(DsoError):
    """No DSO2000-series scope was found on USB."""


class ScopeTimeout(DsoError):
    """The scope did not answer in time (unplugged, hung, or unsupported command)."""


class ProtocolError(DsoError):
    """The scope sent something that doesn't match the expected format."""


class FlukeError(DsoError):
    """A Fluke ScopeMeter operation was refused or could not be verified."""


class FlukeRejected(ProtocolError):
    """A Fluke meter answered a command with a non-zero acknowledge.

    `error_word` is the ST reply read afterwards (None if it could not be read).
    """

    def __init__(self, command: str, ack: int, error_word: int | None, explanation: str):
        self.command, self.ack, self.error_word, self.explanation = command, ack, error_word, explanation
        super().__init__(f"Fluke {command} rejected (acknowledge {ack}): {explanation}")


class RecordingWouldStop(ProtocolError):
    """A request that the meter would answer by ending its TrendPlot recording, refused before it is sent.

    On a Fluke 199C any `QM` or `QW` request while its TrendPlot records puts the meter in HOLD and ends the
    recording (`fixtures/199c/README.md`), so MetriDeck refuses one unless the caller asked for that recording
    to be downloaded with `stop_recording=True`.
    """


class DisplayChanged(ProtocolError):
    """A meter that names its readings by display slot moved its displays twice while one Refresh read them.

    Raised only by the driver, where two `QM` slot tables of one acquisition disagree and the acquisition was
    taken again and still disagreed. The readings were not reported; asking again is the answer. Every other
    `ProtocolError`, a garbled reading included, is a real error and is not this."""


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


class ServiceGone(DsoError):
    """This program's connection to the scope service is gone, and cannot be used again.

    Getting a new one is the caller's decision: a program working through the service on a schedule - a
    log, for one - ends saying which instrument it lost rather than running on with those instruments'
    readings missing."""


class InstrumentMismatch(DsoError):
    """The running service knows another instrument by this name."""


class Preempted(DsoError):
    """This client's hold on the scope was taken over; `by` describes the new holder when known."""

    def __init__(self, message: str, *, by: dict | None = None):
        self.by = by
        super().__init__(message)
