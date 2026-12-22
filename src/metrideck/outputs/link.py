"""The output engine's one conversation with a supply or load.

A `ProtectedLink` is opened only when the engine asks (`open()`), and every opening is a new *generation* whose
identity is checked again: against the profile, and against the identity first seen (another unit of the same
model is not the same instrument). Any doubt about the conversation (a timeout, an error, an interrupt, a reply
that may still be on its way) drops the whole transport; nothing reconnects behind the engine's back, and a late
reply can only ever reach a connection that nobody uses any more. `LinkLost.may_have_arrived` says whether the
command that failed may still have reached the instrument, which the engine treats as an uncertain execution.
One reply may be wrong and look right: what something is decided on is asked until two in a row agree (`agreed`).
"""
from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Callable
from typing import TypeVar

from ..errors import DsoError, InstrumentMismatch, ScopeTimeout
from ..transport import Transport
from .profile import ProtectedProfile

log = logging.getLogger(__name__)

_RESYNC_TRIES = 3
ASKED_AT_MOST = 6           # how often one question is asked until two answers in a row are the same

T = TypeVar("T")


class LinkLost(DsoError):
    """The link is not open, or failed during an exchange and was dropped. `may_have_arrived`: the command
    may still have reached the instrument (and may still take effect)."""

    def __init__(self, message: str, *, may_have_arrived: bool = False) -> None:
        super().__init__(message)
        self.may_have_arrived = may_have_arrived


def _serial_of(idn: str) -> str:
    parts = [p.strip() for p in idn.split(",")]
    return parts[2] if len(parts) >= 3 else ""


