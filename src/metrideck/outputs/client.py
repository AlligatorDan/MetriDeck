"""The thin client of a protected supply or load: every decision is the service engine's.

It keeps nothing but the last authorization a result gave it, and never falls back to a direct connection: a
service without the same `protected_outputs` contract is refused. A Safe State goes out on a second connection of
its own, so a long request on the first one never holds it up. No request is waited for without end."""
from __future__ import annotations

import logging
import secrets
import socket
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from ..drivers.protocols import SafeStateResult
from ..errors import DsoError, ScopeTimeout, ServiceGone, UncertainExecution, WaitsForItself
from ..service.client import RemoteTransport
from ..service.endpoint import Endpoint
from .engine import ApplyResult, Auth, EngineStatus, OverrideResult, StopResult
from .wire import (CAPABILITY, PROTECTED_VERSION, apply_from, auth_from, checked_stop_from, override_from,
                   results_from, status_from)

log = logging.getLogger(__name__)

DEADLINE_S = 150.0      # a whole request, waiting included: longer than any wait of the engine's own (120 s)
# how long an acknowledgement (`OutputClient._acknowledge`) is waited for: what is left of its request's time, within
# these. The service answers it at once, whatever the instrument is doing.
TOLD_AT_LEAST_S, TOLD_AT_MOST_S = 1.0, 5.0


def _open(endpoint: Endpoint, instrument_id: str, *, name: str, kind: str, timeout_ms: int,
          keep_outputs_on: bool, expect: dict | None, extra: dict, deadline_s: float = DEADLINE_S,
          cancel: threading.Event | None = None, on_socket: Callable[[socket.socket], None] | None = None) -> RemoteTransport:
    remote = RemoteTransport.connect(endpoint, name=name, kind=kind, share=True, protocol=2,
                                     instrument=instrument_id, timeout_ms=timeout_ms,
                                     keep_outputs_on=keep_outputs_on, expect=expect,
                                     extra={"protected_outputs": PROTECTED_VERSION, **extra},
                                     hello_deadline_s=deadline_s, cancel=cancel, on_socket=on_socket)
    if CAPABILITY not in remote.features:
        remote.close()
        raise DsoError(f"the running MetriDeck service does not offer {CAPABILITY}: it is older than this "
                       "program. Stop it (metrideck service stop) and start it again.")
    return remote


NOW = "now"


class SeenViews:
    """What a backend last saw of its engine, and the authorization that goes with it. Answers come back on more
    than one thread and in any order (a Safe State on its own connection, a rearm answered late), so each is
    compared and taken under one lock, and neither ever goes back: an older view never replaces a newer one, an
    authorization of an older epoch never one of a newer epoch of the same engine."""

    session: str
    last_view: EngineStatus
    auth: Auth

    def _start_seen(self, view: EngineStatus) -> None:
        self._seen_lock = threading.Lock()
        self.last_view = view
        self.auth = Auth(self.session, view.epoch)
        self._auth_incarnation = view.incarnation

    def _seen(self, view: EngineStatus) -> EngineStatus:
        with self._seen_lock:
            last = self.last_view
            if view.incarnation != last.incarnation or view.seq >= last.seq:
                self.last_view = view
                self._adopt_locked(Auth(self.session, view.epoch), view.incarnation)
        return view

    def _adopt(self, auth: Auth, incarnation: str) -> Auth:
        """An authorization a rearm or an override gave: taken unless a newer one has been seen meanwhile."""
        with self._seen_lock:
            self._adopt_locked(auth, incarnation)
        return auth

    def _adopt_locked(self, auth: Auth, incarnation: str) -> None:
        if incarnation != self._auth_incarnation or auth.epoch >= self.auth.epoch:
            self.auth, self._auth_incarnation = auth, incarnation


