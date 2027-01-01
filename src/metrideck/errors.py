"""Exception hierarchy. Every library error derives from DsoError."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .records.run_record import RunRecord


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


class PlanFailed(CheckFailed):
    """A test plan did not pass (`RunRecord.assert_passed`): what failed, and the record of the run in `run`.

    It is not about one channel, so those of `CheckFailed` are None."""

    def __init__(self, message: str, run: RunRecord):
        self.run = run
        self.channel = self.item = self.value = self.low = self.high = None     # type: ignore[assignment]
        self.reason = message
        DsoError.__init__(self, message)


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


class NotInControl(DsoError):
    """Another program controls this supply or load: this one may read it and switch it off, not change it."""


class ControlEnded(NotInControl):
    """Somebody else switched this supply or load off, which ended this program's control of it.

    What was decided before that must not follow it, so the connection stays refused: opening the instrument
    again is the decision to go on."""


class SafeStateError(DsoError):
    """An output may still be on: switching it off failed, or the instrument did not confirm it.

    `results` has one `SafeStateResult` for each output, the ones that did switch off included."""

    def __init__(self, message: str, results: list | None = None):
        self.results = list(results or [])
        super().__init__(message)


class ControlDenied(NotInControl):
    """Another program controls this supply or load, or still answers for an output of it."""


class StaleDecision(NotInControl):
    """What this was decided on has changed since (an OFF, a Safe State, a change of control): look again."""


class SafeStateLatched(NotInControl):
    """A Safe State was done; nothing is switched on or changed until somebody deliberately enables the
    instrument again (`rearm`). `revision`: the Safe State to acknowledge."""

    def __init__(self, message: str, *, revision: int = 0):
        self.revision = revision
        super().__init__(message)


class Interrupted(DsoError):
    """Cut short before its next step: a Safe State, an OFF, a change of control or closing came first."""


class WaitsForItself(DsoError):
    """Asked for inside a callback that has to return before it can be done (a listener of an output engine, on the
    engine's own thread or in a `close()` under way), so it was not waited for. What switches something off has been
    asked for all the same, and is done once the callback returns: ask for its outcome after that, or from another
    thread. Anything else was not done."""


class VerificationFailed(DsoError):
    """The instrument did not confirm what was asked: a setting or a switch reads back otherwise."""


class ExchangeFailed(DsoError):
    """An I/O board did not answer a command as it should. `kind`: `no reply`, `refused` (the board said so itself),
    `garbled` (something came, but no answer), or `lost` (the connection is gone). `wanted`, `sent` and `received` say
    what it was about; across the service only the text comes along."""

    def __init__(self, why: str, *, kind: str = "no reply", channel: str = "", wanted: str = "", sent: str = "",
                 received: str = ""):
        self.why, self.kind, self.channel, self.wanted = why, kind, channel, wanted
        self.sent, self.received = sent, received
        super().__init__(f"{wanted}: {why}" if wanted else why)


class UncertainExecution(DsoError):
    """The link failed while a command that may switch something on was on its way: it may still take effect.
    It is never sent again by itself."""