class ProtectedLink:
    """`open_transport()` opens a new transport each time it is called. Not thread-safe: the engine's executor
    is its only user."""

    def __init__(self, open_transport: Callable[[], Transport], profile: ProtectedProfile, *,
                 expected_identity: str | None = None, clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None) -> None:
        self._open_transport = open_transport
        self.profile = profile
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._transport: Transport | None = None
        self.generation = 0
        self.identity: str | None = None
        self.bound_identity = expected_identity     # the instrument this link is for, once known
        self.dropped_at: float | None = None        # when the last generation was dropped (engine clock)
        self.drop_reason: str | None = None
        self._last_io: float | None = None

    @property
    def is_open(self) -> bool:
        return self._transport is not None

    @property
    def resource_name(self) -> str:
        return str(getattr(self._transport, "resource_name", "") or self.profile.name)

    # ---- opening ----------------------------------------------------------------------------------
    def open(self) -> None:
        """Open a new generation and prove it is the bound instrument. Raises `InstrumentMismatch` (left
        closed) or `LinkLost`."""
        if self._transport is not None:
            return
        self.identity = None
        try:
            transport = self._open_transport()
        except InstrumentMismatch:
            raise
        except Exception as exc:  # noqa: BLE001 - whatever it was, the link is not open
            raise LinkLost(f"could not open {self.profile.name}: {exc}") from exc
        self._transport = transport
        self.generation += 1
        self._last_io = None
        try:
            idn = self.agreed(self._in_step, "*IDN?", enough=lambda said: self.bound_identity is not None
                              and _normal_idn(said) == _normal_idn(self.bound_identity))
        except BaseException:
            self._close_transport()
            raise
        if not self.profile.identity_ok(idn):
            self._close_transport()
            raise InstrumentMismatch(f"{self.profile.name} expected (/{self.profile.profile.idn_match}/), but "
                                     f"{idn!r} answered")
        if self.bound_identity is not None and _normal_idn(idn) != _normal_idn(self.bound_identity):
            self._close_transport()
            raise InstrumentMismatch(f"another unit answers: {idn!r} (serial {_serial_of(idn) or '?'}), not "
                                     f"{self.bound_identity!r}")
        self.bound_identity = self.bound_identity or idn
        self.identity = idn
        log.info("%s open (generation %d): %s", self.profile.name, self.generation, idn)

    def _in_step(self) -> str:
        """`*IDN?` until an identity comes back: whatever else answers first was meant for an earlier query."""
        pattern = re.compile(self.profile.profile.idn_match)
        last = ""
        for _ in range(_RESYNC_TRIES):
            last = self.query("*IDN?")
            if pattern.search(last) or "," in last and len(last.split(",")) >= 3:
                return last
            log.warning("%s: %r came before its identity, from an earlier query", self.profile.name, last)
            self._drain()
        raise LinkLost(f"{self.profile.name} did not answer *IDN? in step (last reply {last!r})")

    def _drain(self) -> None:
        """Read and discard replies already waiting."""
        transport = self._require()
        for _ in range(16):
            try:
                transport.read_raw()
            except ScopeTimeout:
                return
            except BaseException as exc:
                self.drop(f"draining failed: {exc}")
                raise

    # ---- exchanges ----------------------------------------------------------------------------------
    def _require(self) -> Transport:
        transport = self._transport
        if transport is None or getattr(transport, "lost", False):
            if transport is not None:
                self.drop("the transport reported its connection lost")
            raise LinkLost(f"{self.profile.name}: not connected")
        return transport

    def _pace(self) -> None:
        pacing = self.profile.profile.pacing_ms / 1000.0
        if pacing > 0 and self._last_io is not None:
            wait = pacing - (self._clock() - self._last_io)
            if wait > 0:
                self._sleep(wait)

    def write(self, cmd: str, *, before: Callable[[], Callable[[], None] | None] | None = None) -> None:
        """Send `cmd`. On any failure the link is dropped: `LinkLost(may_have_arrived=True)`. `before()`: the
        last check, after the pacing and immediately before it goes out; if it raises, nothing is sent and the
        link stays as it is. What it returns (if anything) is called once the transport has the write, or failed
        to take it."""
        transport = self._require()
        self._pace()
        after = before() if before is not None else None
        try:
            transport.write(cmd)
        except BaseException as exc:
            self.drop(f"{cmd!r} failed: {exc!r}")
            if isinstance(exc, Exception):
                raise LinkLost(f"{self.profile.name}: {cmd!r} failed: {exc}", may_have_arrived=True) from exc
            raise
        finally:
            self._last_io = self._clock()
            if after is not None:
                after()

    def query(self, cmd: str) -> str:
        """Ask and read the answer. On any failure the link is dropped: a late answer must never be taken for
        the answer to a later question."""
        transport = self._require()
        self._pace()
        try:
            return transport.query(cmd)
        except BaseException as exc:
            self.drop(f"{cmd!r} failed: {exc!r}")
            if isinstance(exc, Exception):
                raise LinkLost(f"{self.profile.name}: {cmd!r} failed: {exc}", may_have_arrived=True) from exc
            raise
        finally:
            self._last_io = self._clock()

    def agreed(self, ask: Callable[[], T], what: str, *, enough: Callable[[T], bool] | None = None) -> T:
        """`ask()` until two answers in a row are the same: one alone may be wrong and look right. `enough(answer)`:
        the first one will do, as nothing new is decided on it. An instrument that does not agree with itself says
        nothing: the link is dropped (`LinkLost`)."""
        last = ask()
        if enough is not None and enough(last):
            return last
        for _ in range(ASKED_AT_MOST - 1):
            answer = ask()
            if answer == last:
                return answer
            log.warning("%s: %s was answered with %r, and then with %r", self.profile.name, what, last, answer)
            last = answer
        self.drop(f"{what}: {ASKED_AT_MOST} answers, and no two in a row the same")
        raise LinkLost(f"{self.profile.name}: {what} was asked {ASKED_AT_MOST} times, and no two answers in a row were "
                       "the same")

    def settle(self, seconds: float) -> None:
        if seconds > 0:
            self._sleep(seconds)

    def drop(self, reason: str) -> None:
        """End this generation. Its replies, if any are still on their way, reach nobody."""
        if self._transport is None:
            return
        log.log(logging.INFO if reason == "closed" else logging.WARNING, "%s: link dropped (%s)", self.profile.name,
                reason)
        self._close_transport()
        self.dropped_at = self._clock()
        self.drop_reason = reason

    def _close_transport(self) -> None:
        transport, self._transport = self._transport, None
        self.identity = None
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.close()

    def close(self) -> None:
        self.drop("closed")


def _normal_idn(idn: str) -> str:
    """Manufacturer, model and serial: the firmware version may change with an update."""
    return ",".join(p.strip().upper() for p in idn.split(",")[:3])


__all__ = ["LinkLost", "ProtectedLink"]