class OneEnd:
    """The end of a program's session, as its own side asks for it: once, with one outcome. Whoever closes again, also
    while the first is still at it, gets what that one got: what was switched off, or its error. Only where that would
    wait for itself it cannot: from within that very close, or from where nothing can be waited for (`may_wait`: a
    callback of the engine that has to do it): `WaitsForItself`. And one that was asked for where its outcome could not
    be waited for has none yet: whoever closes next asks for it again."""

    def __init__(self, what: str, may_wait: Callable[[], bool] = lambda: True) -> None:
        self._what = what
        self._may_wait = may_wait
        self._lock = threading.Lock()
        self._outcome: Future | None = None
        self._by: int | None = None             # the thread that is at it

    @property
    def asked(self) -> bool:
        return self._outcome is not None

    def once(self, end: Callable[[], list[SafeStateResult]]) -> list[SafeStateResult]:
        with self._lock:
            first = self._outcome is None
            if first:
                self._outcome, self._by = Future(), threading.get_ident()
            outcome = self._outcome
            if not first and not outcome.done() and (self._by == threading.get_ident() or not self._may_wait()):
                raise WaitsForItself(f"{self._what}: closed from inside its own closing, which has to go on first")
        if first:
            try:
                outcome.set_result(end())
            except WaitsForItself as exc:       # under way, but its outcome is not known here
                with self._lock:
                    self._outcome = None
                outcome.set_exception(exc)
            except Exception as exc:  # noqa: BLE001 - raised below, here and to whoever closes again
                outcome.set_exception(exc)
            except BaseException:               # Ctrl+C: this caller's own. The others are not told that all is well
                outcome.set_exception(UncertainExecution(f"{self._what}: closing was interrupted, so what it switched "
                                                         "off is not known here"))
                raise
        try:
            return list(outcome.result())
        except WaitsForItself:
            if first:
                raise
        return self.once(end)                   # another thread, which can wait

    def dropped(self) -> None:
        """It went without an end being asked for: nothing to say to whoever closes it after that."""
        with self._lock:
            if self._outcome is None:
                self._outcome = Future()
                self._outcome.set_result([])


def left_open(results: list[SafeStateResult]) -> list[str]:
    """What an end could not confirm off, in words, for whoever ends a session without looking at its results."""
    return [f"{r.channel} may still be ON: it was to be switched off at the end, and is not confirmed off "
            f"({r.detail or r.outcome})" for r in results if r.outcome != "confirmed"]


def _usable_id(value: Any) -> bool:
    """An id the service keeps whole (see `ScopeService._op_id`)."""
    return isinstance(value, str) and 0 < len(value) <= 64 and value.isprintable() and value.isascii()


class OutputClient(SeenViews):
    def __init__(self, remote: RemoteTransport, urgent: RemoteTransport, instrument_id: str,
                 reopen_urgent: Any = None, deadline_s: float = DEADLINE_S) -> None:
        """`deadline_s`: every request is answered within it, waiting for the connection included, or raises
        `ScopeTimeout` (nothing is ever waited for without end). An answer that says an output was switched on may take
        up to a second longer: it is acknowledged to the service before it is returned (`_acknowledge`)."""
        self._remote = remote
        self._urgent = urgent
        self._reopen_urgent = reopen_urgent
        self._normal = threading.Lock()         # one request at a time on the main connection: how long it waited
        self._urgent_lock = threading.Lock()
        self.deadline_s = deadline_s
        self.instrument_id = instrument_id
        hello = remote.hello_reply
        self.features = list(remote.features)
        self.service_incarnation: str = hello["service_incarnation"]
        self.engine_incarnation: str = hello["engine_incarnation"]
        self._start_seen(status_from(hello["view"]))
        self.transition: tuple[str, int, int] | None = None    # the epoch change the last OFF or release made
        self._end = OneEnd(instrument_id)

    @property
    def session(self) -> str:
        """With the engine. Another one once somebody has stopped this program and allowed it again."""
        return self._remote.hello_reply["session"]

    @classmethod
    def connect(cls, endpoint: Endpoint, instrument_id: str, *, name: str = "MetriDeck", kind: str = "client",
                timeout_ms: int = 3000, keep_outputs_on: bool = False,
                expect: dict[str, str | None] | None = None, deadline_s: float = DEADLINE_S,
                cancel: threading.Event | None = None, on_socket: Callable[[socket.socket], None] | None = None) -> "OutputClient":
        """`keep_outputs_on`: if this program ends without closing, what it switched on stays on. `deadline_s`:
        the longest any request may take, the hello included (one that switches an output on: up to a second more, see
        `__init__`)."""
        remote = _open(endpoint, instrument_id, name=name, kind=kind, timeout_ms=timeout_ms,
                       keep_outputs_on=keep_outputs_on, expect=expect, extra={}, deadline_s=deadline_s,
                       cancel=cancel, on_socket=on_socket)
        hello = remote.hello_reply
        if not hello.get("urgent_key") or not hello.get("engine_incarnation"):
            remote.close()
            raise DsoError(f"the running MetriDeck service does not speak {CAPABILITY} completely: stop it "
                           "(metrideck service stop) and start it again")

        def urgent(**tracking) -> RemoteTransport:
            return _open(endpoint, instrument_id, name=name, kind=kind, timeout_ms=timeout_ms,
                         keep_outputs_on=keep_outputs_on, expect=expect,
                         extra={"urgent_for": hello["session"], "urgent_key": hello.get("urgent_key")},
                         deadline_s=deadline_s, **tracking)
        try:
            first = urgent(cancel=cancel, on_socket=on_socket)
        except BaseException:
            remote.abort()
            raise
        return cls(remote, first, instrument_id, reopen_urgent=urgent, deadline_s=deadline_s)

    # ---- requests -------------------------------------------------------------------------------------
    def _call(self, op: str, *, urgent: bool = False, answer: Callable[[dict], Any] | None = None,
              **fields: Any) -> Any:
        """The reply; with `answer`, the reply's `result` read by it, and every ON that says acknowledged
        (`_acknowledge`) before anything else of this program goes out on that connection, its end included.

        Every request says when it was decided (`decided_at`: this computer's `time.perf_counter()`, the
        same clock as the service's on this computer, so its way there counts too) and until when it is waited
        for (`deadline_at`, on that clock, and `expires_in`, from when it goes out): nothing is decided for it
        after that. A decision `"now"` is taken as this is called; it also says how long it waited before it
        went out (`decided_ago`), behind another request or for the connection. Anything that changed meanwhile
        makes it stale."""
        decided = time.perf_counter()      # (`monotonic` ticks every 15.6 ms on Windows: too coarse to order by)
        budget = self.deadline_s

        def stamp(header: dict) -> None:
            now = time.perf_counter()
            if header.get("epoch") == NOW:
                header["decided_ago"] = max(0.0, now - decided)
            header["decided_at"] = decided
            header["deadline_at"] = decided + budget
            header["expires_in"] = decided + budget - now
        lock = self._urgent_lock if urgent else self._normal
        if not lock.acquire(timeout=budget):
            raise ScopeTimeout(f"{self.instrument_id}: {op} was not sent: another request of this program held the "
                               f"connection for all of {budget:g} s")
        try:
            remote = self._urgent if urgent else self._remote
            left = max(0.001, decided + budget - time.perf_counter())
            try:
                reply, _ = remote._request({"op": op, **fields}, waits=True, before_send=stamp, total_s=left)
            except DsoError as exc:
                if getattr(exc, "value_error", False):
                    raise ValueError(str(exc)) from None
                raise
            if answer is None:
                return reply
            result = answer(reply["result"])
            if result.on:
                self._acknowledge(remote, result.on, decided + budget - time.perf_counter())
            return result
        finally:
            lock.release()

    def _acknowledge(self, remote: RemoteTransport, on: tuple[tuple[str, int], ...], left: float) -> None:
        """This program has received that these outputs are ON: say so to the service, which leaves on, when this
        program ends, only what it was told so. If that is not answered (the connection went at that very moment),
        nobody can know whether it arrived. The program still gets its result: it must never hear that an ON
        failed which may be left on; if it did not arrive, the output goes off, as after any lost connection (the
        next request says that it is lost). A service that answers "no" did not take it: that is raised."""
        try:
            remote._request({"op": "out_told", "on": [list(x) for x in on]}, waits=True,
                            total_s=min(TOLD_AT_MOST_S, max(TOLD_AT_LEAST_S, left)))
        except (ServiceGone, ScopeTimeout) as exc:
            remote.abort()                      # whichever way it failed, this session is over, and says so
            log.warning("%s: %s was switched on, and then the connection to the service was lost (%s): it is switched "
                        "off, unless the service has already heard that this program knows it is on and it is to be "
                        "kept on", self.instrument_id, ", ".join(ch for ch, _gen in on), exc)

    def _result(self, result: ApplyResult) -> ApplyResult:
        """A change comes with the view it was taken in: in order with every other view (a repeated request's
        is as old as its first answer, so it never replaces anything newer)."""
        self._moved(result.moved)
        if result.view is not None:
            self._seen(result.view)
        return result

    def _epoch(self, auth: Auth | str | None) -> int | str | None:
        """`auth` None: the last one a result gave; `"now"`: decided as the request arrives."""
        if auth == NOW:
            return NOW
        auth = self.auth if auth is None else auth
        return None if auth is None else auth.epoch

    def view(self) -> EngineStatus:
        """What the service knows, without asking the instrument. Looking again refreshes `auth`."""
        return self._seen(status_from(self._call("out_view")["view"]))

    def status(self, *, measure: bool = True) -> EngineStatus:
        """Ask the instrument (states, and with `measure` its settings and readings)."""
        return self._seen(status_from(self._call("out_status", measure=measure)["view"]))

    def query(self, cmd: str) -> str:
        """One of the profile's own queries; nothing else is taken."""
        return self._call("out_query", cmd=cmd)["reply"]

    def apply(self, channel: str, *, volts: float | None = None, amps: float | None = None,
              on: bool | None = None, auth: Auth | str | None = None, op_id: str | None = None,
              renew: bool = False, expect_volts: float | None = None,
              expect_amps: float | None = None) -> ApplyResult:
        """`expect_volts`, `expect_amps`: the settings an ON was decided on; it is refused at any others."""
        self.transition = None
        return self._result(self._call("out_apply", answer=apply_from, channel=channel, volts=volts, amps=amps, on=on,
                                       epoch=self._epoch(auth), op_id=op_id, renew=renew,
                                       expect_volts=expect_volts, expect_amps=expect_amps))

    def _moved(self, moved) -> None:
        self.transition = None if not moved else (self.engine_incarnation, int(moved[0]), int(moved[1]))

    def apply_load(self, *, mode: str | None = None, level: float | None = None, on: bool | None = None,
                   expected_mode: str | None = None, auth: Auth | str | None = None, op_id: str | None = None,
                   renew: bool = False, expect_level: float | None = None) -> ApplyResult:
        self.transition = None
        return self._result(self._call("out_apply_load", answer=apply_from, mode=mode, level=level, on=on,
                                       expected_mode=expected_mode, epoch=self._epoch(auth), op_id=op_id,
                                       renew=renew, expect_level=expect_level))

    def safe_state(self, *, request_id: str | None = None) -> StopResult:
        """Every output off now, whoever controls it; then nothing changes until somebody rearms it. On the
        urgent connection; if that is gone, on a new one for this session, and last on the main one (the same
        request id each time: it is done once)."""
        rid = request_id if _usable_id(request_id) else secrets.token_hex(8)    # never one the service would drop
        expected = [o.channel for o in self.last_view.outputs]
        try:
            reply = self._call("out_safe_state", urgent=True, request_id=rid)
        except ServiceGone as first:
            reply = None
            if self._reopen_urgent is not None:
                try:
                    with self._urgent_lock:
                        self._urgent.abort()
                        self._urgent = self._reopen_urgent()
                    reply = self._call("out_safe_state", urgent=True, request_id=rid)
                except DsoError:
                    reply = None
            if reply is None:
                try:
                    reply = self._call("out_safe_state", request_id=rid)
                except ServiceGone:
                    raise first from None
        if isinstance(reply.get("view"), dict):
            self._seen(status_from(reply["view"]))     # what is known now, without the main connection
        return checked_stop_from(reply.get("result"), expected, rid)

    def release(self) -> bool:
        """Give up control, staying connected. False: something this session switched on may be on."""
        self.transition = None
        reply = self._call("out_release")
        self._moved(reply.get("moved"))
        return bool(reply["released"])

    def set_keep_outputs_on(self, keep: bool) -> None:
        self._call("out_keep", keep=bool(keep))

    @property
    def lost(self) -> bool:
        return bool(self._remote.lost) or not self._remote.usable

    @property
    def service_lost(self) -> str | None:
        """Why the connection to the service stopped working, or None while it is there."""
        return self._remote.lost

    @property
    def client_id(self) -> int | None:
        return self._remote.client_id

    def acknowledge_off(self, channel: str, *, generation: int | None = None,
                        incarnation: str | None = None) -> None:
        """Say, as a person who has looked, that an output only a person can confirm is off (OFF was sent).
        `generation`: of the OFF they looked at, on the engine `incarnation`; by default the one in the last
        view."""
        if generation is not None and not incarnation:
            raise ValueError("a confirmation about a given OFF (generation) must also say which engine it was seen on "
                             "(incarnation): an OFF's number on another engine is another OFF")
        if generation is None:
            generation = self.last_view.output(channel).off_generation
            incarnation = incarnation or self.last_view.incarnation
        self._call("out_acknowledge_off", channel=channel, generation=int(generation),
                   expected_incarnation=incarnation)

    def rearm(self, revision: int, *, incarnation: str | None = None) -> Auth:
        """`incarnation`: of the engine the Safe State `revision` was seen on (refused if it was restarted);
        by default this connection's."""
        auth = auth_from(self._call("out_rearm", revision=int(revision),
                                    expected_incarnation=incarnation or self.engine_incarnation)["auth"])
        return self._adopt(auth, self.engine_incarnation)

    def override(self, *, expected_controller: str, expected_epoch: int,
                 incarnation: str | None = None) -> OverrideResult:
        result = override_from(self._call("out_override", expected_controller=expected_controller,
                                          expected_epoch=int(expected_epoch),
                                          expected_incarnation=incarnation or self.engine_incarnation)["result"])
        self._adopt(result.auth, self.engine_incarnation)
        return result

    # ---- the end --------------------------------------------------------------------------------------
    def close(self, *, clean: bool = True) -> list[SafeStateResult]:
        """End this program's session. `clean`: what it left on stays on (a failed OFF is still switched off);
        otherwise what it answers for is switched off, unless it connected with `keep_outputs_on`. It ends once:
        closed again (also from another thread meanwhile), this waits for that, and returns or raises the same."""
        def end() -> list[SafeStateResult]:
            started = time.perf_counter()
            try:
                return list(results_from(self._call("out_end", clean=bool(clean))["results"]))
            finally:
                for remote in (self._urgent, self._remote):
                    try:
                        remote.close(total_s=max(0.001, started + self.deadline_s - time.perf_counter()))
                    except Exception:  # noqa: BLE001 - closing never hides what the end said
                        remote.abort()
        return self._end.once(end)

    def abort(self) -> None:
        """Drop both connections at once, as a crash would: the service ends the session abnormally. It waits for
        nothing. Closing after that says nothing (unless a close was under way: that one's outcome)."""
        self._end.dropped()
        self._urgent.abort()
        self._remote.abort()

    def __enter__(self) -> "OutputClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is not None and self._end.asked:
            return                          # closed in the block, which said how that went: its exception counts
        for line in left_open(self.close(clean=exc_type is None)):
            log.warning("%s: %s", self.instrument_id, line)
