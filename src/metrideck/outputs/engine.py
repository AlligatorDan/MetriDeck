"""The one authoritative executor of a power supply or electronic load.

Every desktop, Python and CLI operation on the instrument comes here as an intention (change a setting, switch
an output, Safe State) and the engine decides the exchanges. One executor thread does all instrument I/O, with
Safe State ahead of everything else; a second one writes the record of what a restarted service must know, so that a
slow disk does not hold up an OFF (`_on_record`). The rules are in docs/design/output-safety-plan.md; in short:

* **Authorization** is `Auth(session, epoch)`, captured when something is decided. An operation that may
  energise or change a setting is admitted only while its epoch is current, no Safe State is under way or
  latched, and its session controls the instrument (or may be granted control). Any explicit OFF, every Safe
  State and every loss of control moves the epoch, so nothing decided before them can follow them.
* **Reservation**: just before an ON is written the engine checks the authorization again and records who
  answers for the output. The executor then keeps the conversation until the operation ends or reaches a
  checkpoint, so a Safe State's OFF always comes after it on the same link.
* **Evidence**: an output is ON or OFF only from a strictly parsed reply on the current link generation. One reply may
  be wrong and look right, so whatever an ON or a finished OFF depends on (a state, a setting, a load's mode, which
  instrument answers) is asked until two replies in a row agree (`ProtectedLink.agreed`); one that only says what was
  known already is enough for a look on which nothing is decided, unless something was switched off within the last
  `_OFF_HOLDS_S`. An output that reads ON again within that time of a confirmed OFF was not switched off after all: it is
  owed again, by everybody, and sent again (`_came_back_locked`). What switches several outputs off says what the last
  read says (`_as_last_read`).
  An ON whose link failed before its outcome was read may still take effect (`uncertain`): only an OFF read
  `late_command_window_s` after the old link closed clears it, and it is never sent again by itself.
* **Responsibility**: the session that switched an output on answers for it until it is confirmed off or
  the session ends cleanly. An abnormal end switches off what it answered for (unless it opted out); an OFF
  that fails stays an obligation, and nobody else is given control while one is open. One that never reached the
  instrument goes out by itself as soon as it can (`_after_job`, `_run_undelivered`). What a session answers
  for is one ON of the output (an activation, `_Activation.gen`): what is bound to that ON, such as a block's
  cleanup, is not about a later one. The same rule (`_gate_locked`) admits a change and lets each of its writes
  go out: what was admitted before an OFF was owed is refused at its write. Programs that ended are forgotten in
  one place (`_reap_sessions_locked`), once they answer for nothing.
* **Told or off**: an ON is left on by the end of its program only if that program acknowledged that very ON
  (`acknowledge_on`), having received the answer that said so (`ApplyResult.on`, `PreserveReport.on`). The engine
  presumes nothing: whatever was cut short, timed out, lost on its way or forgotten goes off at any end. What a
  change answers is decided in one step under the lock (`_commit`): an ON that may not be told any more (its caller
  or its time gone, its program ended, something changed) is not in any answer. An end is fenced on the caller's
  thread and decided on the executor (`_run_end`), after whatever job of it was running, and it is done once its
  OFFs have gone out.
* **Safe State** is latched: once done, nothing is switched on or changed until a deliberate `rearm()` against
  that very Safe State.
"""
from __future__ import annotations

import contextlib
import itertools
import logging
import math
import queue
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from typing import Any, Literal, NamedTuple

from ..drivers.protocols import SafeStateResult
from ..drivers.scpi_profile import LOAD_INPUT
from ..errors import (ControlDenied, ControlEnded, DsoError, InstrumentMismatch, Interrupted, NotInControl,
                      ProtocolError, SafeStateLatched, ScopeTimeout, StaleDecision, UncertainExecution,
                      VerificationFailed, WaitsForItself)
from .link import LinkLost, ProtectedLink
from .profile import ProtectedProfile

log = logging.getLogger(__name__)

URGENT, OFF, NORMAL = 0, 1, 2       # job priorities: Safe State, any other switching off, everything else
_ATTEMPTS = 2                       # per output and Safe State: the second one on a new link
_SLOW_RELAY_S = 0.3                 # an output that still reads its old state after ON is read once more
_OFF_HOLDS_S = 3.0                  # an output that reads ON again this soon after a confirmed OFF: it did not work
_AGAIN_AT_MOST, _AGAIN_WITHIN_S = 3, 30.0   # how often that OFF is sent again by itself, and in what time
_RETRY_S = (1.0, 2.0, 5.0, 10.0, 30.0)      # an OFF that could not reach the instrument: when that is tried again (the
                                    # last one over and over), if nothing else reaches it before
_SAME = 1e-9                        # a setting that reads back this close to a value has that value
_RECORD_FIRST_S = 0.25              # how long an OFF or a Safe State waits at most to be on record before it goes out,
                                    # and for the record of what was done before it
_HANDOFF_WAIT_S = 10.0              # how long a stop or a give-up waits for a write already past its last check
_RESULTS_KEPT = 64                  # operation results kept per session, for repeated requests
_IDS_KEPT = 100_000                 # operation ids remembered per session, whose requests are not done again
_STOPS_KEPT = 256              # Safe State requests remembered by id, also of sessions that have ended
_ENDS_KEPT = 256               # ends whose outcome is remembered (one under way, or that left something open: always)


# ---- what the engine publishes ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Auth:
    """A decision's authorization: valid while `epoch` is the instrument's current one."""

    session: str
    epoch: int


@dataclass(frozen=True)
class OutputView:
    """One output as the engine knows it. `state` is `on` or `off` only from valid evidence on the current
    link; `uncertain`: an earlier ON may still take effect, so OFF is not claimed."""

    channel: str
    state: Literal["on", "off", "unknown"]
    reportable: bool
    settable: bool
    last_command: bool | None
    responsible: str | None             # the name of the session that answers for it
    needs_off: bool                     # an OFF was asked for and has not been confirmed
    uncertain: bool
    evidence_at: float | None
    v_set: float | None = None
    i_set: float | None = None
    v_meas: float | None = None
    i_meas: float | None = None
    p_meas: float | None = None
    mode: str | None = None
    level: float | None = None
    responsible_session: str | None = None      # the session id behind `responsible`, to tell one's own
    responsible_pid: int = 0
    contradicted: bool = False          # its report said OFF after an ON went out: only a person can confirm OFF
    off_generation: int = 0             # which OFF a person's word is about (`acknowledge_off(generation=)`)
    on_checkable: bool = True           # its settings can be read back, so an ON decided on them can be checked
                                        # (`expect_volts`...): without, the desktop does not offer ON

    def needs_word(self) -> bool:
        """Only a person can confirm it is off: it cannot report itself, or its report contradicted an ON."""
        return not self.reportable or self.contradicted


@dataclass(frozen=True)
class StopResult:
    """A completed Safe State: exactly one result per output."""

    revision: int
    results: tuple[SafeStateResult, ...]
    by: str
    at: float
    request_id: str | None = None
    duplicate: bool = False
    record_error: str = ""      # it could not be written where a restarted service finds it

    @property
    def failed(self) -> list[SafeStateResult]:
        return [r for r in self.results if r.outcome == "failed"]


@dataclass(frozen=True)
class EngineStatus:
    instrument: str
    incarnation: str
    epoch: int
    latched: bool
    stop_revision: int
    pending_stops: int
    controller: str | None
    controller_name: str | None
    outputs: tuple[OutputView, ...]
    link_open: bool
    link_generation: int
    identity: str | None
    error: str | None = None
    last_stop: StopResult | None = None
    blocked: str | None = None
    controller_pid: int = 0
    seq: int = 0                        # views of one incarnation in the order they were taken

    def output(self, channel: str) -> OutputView:
        for o in self.outputs:
            if o.channel == channel:
                return o
        raise KeyError(channel)


@dataclass(frozen=True)
class ApplyResult:
    """`moved`: the epoch change this very operation made (an OFF: `(before, after)`), so that its caller can
    tell its own step from anybody else's. `on`: what this answer tells its program is ON because it asked for it
    (`(output, which ON of it)`): whoever receives it acknowledges that (`OutputEngine.acknowledge_on`)."""

    channel: str
    auth: Auth
    output: OutputView
    duplicate: bool = False
    moved: tuple[int, int] | None = None
    view: EngineStatus | None = None    # the whole view `output` was taken in (in order by its `seq`)
    on: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class PreserveReport:
    """What `finish_preserve` did. `errors`: what was not restored (the block's caller raises them);
    `notes`: what was deliberately left (an output switched off in the block, one that cannot report); `on`: what
    it switched back on, to be acknowledged (as `ApplyResult.on`)."""

    errors: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    on: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class OverrideResult:
    """`granted`: control was handed over, once everything the other program answered for was confirmed off.
    Otherwise `open` names what is still answered for (a failed OFF, or one that needs a person's word)."""

    revoked: str
    results: tuple[SafeStateResult, ...]
    auth: Auth
    granted: bool = True
    open: tuple[str, ...] = ()
    why: str = ""                       # why it was not granted


# ---- the engine's own records ----------------------------------------------------------------------------
@dataclass
class _Session:
    id: str
    name: str
    pid: int
    keep_outputs_on: bool
    # "open"; "ending" from the moment its end is asked for (nothing more of it is admitted or told), until the
    # executor has decided what it leaves on (`_run_end`); then "ended", and forgotten once it answers for nothing
    state: Literal["open", "ending", "ended"] = "open"
    ended_why: str | None = None        # why it lost control: refused until it deliberately goes on
    results: OrderedDict = field(default_factory=OrderedDict)    # op id -> (request, Future)
    restoring: Any = None               # (job, snapshot) of the restoration it last asked for
    used: dict[str, float] = field(default_factory=dict)    # its op ids, oldest first, also those whose result is
                                                # no longer kept (`_IDS_KEPT`), and when each was decided
    forgotten: float = -math.inf                # the latest decision whose id is no longer kept: a request that was
                                                # decided no later may be a copy of one that has been done
    offered: dict[tuple[str, int], None] = field(default_factory=dict)  # the ONs (output, `_Activation.gen`) an
                                                # answer to its program has told of, oldest first: only those can be
                                                # acknowledged (`_IDS_KEPT` of them)
    told: dict[str, int] = field(default_factory=dict)  # output -> the latest ON of it (`_Activation.gen`) that its
                                                # program acknowledged: only that one may be left on
    key: str = field(default_factory=lambda: secrets.token_hex(16))     # never published

    @property
    def alive(self) -> bool:
        return self.state == "open"


@dataclass(frozen=True)
class _Activation:
    """Who answers for an output that may be on, and for which ON: `gen` tells one ON of an output from any later
    one, also of the same program (what a block switched on is that ON, not whatever its program did since)."""

    gen: int
    owner: str                          # a session id (or "previous-service")


@dataclass(frozen=True)
class _OffDemand:
    """An OFF demanded of an output and not confirmed: `gen` is the output's `off_gen` when it was demanded (what a
    person's word is about). `exempt`: the one program (a session id) whose own OFF it is, which may go on changing
    the instrument in spite of it; None: it binds everybody (a Safe State, an override, the end of a program, a
    restart, or two programs that both asked for it)."""

    gen: int
    exempt: str | None


class _LastOff(NamedTuple):
    """A confirmed OFF: when, and who had answered for the output until then."""

    at: float
    activation: _Activation | None


@dataclass
class _Output:
    channel: str
    reportable: bool
    settable: bool
    state: bool | None = None
    evidence_gen: int = 0
    evidence_at: float | None = None
    last_command: bool | None = None
    activation: _Activation | None = None   # who answers for it (changed only by the engine's helpers)
    off: _OffDemand | None = None           # an OFF owed (`_owe_off`), until it is confirmed (`_discharge_locked`)
    off_link: int = 0                       # the link generation on which that OFF went out last (0: it has not)
    off_arrived: bool = False               # the instrument has answered something since, on that link: it has got it
    gens: int = 0                           # counts its activations
    on_pending: bool = False                # an ON is reserved and about to go out: it may land at any time
    uncertain_since: float | None = None    # an ON may still take effect: since it went out (or may have)
    on_sent_at: float | None = None         # (one that cannot report itself) when ON last went out
    contradicted: bool = False              # ON went out and its own report said OFF: that report is no proof
    on_seen_at: float | None = None         # when it last read ON: an ON in doubt since then was seen to land
    settings_pending: bool = False          # a setting write is about to go out
    settings_uncertain_since: float | None = None   # a setting write that may still take effect
    off_gen: int = 0                        # counts the OFFs demanded of it: a person's word is about one of them
    readings: dict[str, Any] = field(default_factory=dict)
    switches: int = 0                       # counts what may have switched it: a measurement is of one state
    last_off: "_LastOff | None" = None      # the OFF of it that was confirmed last, until it is switched on
    again: bool = False                     # that OFF is about to be sent again (`_send_again_locked`)
    sent_again: tuple[float, ...] = ()      # when the engine sent an OFF of it again by itself, lately

    @property
    def responsible(self) -> str | None:
        """The session that answers for it (a session id), if any."""
        return None if self.activation is None else self.activation.owner

    @property
    def needs_off(self) -> bool:
        """An OFF was demanded and has not been confirmed."""
        return self.off is not None

    def unmeasured(self) -> None:
        """(lock held) It may be switching, or was seen to switch: what was measured is of the state before."""
        self.switches += 1
        if any(self.readings.get(k) is not None for k in ("v_meas", "i_meas", "p_meas")):
            self.readings = {**self.readings, "v_meas": None, "i_meas": None, "p_meas": None}

    def answered(self) -> bool:
        """May it be on, or is something about it still open? Then whoever answers for it keeps answering."""
        return (self.state is not False or self.needs_off or self.on_pending or self.uncertain_since is not None
                or self.contradicted)

    def on_doubt(self) -> bool:
        """An ON may have taken effect, or may still, whatever the instrument says now."""
        return self.on_pending or self.uncertain_since is not None or self.contradicted

    def settings_doubt(self) -> bool:
        return self.settings_pending or self.settings_uncertain_since is not None


_UNSENT = object()
_ANY = object()             # (`_still_answers`) any activation of a session


class _Outcome(Future):
    """What becomes of a job. `job`: so that a caller that stops waiting can say so (`_give_up`). It cannot be waited
    for on the engine's own threads (a listener of the engine): the job is done only once that has returned."""

    def __init__(self, job: "_Job | None") -> None:
        super().__init__()
        self.job = job
        self.engines: tuple[threading.Thread, ...] = ()     # the threads that settle it, once it is in the queue

    def _may_wait(self) -> None:
        if not self.done() and threading.current_thread() in self.engines:
            raise WaitsForItself("this is waited for inside the engine's own callback: it is done once that has "
                                 "returned")

    def result(self, timeout: float | None = None) -> Any:
        self._may_wait()
        return super().result(timeout)

    def exception(self, timeout: float | None = None) -> BaseException | None:
        self._may_wait()
        return super().exception(timeout)


class _Settled(_Outcome):
    """The outcome of an OFF whose settings were refused: it cannot be called back either."""

    def __init__(self, job: "_Job | None", refused: Exception) -> None:
        super().__init__(job)
        self.refused = refused

    def cancel(self) -> bool:
        return False


class _JobFuture(_Outcome):
    """A job's future. Switching off and Safe State cannot be called back once admitted: whoever stops waiting,
    they go out."""

    def cancel(self) -> bool:
        return self.job.priority == NORMAL and super().cancel()


@dataclass
class _Job:
    priority: int
    kind: str
    run: Callable[["_Job"], Any]
    future: _Outcome | None = None      # (made here: `_JobFuture`)
    session: str | None = None
    auth: Auth | None = None            # a sensitive job is cut short once this is not current any more
    readonly: bool = False              # a status read: gives way to a waiting Safe State
    moved: tuple[int, int] | None = None    # the epoch change its admission made
    abandoned: bool = False             # (under the lock) its caller stopped waiting: it decides nothing more
    outcome: Any = _UNSENT              # (under the lock) what it decided, once it has
    deadline: float | None = None       # time.perf_counter() after which nothing but an OFF goes out for it
    sent: bool = False                  # (under the lock) something other than an OFF went out for it
    switched_on: dict = field(default_factory=dict)    # (under the lock) output -> the activation of an ON it was to
                                                       # bring about: sent (or maybe), or found on already
    block: "_Snapshot | None" = None    # (an explicit OFF) the `preserved()` block it was asked for in
    recorded: threading.Event | None = None     # (an OFF, a Safe State) that it was asked for is on record

    def __post_init__(self) -> None:
        if self.future is None:
            self.future = _JobFuture(self)


@dataclass
class _Snapshot:
    handle: str
    session: str
    disruptions: int
    stop_rev: int
    saved: dict[str, dict[str, Any]]
    # explicitly switched off by its own program in the block, and switched on by it in the block: output -> the
    # activation (`gen`) it was about (of the OFF: the one answered for then; of the ON: the last such ON). An output
    # that was on before it and is switched on in it was switched off in between, by whomever: it is the block's now.
    # Not one that was found on as it was before it, nor one a change of mode only switched back on.
    switched_off: dict[str, int] = field(default_factory=dict)
    energised: dict[str, int] = field(default_factory=dict)
    # what was on before it, each with the last OFF demanded of it by then (`_Output.off_gen`): one of which none has
    # been demanded since is on as it was before it (but for the OFF of a change of mode, which switched it on again)
    on_before: dict[str, int] = field(default_factory=dict)


class _Reserved(NamedTuple):
    """An ON reserved (`_reserve_on`), and what to put back if it is not sent after all."""

    mine: _Activation                   # this ON's activation
    activation: _Activation | None      # the one before it
    state: bool | None
    last_command: bool | None
    last_off: _LastOff | None
    snap: _Snapshot | None              # the block that counts it as switched on in it
    energised: int | None               # that block's record of the output before it


class _GiveWay(Exception):
    """A status read stops for a Safe State that is waiting."""


class _NotSent(Interrupted):
    """The last check refused a write: it was not sent."""


class _StillWriting(Exception):
    """(executor) The record takes long to be written, and something that switches off waits. `asked`: done once it has
    been written."""

    def __init__(self, asked: Future) -> None:
        super().__init__("writing down what a restarted service must know takes long, and something that switches off "
                         "waits")
        self.asked = asked


def off_outcome(output: "OutputView | None") -> str:
    """What is known of an OFF, in words: switched off only where the instrument confirmed it."""
    if output is not None and output.state == "off" and not output.needs_off:
        return "it was switched off"
    return "OFF was sent, but it is not confirmed off: it may still be ON"


def _finite(name: str, value: float, maximum: float, unit: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, not {value!r}")
    try:
        v = float(value)
    except OverflowError:
        raise ValueError(f"{name} is far out of range") from None
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, not {value!r}")
    if v < 0:
        raise ValueError(f"{name} must be >= 0 {unit}, got {v:g}")
    if v > maximum:
        raise ValueError(f"{name} {v:g} {unit} exceeds the profile limit {maximum:g} {unit}")
    return v


class OutputEngine:
    """One per physical supply or load. `open_transport()` opens a new connection each time it is called."""

    def __init__(self, profile: ProtectedProfile, open_transport: Callable[[], Any], *, instrument_id: str,
                 expected_identity: str | None = None, clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 on_obligations: Callable[[list[dict]], None] | None = None,
                 inherited: Iterable[dict] | None = None,
                 on_latch: Callable[[dict | None], None] | None = None,
                 latch: dict | None = None,
                 on_state: Callable[[list[dict], dict | None], None] | None = None) -> None:
        """`on_state(records, latch)`: what a restarted service must know, in one write, whenever it changes (and
        before an ON or a setting goes out): the outputs somebody still answers for, and the Safe State latch
        (None: nothing latched). Writes are made one at a time, each of the state as it is when it starts, so an
        older one never lands after a newer one; a result is given once what it changed is written.
        `on_obligations(records)` and `on_latch(record)`: the same as two writes, where `on_state` is not given.
        `inherited`, `latch`: such records from before a restart: changes are refused until those outputs are
        switched off, and a latched Safe State stays latched."""
        self.profile = profile
        self.instrument_id = instrument_id
        self.incarnation = secrets.token_hex(8)
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self.link = ProtectedLink(open_transport, profile, expected_identity=expected_identity,
                                  clock=self._clock, sleep=self._sleep)
        self._on_obligations = on_obligations
        self._on_latch = on_latch
        self._on_state = on_state
        self._persist_lock = threading.RLock()  # one write at a time; taken before `_lock`, never inside it
        # held from a write's last check until the transport has it: what stops a write (a Safe State, an OFF, an
        # override, a caller that gives up) is admitted before that check or after the write, never in between.
        # Taken after `_persist_lock` and before `_lock`.
        self._handoff = threading.RLock()
        self._sent_latch: Any = _UNSENT
        self._record_failed: str | None = None  # the last write failed: nothing more is admitted until one works
        self._rearm_unwritten = False           # (under `_persist_lock`) enabled again, not yet on record
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._seq = itertools.count()
        self._sessions: dict[str, _Session] = {}
        self._stop_requests: OrderedDict = OrderedDict()   # (session, request id) -> the Safe State's future
        self._ends: OrderedDict[str, Future] = OrderedDict()    # session -> its end: one outcome, whoever asks
        self._outputs = {ch: _Output(ch, profile.reportable(ch), ch in profile.settable) for ch in profile.outputs}
        self._epoch = 0
        self._last_change = "nothing yet"
        self._latched = False
        self._stop_rev = 0
        self._pending_stops = 0
        self._last_stop: StopResult | None = None
        self._controller: str | None = None
        self._blocked: str | None = None
        self._stopping: str | None = None   # the service is stopping: nothing more is admitted
        self._invalidated_real = 0.0        # time.perf_counter() of the last change of epoch, for decision ages
        self._error: str | None = None
        self._disruptions = 0               # foreign OFFs, Safe States and changes of control: stale snapshots
        self._disruption_why = ""
        self._snapshot: _Snapshot | None = None
        # (executor) what the last look (`_read_state`) says is on, and when it was asked as it first said so; until two
        # replies agree, and if they never do: what one of its replies said is on
        self._reads_on: dict[str, float] = {}
        self._sent_obligations: Any = _UNSENT
        self._listeners: list[Callable[[EngineStatus], None]] = []
        self._view_seq = itertools.count(1)
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._job: _Job | None = None       # (executor) the job running now: who an OFF it sends is owed to
        # (executor) an OFF that never reached the instrument: when (time.monotonic()) the engine sees by itself whether it
        # can be reached again, how often it has by now, and whether another unit answered there (then it does not)
        self._retry_at: float | None = None
        self._retries, self._stranger = 0, False
        self._tried: set[tuple[str, int]] = set()   # the OFFs that did not get through although the instrument answers
        self._closed = False
        self._thread = threading.Thread(target=self._executor, name=f"outputs-{instrument_id}", daemon=True)
        # what the executor wants written down is written on a thread of its own, so that a disk that hangs does not hold
        # up what switches off (`_on_record`): what was asked for, and since when (time.monotonic()) it is at it
        self._writes: queue.SimpleQueue = queue.SimpleQueue()
        self._writing_since: float | None = None
        self._writer = threading.Thread(target=self._write, name=f"outputs-{instrument_id}-record", daemon=True)
        if isinstance(latch, dict):
            self._inherit_latch(latch)
        with self._lock:
            self._sent_latch = self._latch_record_locked()     # as it was found
        inherited = [r for r in (inherited or ()) if r.get("channel") in self._outputs]
        if inherited:
            self._inherit(inherited)
        # only now: a Safe State that was under way is done again knowing what may still be on
        self._writer.start()
        self._thread.start()

    # ---- sessions and views -----------------------------------------------------------------------
    def open_session(self, name: str, *, pid: int = 0, keep_outputs_on: bool = False) -> str:
        with self._lock:
            sid = f"{name}#{next(self._ids)}"
            self._sessions[sid] = _Session(sid, name, int(pid), bool(keep_outputs_on))
            return sid

    def set_keep_outputs_on(self, session: str, keep: bool) -> None:
        """Whether what this session switched on stays on if it ends abnormally."""
        with self._lock:
            self._session(session).keep_outputs_on = bool(keep)

    def release(self, session: str) -> bool:
        """Give up control while staying connected, so another program may change the instrument. False (and
        control is kept): something this session switched on may still be on."""
        return self.release_control(session)[0]

    def release_control(self, session: str) -> tuple[bool, tuple[int, int] | None]:
        """`release`, and the epoch change it made (None if it made none: it did not control it)."""
        with self._after_handoff(), self._lock:
            s = self._session(session)
            if self._controller != session:
                return True, None
            if any(o.responsible == session and o.answered() for o in self._outputs.values()):
                return False, None
            self._controller = None
            before = self._epoch
            self._invalidate(f"{s.name} let go of it")
            self._disrupt(f"{s.name} let go of it")
            moved = (before, self._epoch)
        self._publish()
        return True, moved

    def session_alive(self, session: str, *, pid: int, key: str) -> bool:
        """For a second connection of a session: only with the key its first one was given."""
        with self._lock:
            s = self._sessions.get(session)
            return (s is not None and s.alive and s.pid == int(pid)
                    and secrets.compare_digest(s.key.encode(), str(key).encode()))

    def session_key(self, session: str) -> str:
        with self._lock:
            return self._session(session).key

    def session_name(self, session: str) -> str:
        with self._lock:
            s = self._sessions.get(session)
            return s.name if s is not None else session

    def auth(self, session: str, *, decided_ago: float = 0.0, decided_at: float | None = None) -> Auth:
        """The authorization for a decision taken now, on what is known now. `decided_at` (`time.perf_counter()`)
        or `decided_ago` (seconds before now): when it was really taken, before it waited to get here; if
        anything changed since, it is stale."""
        with self._lock:
            when = decided_at if decided_at is not None else (time.perf_counter() - decided_ago if decided_ago > 0
                                                              else None)
            if when is not None and when <= self._invalidated_real:
                return Auth(session, self._epoch - 1)
            return Auth(session, self._epoch)

    def view(self, error: str | None = None) -> EngineStatus:
        """What is known, without asking the instrument."""
        with self._lock:
            gen, open_ = self.link.generation, self.link.is_open
            outputs = tuple(self._output_view(o, gen, open_) for o in self._outputs.values())
            controller = self._controller
            return EngineStatus(
                instrument=self.instrument_id, incarnation=self.incarnation, epoch=self._epoch,
                latched=self._latched or self._rearm_unwritten, stop_revision=self._stop_rev,
                pending_stops=self._pending_stops,
                controller=controller,
                controller_name=None if controller is None else self._sessions[controller].name,
                outputs=outputs, link_open=open_, link_generation=gen, identity=self.link.identity,
                error=error if error is not None else "; ".join(e for e in (self._error, self._record_failed) if e)
                or None, last_stop=self._last_stop,
                blocked=self._blocked, controller_pid=0 if controller is None else self._sessions[controller].pid,
                seq=next(self._view_seq))

    def _output_view(self, o: _Output, gen: int, open_: bool) -> OutputView:
        fresh = o.state is not None and open_ and o.evidence_gen == gen
        uncertain = o.on_pending or o.uncertain_since is not None
        doubted = uncertain or o.contradicted
        state = "unknown" if not fresh or (doubted and o.state is False) else ("on" if o.state else "off")
        who = None if o.responsible is None else self._sessions.get(o.responsible)
        # while a setting write may change them (on its way, being verified, or in doubt), nothing read before is
        # shown: a decision on it would be about settings that are about to be others
        r = {} if o.settings_doubt() else o.readings
        return OutputView(o.channel, state, o.reportable, o.settable, o.last_command,
                          None if o.responsible is None else o.responsible if who is None else who.name, o.needs_off,
                          uncertain, o.evidence_at, r.get("v_set"),
                          r.get("i_set"), r.get("v_meas"), r.get("i_meas"), r.get("p_meas"), r.get("mode"),
                          r.get("level"), o.responsible, 0 if who is None else who.pid, o.contradicted,
                          o.off_gen, self._on_checkable(o))

    def _on_checkable(self, o: _Output) -> bool:
        """Can the settings an ON is decided on be read back right before it (`_as_decided`)?"""
        p = self.profile
        if o.channel == LOAD_INPUT:
            mode = o.readings.get("mode")      # (not known: whichever it is in)
            modes = [mode] if mode is not None else list(p.modes)
            return p.setpoint_query("set_mode") is not None and all(
                p.setpoint_query(p.level_command(m)) is not None for m in modes)
        return all(p.setpoint_query(name, o.channel) is not None for name in ("set_voltage", "set_current"))

    def add_listener(self, fn: Callable[[EngineStatus], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(fn)

        def remove() -> None:
            with self._lock:
                if fn in self._listeners:
                    self._listeners.remove(fn)
        return remove

    def _publish(self) -> None:
        """Outside the engine lock: listeners may take the service's locks."""
        status = self.view()
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(status)
            except Exception:  # noqa: BLE001 - a listener never stops the engine
                log.exception("output listener failed")

    # ---- admission (under the lock, on the caller's thread) ---------------------------------------
    def _session(self, session: str) -> _Session:
        s = self._sessions.get(session)
        if s is None or not s.alive:
            raise DsoError(f"{self.instrument_id}: no open session {session!r}")
        return s

    def _who(self, session: str) -> str:
        s = self._sessions.get(session)
        if s is None:
            return session              # (a program that has ended and gone)
        return f"{s.name} (PID {s.pid})" if s.pid else s.name

    def _invalidate(self, why: str) -> None:
        self._epoch += 1
        self._last_change = why
        self._invalidated_real = time.perf_counter()

    def _disrupt(self, why: str) -> None:
        self._disruptions += 1
        self._disruption_why = why

    def _revoke(self, why: str) -> None:
        self._disrupt(why)
        if self._controller is not None:
            self._sessions[self._controller].ended_why = why
            log.info("%s: %s; %s no longer controls it", self.instrument_id, why, self._who(self._controller))
            self._controller = None

    # ---- the ledger: who answers for each output, and what OFF is owed (under the lock) ------------------------
    def _owe_off(self, o: _Output, exempt: str | None, *, arrived: bool = False) -> None:
        """Under the lock: an OFF of `o` is owed from now on. `exempt`: the program (a session id) whose own OFF it
        is: a barrier for the others only, until it is confirmed; None: for everybody. Over an OFF still owed to
        somebody else it binds both. A program that demands an OFF of an output nobody answers for (one left on on
        purpose, or switched on at the instrument) answers for it until it is confirmed: else nobody would send it
        again. Each demand is a new generation: a person's word that it is off is about the one they looked at.
        `arrived`: the instrument has had that OFF, and it did not work or did not last; otherwise it is one that has to
        reach it yet (`_undelivered_locked`)."""
        if exempt is not None and o.activation is None:
            self._activate(o, exempt)
        if o.off is not None and o.off.exempt != exempt:
            exempt = None
        o.off_gen += 1
        o.off = _OffDemand(o.off_gen, exempt)
        o.off_link, o.off_arrived = 0, arrived

    def _undelivered_locked(self) -> list[_Output]:
        """Under the lock: the outputs whose OFF is owed and never reached the instrument, as far as anybody knows. It
        goes out by itself as soon as that can be reached (`_after_job`), whoever asked for it and whoever is there."""
        return [o for o in self._outputs.values() if o.needs_off and not o.off_arrived]

    def has_undelivered(self) -> bool:
        """Is there an OFF the instrument has not had yet, and is still to have? Then the engine has something to do."""
        with self._lock:
            return bool(self._undelivered_locked()) and not self._stranger

    def _activate(self, o: _Output, session: str) -> _Activation:
        """Under the lock: `session` answers for `o` from now on, for a new ON of it."""
        o.gens += 1
        o.activation = _Activation(o.gens, session)
        return o.activation

    def _discharge_locked(self, o: _Output) -> None:
        """Under the lock: `o` is confirmed off with nothing on its way (or a person said so): no OFF is owed, and
        nobody answers for it. Whoever ended and answers for nothing else is forgotten at the next record
        (`_reap_sessions_locked`). If it reads ON again soon, that is taken back (`_came_back_locked`)."""
        if o.off is not None:
            o.last_off = _LastOff(self._clock(), o.activation)
        o.off = None
        o.activation = None

    def _back_on_locked(self) -> bool:
        """(executor, under the lock) Did the last look find an output on again right after its OFF was confirmed? Then
        that OFF is owed, and goes out again; also if a program has asked for its own since, which binds only the
        others. What counts is when it was heard to be on, not how long the look took after that. Returns whether there
        was one: that has to go on record."""
        back = [o for o in self._outputs.values() if o.channel in self._reads_on and o.last_off is not None
                and (o.off is None or o.off.exempt is not None)
                and self._reads_on[o.channel] - o.last_off.at < _OFF_HOLDS_S]
        for o in back:
            self._came_back_locked(o)
        return bool(back)

    def _may_come_back(self, o: _Output) -> bool:
        """Was its OFF confirmed so short a time ago that it is not known to hold yet?"""
        return o.last_off is not None and self._clock() - o.last_off.at < _OFF_HOLDS_S

    def _came_back_locked(self, o: _Output) -> None:
        """Under the lock: `o` reads ON, soon after its OFF was confirmed, and nobody switched it on: that OFF did not
        work. Whoever answered for it does again, for that very ON, and its OFF is owed to everybody, also by the
        program that asked for it: it was told that the output is off."""
        was, o.last_off = o.last_off, None
        if o.activation is None and was is not None and was.activation is not None \
                and was.activation.owner in self._sessions:
            o.activation = was.activation
        self._owe_off(o, None, arrived=o.off is None or o.off_arrived)
        self._send_again_locked(o)

    def _send_again_locked(self, o: _Output) -> str:
        """(executor, under the lock) `o` reads ON again after an OFF of it seemed done: that OFF, which is owed, goes
        out again by itself as soon as the job running now is done. Not without end, whatever asks for it: one that
        keeps coming back stays owed, for somebody to look at. Returns what to say of it."""
        if not o.again:
            now = self._clock()
            o.sent_again = tuple(t for t in o.sent_again if now - t < _AGAIN_WITHIN_S)
            if len(o.sent_again) < _AGAIN_AT_MOST:
                o.sent_again, o.again = (*o.sent_again, now), True
                job = _Job(OFF, "again", lambda _j: self._run_off_again(o.channel), None, None)
                self._queue.put((job.priority, next(self._seq), job))
        said = "OFF is sent again" if o.again else ("it keeps coming back on, so OFF is not sent again by itself: look "
                                                    "at it")
        log.warning("%s %s: it reads ON again right after its OFF was confirmed: %s", self.instrument_id, o.channel,
                    said)
        return said

    def _reap_sessions_locked(self) -> None:
        """Under the lock, the one place ended programs are forgotten: once one answers for no output, and no job
        of it is running (what that job sent is decided when it ends). The programs from before a restart with
        them: once nothing of theirs is left, changes are allowed again."""
        running = self._job.session if self._job is not None else None
        answering = {o.responsible for o in self._outputs.values()}
        for sid in [sid for sid, s in self._sessions.items()
                    if s.state == "ended" and sid != running and sid not in answering]:
            del self._sessions[sid]
            if sid == "previous-service":
                self._blocked = None    # whatever resolved it: the recovery, a Safe State, an OFF

    def _owed_to_now(self, o: _Output) -> str | None:
        """(executor) The program the job running now switches `o` off for (`_owe_off`'s `exempt`), if it is one's own.
        An OFF that is only delivered late is still whose it was."""
        job = self._job
        if job is not None and job.kind == "undelivered":
            return None if o.off is None else o.off.exempt
        own = job is not None and job.kind in ("apply", "finish_preserve", "preserve_cleanup")
        return job.session if own else None

    def _barrier(self, session: str) -> _Output | None:
        """Under the lock: an output whose OFF somebody else demanded and that is not confirmed off."""
        for o in self._outputs.values():
            if o.off is not None and o.off.exempt != session:
                return o
        return None

    def _admit(self, session: str, auth: Auth | None, *, renew: bool = False) -> None:
        """May `session` change the instrument now, on what it decided at `auth`? Grants control if free."""
        self._gate_locked(session, auth, renew=renew)
        self._session(session).ended_why = None     # (renewed, if it had ended: `_gate_locked`)
        self._controller = session

    def _gate_locked(self, session: str, auth: Auth | None, *, renew: bool = False, sending: bool = False) -> None:
        """Under the lock, the one rule for whether `session` may change the instrument now, on what it decided at
        `auth`: when it asks (`_admit`, which then grants control if it is free) and again right before each write
        that is not an OFF (`sending`: it must control it already). What was admitted before an OFF was owed, a
        Safe State, a failed record, ... is refused at its write all the same. Raises why not."""
        s = self._session(session)
        if self._pending_stops:
            raise SafeStateLatched(f"{self.instrument_id}: a Safe State is under way", revision=self._stop_rev)
        if self._latched or self._rearm_unwritten:
            by = self._last_stop.by if self._last_stop else "somebody"
            raise SafeStateLatched(f"{self.instrument_id}: {by} did a Safe State; it must be enabled again "
                                   "deliberately before anything is switched on or changed",
                                   revision=self._stop_rev)
        current = auth is not None and auth.session == session and auth.epoch == self._epoch
        if s.ended_why is not None and (sending or not (renew and current)):
            raise ControlEnded(f"{s.ended_why}, which ended this program's control of {self.instrument_id}. "
                               "Open it again to go on.")
        if self._blocked:
            raise ControlDenied(f"{self.instrument_id}: {self._blocked}")
        if self._stopping is not None:
            raise ControlDenied(f"{self.instrument_id}: {self._stopping}")
        if self._record_failed is not None:
            raise ControlDenied(f"{self.instrument_id}: {self._record_failed}")
        o = self._barrier(session)
        if o is not None:
            how = ("only a person can tell: once you have looked, confirm it is off (Confirm OFF in the panel, "
                   f"metrideck psu confirm-off --ch {o.channel}, or acknowledge_off(\"{o.channel}\"))"
                   if not o.reportable or o.contradicted else "switch it off first")
            raise ControlDenied(f"{self.instrument_id}: OFF was sent to {o.channel} and is not confirmed: {how}")
        if self._controller not in (None, session):
            raise ControlDenied(f"{self.instrument_id} is controlled by {self._who(self._controller)}. Until that "
                                "program closes it, others can read it and switch it off, but not change it.")
        if self._controller is None:
            if sending:
                raise ControlDenied(f"{self.instrument_id}: this program no longer controls it")
            for o in self._outputs.values():
                if o.responsible not in (None, session) and o.answered():
                    raise ControlDenied(f"{self.instrument_id}: {self._who(o.responsible)} still answers for "
                                        f"{o.channel}, which may be on")
        if not current:
            raise StaleDecision(f"{self.instrument_id} changed since this was decided ({self._last_change}): "
                                "look again")

    def _submit(self, job: _Job) -> _Outcome:
        if self._closed:
            raise DsoError(f"{self.instrument_id}: closed")
        job.future.engines = (self._thread, self._writer)
        self._queue.put((job.priority, next(self._seq), job))
        return job.future

    def _known(self, session: str, op_id: str | None, signature: tuple,
               decided_at: float | None) -> tuple[Future | None, Exception | None]:
        """Under the lock, what a request's id says of it. The same request again (a resend after a lost reply): its
        first result. Or why it is not done: its id was used for another request, or its result is no longer kept (a
        late copy of an ON must not switch anything on again), or it was decided so long ago that its id would not be
        known any more. None of these: it is a new one."""
        if op_id is None:
            return None, None
        s = self._session(session)
        if op_id in s.results:
            first, old = s.results[op_id]
            if first == signature:
                return self._replay(old), None
            return None, DsoError(f"{self.instrument_id}: operation id {op_id!r} was already used for another request")
        if op_id in s.used:
            return None, DsoError(f"{self.instrument_id}: operation id {op_id!r} was used before, and its result is no "
                                  "longer kept: a request is not done twice")
        if decided_at is not None and decided_at <= s.forgotten:
            return None, DsoError(f"{self.instrument_id}: operation id {op_id!r} is too old: the ids of that time are no "
                                  "longer kept, so this may have been done already, and a request is not done twice")
        return None, None

    @staticmethod
    def _replay(old: Future) -> Future:
        """A request's first outcome, given again: marked as a duplicate, so that it is not taken for news."""
        if not old.done():
            return old
        dup: Future = Future()
        exc = old.exception()
        if exc is not None:
            dup.set_exception(exc)
        else:
            dup.set_result(replace(old.result(), duplicate=True))
        return dup

    def _remember(self, session: str, op_id: str | None, signature: tuple, future: Future,
                  decided_at: float | None = None) -> None:
        """`decided_at`: None if nobody says (then it was before now)."""
        s = self._sessions[session]
        if op_id is None or op_id in s.results:
            return                      # (an OFF with another request's id: that one keeps it)
        s.used.pop(op_id, None)         # (an OFF with an old id: that is the newest now)
        now = time.perf_counter()
        s.used[op_id] = now if decided_at is None else min(now, decided_at)
        while len(s.used) > _IDS_KEPT:
            s.forgotten = max(s.forgotten, s.used.pop(next(iter(s.used))))
        results = s.results
        results[op_id] = (signature, future)
        while len(results) > _RESULTS_KEPT:
            results.popitem(last=False)

    # ---- operations ---------------------------------------------------------------------------------
    def submit_status(self, session: str, *, measure: bool = True, raise_errors: bool = False) -> Future:
        with self._lock:
            self._session(session)
        job = _Job(NORMAL, "status", lambda j: self._run_status(j, measure, raise_errors), None, session,
                   readonly=True)
        return self._submit(job)

    def in_callback(self) -> bool:
        """On one of the engine's own threads: a listener. Whatever waits for a job there waits for itself
        (`_Outcome`)."""
        return threading.current_thread() in (self._thread, self._writer)

    def _may_wait(self) -> None:
        """Before something that is not an OFF is asked for and waited for: not from a listener."""
        if self.in_callback():
            raise WaitsForItself(f"{self.instrument_id}: asked for inside the engine's own callback, which has to "
                                 "return first: nothing was done. Ask from another thread")

    def _change_from_here(self, kw: dict[str, Any], *settings: str) -> dict[str, Any]:
        """A change that is asked for and waited for, as it may be asked for here. In a listener: an OFF only, and
        alone. It goes out once the listener has returned; nobody would hear what became of its settings."""
        if not self.in_callback():
            return kw
        if kw.get("on") is not False:
            self._may_wait()
        return {k: v for k, v in kw.items() if k not in settings}

    def status(self, session: str, *, measure: bool = True, raise_errors: bool = False,
               timeout: float | None = 60.0) -> EngineStatus:
        self._may_wait()
        return self.submit_status(session, measure=measure, raise_errors=raise_errors).result(timeout)

    def submit_query(self, session: str, cmd: str) -> Future:
        """One of the profile's own read-only queries, as raw SCPI: its reply as text."""
        canon = self.profile.canonical_query(cmd)
        if canon is None:
            raise DsoError(f"{cmd!r} is not one of {self.profile.name}'s own queries: a protected supply or load "
                           "takes no other raw SCPI")
        with self._lock:
            self._session(session)

        def run(job: _Job) -> str:
            try:
                self._checkpoint(job)
            except _GiveWay:
                raise Interrupted(f"{self.instrument_id}: a Safe State came first") from None
            self._ensure_link()
            return self.link.query(canon)
        return self._submit(_Job(NORMAL, "query", run, None, session, readonly=True))

    def query(self, session: str, cmd: str, *, timeout: float | None = 60.0) -> str:
        self._may_wait()
        return self.submit_query(session, cmd).result(timeout)

    def submit_apply(self, session: str, auth: Auth | None, channel: str, *, volts: float | None = None,
                     amps: float | None = None, on: bool | None = None, op_id: str | None = None,
                     renew: bool = False, deadline: float | None = None, expect_volts: float | None = None,
                     expect_amps: float | None = None, decided_at: float | None = None) -> Future:
        """Change a supply output's settings and switch it, in an order that is safe while it is live. With
        `on=False` the OFF goes ahead whatever becomes of the settings (refused ones are raised afterwards).
        `deadline` (`time.perf_counter()`): after it, nothing but the OFF goes out for it. `expect_volts`,
        `expect_amps`: the settings an ON was decided on (what a person saw): it goes out only if the output has
        them right before it is switched on (`StaleDecision` otherwise, and nothing is switched). `decided_at`
        (`time.perf_counter()`): when it was asked for, so that a copy of it is not done again however late it comes
        (`_known`)."""
        if self.profile.kind != "supply":
            raise DsoError(f"{self.profile.name} is not a power supply")
        ch = str(channel).strip()
        if ch not in self._outputs:
            raise ValueError(f"unknown channel {ch!r} for {self.profile.name} (valid: {', '.join(self._outputs)})")
        refused: Exception | None = None
        v = a = None
        try:
            if (volts is not None or amps is not None) and ch not in self.profile.settable:
                raise ValueError(f"{ch} of {self.profile.name} can be switched, but not set")
            v = None if volts is None else _finite(f"{ch} voltage", volts, self.profile.limit(ch, "v_max"), "V")
            a = None if amps is None else _finite(f"{ch} current", amps, self.profile.limit(ch, "i_max"), "A")
        except ValueError as exc:
            if on is not False:
                raise
            refused, v, a = exc, None, None
        expect = {} if not on else self._expectations(ch, (("set_voltage", expect_volts),
                                                           ("set_current", expect_amps)))
        signature = ("apply", ch, volts, amps, on, expect_volts, expect_amps)
        return self._submit_change(session, auth, ch, on, v is not None or a is not None, refused, op_id, renew,
                                   signature, lambda j, go: self._run_apply(j, ch, v if go else None,
                                                                            a if go else None, on, expect), deadline,
                                   decided_at)

    @staticmethod
    def _expectations(ch: str, given: Iterable[tuple[str, float | None]]) -> dict[str, float]:
        """The settings an ON was decided on, checked as numbers (`ValueError`, before anything is done)."""
        return {name: _finite(f"the {name.removeprefix('set_')} {ch} was decided on", value, math.inf, "")
                for name, value in given if value is not None}

    def apply(self, session: str, auth: Auth | None, channel: str, *, timeout: float | None = 120.0,
              **kw: Any) -> ApplyResult:
        kw = self._change_from_here(kw, "volts", "amps")
        return self._wait(self.submit_apply(session, auth, channel, **kw), timeout, off=kw.get("on") is False)

    def submit_apply_load(self, session: str, auth: Auth | None, *, mode: str | None = None,
                          level: float | None = None, on: bool | None = None, expected_mode: str | None = None,
                          op_id: str | None = None, renew: bool = False, deadline: float | None = None,
                          expect_level: float | None = None, decided_at: float | None = None) -> Future:
        """Change a load's mode and level and switch its input, in an order that is safe while it is live.
        `expected_mode` with `expect_level`: what an ON was decided on (see `submit_apply`, also for `decided_at`)."""
        if self.profile.kind != "load":
            raise DsoError(f"{self.profile.name} is not an electronic load")
        refused: Exception | None = None
        canon = expected = None
        try:
            for key, value in (("mode", mode), ("expected_mode", expected_mode)):
                if value is not None and not isinstance(value, str):
                    raise ValueError(f"{key} must be a name, not {value!r}")
            canon = None if mode is None else self.profile.known_mode(mode)
            expected = None if expected_mode is None else self.profile.known_mode(expected_mode)
            if level is not None and canon is not None:
                _finite(f"{canon} level", level, self.profile.limit(canon, "max"), "")
            elif level is not None and (isinstance(level, bool) or not isinstance(level, (int, float))):
                raise ValueError(f"level must be a number, not {level!r}")
        except ValueError as exc:
            if on is not False:
                raise
            refused = exc
        settings = (mode is not None or level is not None) and refused is None
        expect_lv = None
        if on and expect_level is not None:
            expect_lv = self._expectations(LOAD_INPUT, (("level", expect_level),))["level"]
        signature = ("apply_load", mode, level, on, expected_mode, expect_level)

        def run(j: _Job, go: bool) -> ApplyResult:
            return self._run_apply_load(j, canon if go else None, level if go else None, on, expected, expect_lv)
        return self._submit_change(session, auth, LOAD_INPUT, on, settings, refused, op_id, renew, signature, run,
                                   deadline, decided_at)

    def apply_load(self, session: str, auth: Auth | None, *, timeout: float | None = 120.0,
                   **kw: Any) -> ApplyResult:
        kw = self._change_from_here(kw, "mode", "level")
        return self._wait(self.submit_apply_load(session, auth, **kw), timeout, off=kw.get("on") is False)

    def _submit_change(self, session: str, auth: Auth | None, ch: str, on: bool | None, settings: bool,
                       refused: Exception | None, op_id: str | None, renew: bool, signature: tuple,
                       run: Callable[[_Job, bool], ApplyResult], deadline: float | None = None,
                       decided_at: float | None = None) -> Future:
        """Admit one change. An OFF is admitted for anybody, at once, and is not held up by its settings: if
        those are refused (invalid, its id was used before, or this session may not change the instrument), the OFF
        still goes out and the refusal is raised once it is done. That it was asked for is on record before it goes
        out (or a moment later: `_first_on_record`)."""
        with (self._after_handoff() if on is False else contextlib.nullcontext()), self._lock:
            dup, not_again = self._known(session, op_id, signature, decided_at)
            if dup is not None:
                return dup
            if not_again is not None and on is not False:
                raise not_again
            if not_again is not None and settings:
                refused = refused or not_again      # (an OFF goes out whatever its id; its settings do not)
            s = self._session(session)
            block = None
            if on is False:
                if settings and refused is None:
                    try:
                        self._admit(session, auth, renew=renew)
                    except NotInControl as exc:
                        refused = exc
                go = settings and refused is None
                what = "the input" if ch == LOAD_INPUT else ch
                why = f"{s.name} switched {what} off"
                before = self._epoch
                self._invalidate(why)
                moved: tuple[int, int] | None = (before, self._epoch)
                self._owe_off(self._outputs[ch], session)   # from now on: an OFF that never gets out is still owed
                if self._controller != session:
                    self._revoke(why)
                elif self._snapshot is not None and self._snapshot.session == session:
                    block = self._snapshot
                    block.switched_off[ch] = self._outputs[ch].activation.gen
                job_auth = Auth(session, self._epoch) if go else None
                priority = OFF
            else:
                self._admit(session, auth, renew=renew)
                go, job_auth, priority, moved = True, Auth(session, self._epoch), NORMAL, None
            job = _Job(priority, "apply", lambda j: run(j, go), None, session, job_auth, moved=moved,
                       deadline=deadline, block=block, recorded=threading.Event() if on is False else None)
            future = self._submit(job)
            if refused is not None:
                future = self._then_raise(future, refused)
            self._remember(session, op_id, signature, future, decided_at)
        if on is False:
            self._first_on_record(job)
        self._publish()
        return future

    def _first_on_record(self, job: _Job) -> None:
        """(on the caller's thread) An OFF or a Safe State has been admitted: that it was asked for is written down
        now, and the executor waits for that before it does it: a service that dies with it on its way knows of it when
        it is back. It waits a moment at most (`_RECORD_FIRST_S`): switching off is not held up by a slow disk, nor by
        one that fails."""
        assert job.recorded is not None
        try:
            self._record_quietly()
        finally:
            job.recorded.set()

    @staticmethod
    def _then_raise(future: _Outcome, refused: Exception) -> Future:
        """The OFF's own outcome first (a failed OFF matters more); else the refusal of the settings."""
        out = _Settled(future.job, refused)
        out.engines = future.engines

        def done(f: Future) -> None:
            exc = f.exception()
            out.set_exception(exc if exc is not None else OutputEngine._refusal(refused, f.result()))
        future.add_done_callback(done)
        return out

    @staticmethod
    def _refusal(refused: Exception, result: Any) -> Exception:
        """The refusal of an OFF's settings, once the OFF is done, saying what is known of that OFF."""
        err = type(refused)(f"{refused} ({off_outcome(getattr(result, 'output', None))}; nothing else was changed)")
        err.__cause__ = refused
        return err

    def _wait(self, future: Future, timeout: float | None, *, off: bool = False) -> Any:
        """A change not done within `timeout` is taken back if it has not started; once it has, it is not
        known whether it took effect, and it stops at its next step. An `off` is never taken back: it goes out,
        however long that takes (but what was to follow it is not done). One that was decided before its caller
        stopped waiting (`_commit`) is what it says: its caller is told, as if it had waited."""
        if off and self.in_callback() and not future.done():
            raise WaitsForItself(f"{self.instrument_id}: asked for inside the engine's own callback: the OFF goes out "
                                 "once that has returned, and nothing else asked for with it is done")
        try:
            return future.result(timeout)
        except (TimeoutError, FutureTimeout):
            job = getattr(future, "job", None)
            sent = False
            if job is not None:
                decided = self._give_up(job)
                if decided is not _UNSENT:
                    refused = getattr(future, "refused", None)
                    if refused is not None:
                        raise self._refusal(refused, decided) from refused
                    return decided
                with self._lock:
                    sent = job.sent             # from now on nothing more goes out for it
            if off:
                rest = ("a setting already sent with it may take effect, and nothing more is" if sent else
                        "nothing else asked for with it is done")
                raise UncertainExecution(f"{self.instrument_id}: not done within {timeout:g} s; the OFF is still on "
                                         f"its way, and goes out ({rest})") from None
            if future.cancel():
                raise TimeoutError(f"{self.instrument_id}: not done within {timeout:g} s; nothing was sent") from None
            raise UncertainExecution(f"{self.instrument_id}: not done within {timeout:g} s; what was already sent "
                                     "may take effect, and nothing more is") from None

    def request_safe_state(self, session: str, *, request_id: str | None = None) -> Future:
        """Admit a Safe State now (any session may, also one that has just ended: its urgent connection may be
        all that is left of it) and return its future: `StopResult`. The same one again (by its id, also after its
        session ended) gets the first one's; an id that another kind of request has used does not hold it up."""
        with self._after_handoff(), self._lock:
            s = self._sessions.get(session)
            alive = s is not None and s.alive
            old = None if request_id is None else self._stop_requests.get((session, request_id))
            if old is not None:
                return self._replay(old)
            why = f"{s.name if s is not None else session} asked for a Safe State"
            future = self._admit_stop(session if alive else None, why, request_id, recorded=threading.Event())
            if request_id is not None:
                self._stop_requests[(session, request_id)] = future
                while len(self._stop_requests) > _STOPS_KEPT:
                    self._stop_requests.popitem(last=False)
        self._first_on_record(future.job)
        self._publish()
        return future

    def _admit_stop(self, session: str | None, why: str, request_id: str | None, *,
                    recorded: threading.Event | None = None) -> _Outcome:
        """Under the lock: a Safe State goes ahead of everything, and nothing decided before it may follow it."""
        self._pending_stops += 1
        self._invalidate(why)
        self._revoke(why)               # (counts as a disruption even with nobody in control)
        job = _Job(URGENT, "safe_state", lambda j: self._run_safe_state(j, why, request_id), None, session,
                   recorded=recorded)
        if session is not None:
            self._remember(session, request_id, ("safe_state",), job.future)
        return self._submit(job)

    def _latch_record_locked(self) -> dict | None:
        """Under the lock: what a restarted service must know about Safe State (None: nothing is latched)."""
        if self._pending_stops:
            by = self._last_change.removesuffix(" asked for a Safe State")
            return {"revision": self._stop_rev + self._pending_stops, "pending": True, "by": by, "at": time.time()}
        if self._latched:
            stop = self._last_stop
            return {"revision": self._stop_rev, "pending": False, "by": stop.by if stop else "somebody",
                    "at": stop.at if stop else time.time()}
        return {"revision": self._stop_rev, "pending": False, "latched": False} if self._stop_rev else None

    def _record_quietly(self) -> str | None:
        """`_sync_obligations`, for a caller that goes on anyway (switching off is not refused for want of a record):
        the failure, or None."""
        try:
            self._on_record() if threading.current_thread() is self._thread else self._sync_obligations()
        except Exception as exc:  # noqa: BLE001 - kept in `_record_failed` (and logged), and said in the view
            return self._record_failed or str(exc)
        return None

    def safe_state(self, session: str, *, request_id: str | None = None,
                   timeout: float | None = 120.0) -> StopResult:
        return self.request_safe_state(session, request_id=request_id).result(timeout)

    def acknowledge_off(self, session: str, channel: str, *, generation: int | None = None,
                        expected_incarnation: str | None = None, timeout: float | None = 60.0,
                        deadline: float | None = None) -> None:
        """A person's word that an output is off, after OFF was sent to it, where only a person can tell: it
        cannot report itself, or its report contradicted an ON. Its state stays unknown until it is read again;
        what changes is that nobody answers for it any more. `generation`: of the OFF the person looked at
        (`OutputView.off_generation`); refused if another OFF has been demanded since, or if it was seen on another
        engine (`expected_incarnation`)."""
        self._may_wait()
        if expected_incarnation is not None and expected_incarnation != self.incarnation:
            raise StaleDecision(f"{self.instrument_id}: the service was restarted since you looked: look again")
        ch = str(channel).strip()
        if ch not in self._outputs:
            raise ValueError(f"unknown channel {ch!r} for {self.profile.name}")
        if self._outputs[ch].reportable and not self._outputs[ch].contradicted:
            raise DsoError(f"{self.instrument_id} {ch} reports its own state: there is nothing to acknowledge")
        with self._lock:
            self._session(session)
            who = self._who(session)

        def run(job: _Job) -> None:
            with self._lock:
                o = self._outputs[ch]
                if deadline is not None and time.perf_counter() >= deadline:
                    raise ScopeTimeout(f"{self.instrument_id} {ch}: its time ran out before it was confirmed: "
                                       "nothing was changed")
                if generation is not None and generation != o.off_gen:
                    raise StaleDecision(f"{self.instrument_id} {ch}: another OFF was asked for since you looked "
                                        f"({self._last_change}): look at it again")
                if o.last_command is not False or o.uncertain_since is not None or o.on_sent_at is not None:
                    raise DsoError(f"{self.instrument_id} {ch}: OFF has not been sent since an ON to it could last "
                                   "have taken effect: switch it off first")
                self._discharge_locked(o)
                o.contradicted = False
            log.info("%s %s: %s confirmed it is off (it cannot report itself)", self.instrument_id, ch, who)
        self._submit(_Job(OFF, "acknowledge", run, None, session)).result(timeout)
        self._publish()

    def rearm(self, session: str, revision: int, *, deadline: float | None = None) -> Auth:
        """Enable the instrument again after the Safe State `revision`, which the caller has seen. Decided first
        (a Safe State after that comes after it), then written down, with no other write in between; until it is
        written it still shows latched and admits nothing. If it cannot be written it is latched again, as the
        record still says: the record and the memory agree without anything written to repair them. Only once it
        is written does the latch open: what was decided before that (on a view that still said latched) is
        stale, and the authorization returned is issued there. `deadline` (`time.perf_counter()`): if it passed
        while this waited for the record, nothing is changed."""
        with self._persist_lock:
            with self._lock:
                s = self._session(session)
                if deadline is not None and time.perf_counter() >= deadline:
                    raise ScopeTimeout(f"{self.instrument_id}: its time ran out before it could be enabled again: "
                                       "nothing was changed")
                self._rearmable(revision)
                self._latched = False
                self._rearm_unwritten = True
                s.ended_why = None
                self._invalidate(f"{s.name} is enabling it again")
            try:
                self._sync_obligations()
            except Exception as exc:  # noqa: BLE001 - nothing was written: latched, as on record
                with self._lock:
                    self._rearm_unwritten = False
                    if not self._latched:
                        self._latched = True
                        why = f"the rearm by {s.name} could not be written down"
                        self._invalidate(why)
                        self._revoke(why)
                raise DsoError(f"{self.instrument_id}: could not record that it was enabled again ({exc}), so it "
                               "stays as it is after the Safe State") from exc
            with self._lock:
                self._rearm_unwritten = False
                # it opens now: nothing decided on what was shown until now (latched) follows it. A Safe State
                # admitted meanwhile still comes after it, and latches again.
                self._invalidate(f"{s.name} enabled it again")
                auth = Auth(session, self._epoch)
        self._publish()
        return auth

    def _rearmable(self, revision: int) -> None:
        if self._pending_stops:
            raise SafeStateLatched(f"{self.instrument_id}: a Safe State is still under way", revision=self._stop_rev)
        if revision != self._stop_rev:
            raise StaleDecision(f"{self.instrument_id}: the latest Safe State is {self._stop_rev}, not {revision}: "
                                "look again")

    def end_session(self, session: str, *, clean: bool, timeout: float | None = 120.0) -> list[SafeStateResult]:
        """The session ends. `clean`: on purpose, so what it left on stays on (but a failed OFF is still
        switched off). Otherwise what it answers for is switched off, unless it opted out. Returns once that is
        done and on record. A session ends once: asked again, also while its end is under way, or once it has gone,
        this waits for that end and says what it did."""
        future = self._submit_end(session, clean=clean)
        self._publish()
        return [] if future is None else list(future.result(timeout))    # (its own copy: it is remembered)

    def _submit_end(self, session: str, *, clean: bool) -> Future | None:
        """The end's fence, on the caller's thread: from now on nothing of this session is admitted, sent or told
        (a job of it still running settles as not told: `_commit`), its control and its open block end, and a
        restoration it no longer waits for is abandoned. What it leaves on and what goes off is decided on the
        executor, once the job running now has settled (`_run_end`); the end's future completes once that is done
        and on record. A session that is ending, or has ended: the future of that end (None: there was none)."""
        with self._after_handoff(), self._lock:
            s = self._sessions.get(session)
            if s is None or not s.alive:
                return self._ends.get(session)
            s.state = "ending"
            snap = self._snapshot if self._snapshot is not None and self._snapshot.session == session else None
            if snap is not None:
                self._snapshot = None
            restoring, s.restoring = s.restoring, None
            rsnap = None
            if restoring is not None and restoring[0].outcome is _UNSENT:
                rjob, rsnap = restoring
                rjob.abandoned = True       # not settled yet: it never will be (`_restore`)
            if self._controller == session:
                self._controller = None
                self._invalidate(f"{s.name} ended")
                self._disrupt(f"{s.name} ended")
            future = self._submit(_Job(OFF, "end", lambda j: self._run_end(j, session, clean, snap, rsnap), None,
                                       None))
            self._ends[session] = future
            settled = [sid for sid, f in self._ends.items() if f.done() and sid not in self._sessions]
            for old in settled[:max(0, len(self._ends) - _ENDS_KEPT)]:
                del self._ends[old]
            return future

    def acknowledge_on(self, session: str, on: Iterable[tuple[str, int]]) -> None:
        """The program of `session` has received the answer that these outputs are ON (`ApplyResult.on`,
        `PreserveReport.on`): from now on those ONs are ones it leaves on, at a clean end or with
        `keep_outputs_on`. Whoever receives an answer on a program's behalf says so right then; nothing else
        does. Waits for nothing. `Interrupted`: its session ended first, so they are not left on for it. `ValueError`:
        no answer to this program said so (all of them are refused then)."""
        on = list(on)
        with self._lock:
            s = self._sessions.get(session)
            if s is None or not s.alive:
                raise Interrupted(f"{self.instrument_id}: {', '.join(str(ch) for ch, _gen in on)} was switched on, but "
                                  "this program's session ended before it was told: it is not left on for it")
            for ch, gen in on:
                if type(gen) is not int or (ch, gen) not in s.offered:
                    raise ValueError(f"{self.instrument_id}: this program was not told of an ON {gen!r} of {ch!r}")
            for ch, gen in on:
                s.told[ch] = max(gen, s.told.get(ch, 0))

    def stop_admitting(self, why: str) -> None:
        """The service is stopping: nothing more is switched on or changed (switching off still is)."""
        with self._after_handoff(), self._lock:
            self._stopping = why
            self._invalidate(why)
        self._publish()

    def end_all_sessions(self, *, timeout: float = 30.0) -> list[str]:
        """The service is stopping: every session still open ends abnormally (what it answers for is switched
        off, unless it opted out), and this waits for that, and for every end already under way. Returns what may
        still be on."""
        with self._lock:
            live = [sid for sid, s in self._sessions.items() if s.alive]
            futures = [f for f in self._ends.values() if not f.done()]
        futures += [f for f in (self._submit_end(sid, clean=False) for sid in live) if f is not None]
        deadline = time.monotonic() + timeout
        for f in futures:
            try:
                f.result(max(0.0, deadline - time.monotonic()))
            except Exception:  # noqa: BLE001 - what is left is reported below and stays on record
                log.exception("%s: switching off for a session that was still open failed", self.instrument_id)
        with self._lock:
            return [o.channel for o in self._outputs.values() if o.responsible is not None and o.answered()
                    or o.needs_off]

    def override(self, session: str, *, expected_controller: str, expected_epoch: int,
                 expected_incarnation: str | None = None, timeout: float | None = 120.0,
                 deadline: float | None = None) -> OverrideResult:
        """Take control from exactly `expected_controller`, as seen at `expected_epoch`: what it answers for is
        switched off first, and control is handed over only once all of it is confirmed off. `deadline`
        (`time.perf_counter()`): past it before it is admitted, nothing is changed; past it before control is
        handed over, control is not handed over (what it admitted to switch off in time still goes off)."""
        self._may_wait()
        with self._after_handoff(), self._lock:
            me = self._session(session)
            if deadline is not None and time.perf_counter() >= deadline:
                raise ScopeTimeout(f"{self.instrument_id}: the override's time ran out before it was admitted: "
                                   "nothing was changed")
            if expected_incarnation is not None and expected_incarnation != self.incarnation:
                raise StaleDecision(f"{self.instrument_id}: the service was restarted since you looked: look again")
            if self._controller != expected_controller or self._epoch != expected_epoch:
                raise StaleDecision(f"{self.instrument_id} changed since you looked ({self._last_change}): "
                                    "look again")
            target = self._sessions[expected_controller]
            why = f"{me.name} took over {self.instrument_id}"
            self._invalidate(why)
            self._revoke(why)
            admitted = self._epoch
            mine = [ch for ch, o in self._outputs.items() if o.responsible == expected_controller]
            for ch in mine:
                self._owe_off(self._outputs[ch], None)      # owed now, even if the other ends cleanly meanwhile
            job = _Job(OFF, "override",
                       lambda j: self._run_override(j, session, target.id, mine, why, admitted), None, session,
                       deadline=deadline)
            future = self._submit(job)
        self._publish()
        if deadline is not None:        # counted from now: the wait to be admitted took some of it
            left = max(0.0, deadline - time.perf_counter())
            timeout = left if timeout is None else min(timeout, left)
        try:
            return future.result(timeout)
        except FutureTimeout:
            decided = self._give_up(job)
            if decided is not _UNSENT:
                return decided
            raise UncertainExecution(f"{self.instrument_id}: the override was not done within {timeout:g} s, so "
                                     "control is not handed over; what it switches off still goes off") from None

    def begin_preserve(self, session: str, auth: Auth | None, *, timeout: float | None = 120.0) -> str:
        """Take the snapshot `preserved()` restores. Needs control; blocks do not nest on one instrument."""
        self._may_wait()
        with self._lock:
            if self._snapshot is not None:
                raise DsoError(f"{self.instrument_id}: a preserved() block is already open (by "
                               f"{self._who(self._snapshot.session)}); blocks do not nest")
            self._admit(session, auth)
            job = _Job(NORMAL, "begin_preserve", self._run_begin_preserve, None, session,
                       Auth(session, self._epoch))
            future = self._submit(job)
        try:
            return future.result(timeout)
        except FutureTimeout:
            decided = self._give_up(job)
            if decided is not _UNSENT:
                return decided
            future.cancel()
            raise ScopeTimeout(f"{self.instrument_id}: the settings were not saved within {timeout:g} s; no "
                               "preserved() block was opened") from None

    def finish_preserve(self, session: str, handle: str, *, normal: bool, timeout: float | None = 120.0,
                        deadline: float | None = None) -> PreserveReport:
        """Restore the snapshot: OFF everywhere it matters, every setting back and verified, and only then (after
        a `normal` end) ON again for what was on. A stale snapshot writes nothing."""
        self._may_wait()
        with self._lock:
            snap = self._snapshot
            if snap is None or snap.handle != handle or snap.session != session:
                raise DsoError(f"{self.instrument_id}: no such preserved() block (it ended with its session)")
            self._snapshot = None
            stale = self._stale_why(snap)
            if stale is not None:
                self._owe_block_off(snap)       # in the step that ends the block: nothing can end it in between
            else:
                job = _Job(NORMAL, "finish_preserve", lambda j: self._finish_and_retire(j, snap, normal), None,
                           session, Auth(session, self._epoch), deadline=deadline)
                self._session(session).restoring = (job, snap)
                future = self._submit(job)
        if stale is not None:
            off = self._wait(self._submit_preserve_cleanup(snap), timeout, off=True)
            return PreserveReport(errors=(f"the settings were not restored: {stale}", *off))
        if deadline is not None:        # counted from now: the wait for the engine above took some of it
            left = max(0.0, deadline - time.perf_counter())
            timeout = left if timeout is None else min(timeout, left)
        try:
            return future.result(timeout)
        except FutureTimeout:
            decided = self._give_up(job)
            if decided is not _UNSENT:
                return decided                  # it had finished: what it did is what it says
            if future.cancel():
                self._retire_restoration(job, owing=snap)   # it never ran: nothing of it can be switched back on
                self._submit_preserve_cleanup(snap)
                raise ScopeTimeout(f"{self.instrument_id}: nothing was restored within {timeout:g} s, and nothing "
                                   "will be; what the block switched on is switched off") from None
            raise UncertainExecution(f"{self.instrument_id}: restoring was not done within {timeout:g} s; it stops at "
                                     "its next step, nothing is switched back on, and what the block switched on is "
                                     "switched off") from None

    def _retire_restoration(self, job: _Job, *, owing: _Snapshot | None = None) -> None:
        """A restoration ended (whichever way: done, with nothing to do, refused, cut short, never run): its
        session's end no longer switches off what it might have switched back on. `owing`: its block restores
        nothing, so what it switched on is owed off, in the same step (nothing can end the session in between)."""
        with self._lock:
            s = self._sessions.get(job.session) if job.session is not None else None
            if s is not None and s.restoring is not None and s.restoring[0] is job:
                s.restoring = None
            if owing is not None:
                self._owe_block_off(owing)

    def _give_up(self, job: _Job) -> Any:
        """Its caller stops waiting: from now on the job decides nothing. What it had decided, if it had."""
        with self._after_handoff(), self._lock:
            job.abandoned = True
            return job.outcome

    def _block_switched_on(self, snap: _Snapshot) -> dict[str, int]:
        """Under the lock: what the block switched on, and what it switched off (and maybe on again): each with the
        activation it is about. Not whatever its program switched on since."""
        return {**snap.switched_off, **snap.energised}

    @staticmethod
    def _still_answers(o: _Output, session: str, gen: Any) -> bool:
        """Under the lock: does `session` still answer for `o`, for the activation `gen` (`_ANY`: for any)?"""
        a = o.activation
        return a is not None and a.owner == session and (gen is _ANY or a.gen == gen)

    def _owe_block_off(self, snap: _Snapshot) -> None:
        """Under the lock: what a block that restores nothing switched on is owed off from now on, whatever ends
        meanwhile (its session, cleanly or not): that very ON, not a later one of its program."""
        for ch, gen in self._block_switched_on(snap).items():
            o = self._outputs[ch]
            if self._still_answers(o, snap.session, gen) and not o.needs_off:
                self._owe_off(o, snap.session)

    def _submit_preserve_cleanup(self, snap: _Snapshot) -> Future:
        """A block that restores nothing (stale, or given up on) still switches off what it switched on. Owed
        (`_owe_block_off`) in the step that ended the block, and again here for the paths that end it here."""
        with self._lock:
            self._owe_block_off(snap)
        self._record_quietly()
        return self._submit(_Job(OFF, "preserve_cleanup", lambda j: self._run_preserve_cleanup(snap), None,
                                 snap.session))

    def _stale_why(self, snap: _Snapshot) -> str | None:
        """Under the lock: why this snapshot may not restore anything any more."""
        if self._pending_stops or self._latched or self._stop_rev != snap.stop_rev:
            return "a Safe State was done meanwhile"
        if self._controller != snap.session:
            ended = self._sessions[snap.session].ended_why if snap.session in self._sessions else None
            return ended or "this program no longer controls the instrument"
        if self._disruptions != snap.disruptions:
            return self._disruption_why
        return None

    def close(self, timeout: float = 10.0) -> bool:
        """Stop the executor (after what it is doing) and close the link. Outputs stay as they are. True once
        the executor has stopped and everything is written down (call again to wait longer; from a listener it never
        has)."""
        with self._lock:
            first, self._closed = not self._closed, True
        if first:
            self._queue.put((NORMAL + 1, next(self._seq), None))
        if self.in_callback():
            return False
        until = time.monotonic() + timeout
        for thread in (self._thread, self._writer):
            thread.join(max(0.0, until - time.monotonic()))
        return not self._thread.is_alive() and not self._writer.is_alive()

    # ---- the executor ---------------------------------------------------------------------------------
    def _executor(self) -> None:
        while True:
            try:
                _prio, _seq, job = self._queue.get(timeout=None if self._retry_at is None
                                                   else max(0.0, self._retry_at - time.monotonic()))
            except queue.Empty:                 # nothing else to do, and an OFF that has not arrived yet
                job = _Job(OFF, "undelivered", self._run_undelivered)
            if job is None:
                break
            if not job.future.set_running_or_notify_cancel():
                continue
            late = job.recorded is not None and not job.recorded.wait(_RECORD_FIRST_S)
            with self._lock:
                self._job = job
            result: Any = None
            error: BaseException | None = None
            try:
                result = job.run(job)
            except BaseException as exc:  # noqa: BLE001 - it goes to whoever waits for the job
                error = exc
            finally:
                with self._lock:
                    self._job = None
            self._after_job(job)
            if late:
                log.warning("%s: OFF went out before it was on record that it was asked for: writing that takes long",
                            self.instrument_id)
            # what it changed is written down before anybody is told it is done
            try:
                self._on_record()
            except _StillWriting as exc:        # told once it is; what switches off goes on now
                exc.asked.add_done_callback(lambda f, about=(job, result, error): self._settle(*about, f.exception()))
                self._publish_quietly()
            except Exception as exc:  # noqa: BLE001 - said with the result
                self._settle(job, result, error, exc)
            else:
                self._settle(job, result, error, None)
        self.link.close()
        self._writes.put(None)

    def _settle(self, job: _Job, result: Any, error: BaseException | None, unwritten: BaseException | None) -> None:
        """A job is done, and what it changed is on record (`unwritten`: why it is not): whoever waits for it is told.
        On the executor, or on the thread that writes if that took long."""
        if error is None and unwritten is not None:
            record_error = self._record_failed or str(unwritten)
            if isinstance(result, StopResult):
                result = replace(result, record_error=record_error)
            elif job.kind == "end":
                error = DsoError(f"{self.instrument_id}: {record_error}")
        if error is not None:
            job.future.set_exception(error)
        else:
            job.future.set_result(result)
        self._publish_quietly()

    def _publish_quietly(self) -> None:
        try:
            self._publish()
        except Exception:  # noqa: BLE001 - a view that cannot be made never stops what switches off
            log.exception("%s: the view could not be published", self.instrument_id)

    def _write(self) -> None:
        """(the thread that writes) Write down how it is, whenever the executor asks for it: once for everything that was
        asked for before that write began."""
        asked: list[Future | None] = []
        while None not in asked:                # (the last thing an executor asks for)
            asked = [self._writes.get()]
            while not self._writes.empty():
                asked.append(self._writes.get())
            waiting = [future for future in asked if future is not None]
            if not waiting:
                continue
            self._writing_since = time.monotonic()
            error = None
            try:
                self._sync_obligations()
            except Exception as exc:  # noqa: BLE001 - it goes to whoever asked for it
                error = exc
            self._writing_since = None
            for future in waiting:
                if error is None:
                    future.set_result(None)
                else:
                    future.set_exception(error)

    def _on_record(self) -> None:
        """(executor) `_sync_obligations`, on the thread that writes, and waited for. But not once that has taken
        `_RECORD_FIRST_S` and something that switches off is in the queue: `_StillWriting`. It is still written then."""
        if self._persist_lock.acquire(blocking=False):  # (else something is being written, which may be older than this)
            try:
                with self._lock:
                    if self._is_on_record_locked():
                        self._record_failed = None
                        return
            finally:
                self._persist_lock.release()
        asked: Future = Future()
        self._writes.put(asked)
        while True:
            try:
                error = asked.exception(0.02)
                break
            except FutureTimeout:
                since = self._writing_since
                if since is not None and time.monotonic() - since >= _RECORD_FIRST_S and self._off_waits():
                    raise _StillWriting(asked) from None
        if error is not None:
            raise error

    def _off_waits(self) -> bool:
        """Is something that switches off in the queue?"""
        with self._queue.mutex:
            return bool(self._queue.queue) and self._queue.queue[0][0] <= OFF

    def _after_job(self, job: _Job) -> None:
        """(executor) An OFF that never reached the instrument goes out as soon as it can: right after a job that
        reached it, whatever that was about. If none does, the engine sees by itself whether it can, at longer and
        longer intervals (`_RETRY_S`): also after its own try failed on an instrument that answers, for then the next
        job that reaches it says nothing new. Not while another unit answers in its place: that is left alone."""
        with self._lock:
            owed = {(o.channel, o.off.gen) for o in self._undelivered_locked()}
        if not owed:
            self._retry_at, self._retries, self._stranger, self._tried = None, 0, False, set()
            return
        mine = job.kind == "undelivered"
        if not self.link.is_open:
            self._tried = set()
        else:
            self._stranger = False
            if mine:
                self._tried = owed
            elif not owed <= self._tried:
                self._retries = 0
                self._queue.put((OFF, next(self._seq), _Job(OFF, "undelivered", self._run_undelivered)))
                return
        if self._stranger:
            self._retry_at = None
        elif mine or self._retry_at is None:
            self._retry_at = time.monotonic() + _RETRY_S[min(self._retries, len(_RETRY_S) - 1)]
            self._retries += 1

    def _run_undelivered(self, _job: _Job) -> None:
        """Every OFF that never reached the instrument, if that can be reached now."""
        self._retry_at = None
        with self._lock:
            if not self._undelivered_locked():
                return
        try:
            self._ensure_link()
        except InstrumentMismatch as exc:
            log.warning("%s: an OFF is still owed, and %s: it is not sent there", self.instrument_id, exc)
            self._stranger = True
            return
        except Exception:  # noqa: BLE001 - still out of reach (or not in step yet): later
            return
        with self._lock:
            channels = [o.channel for o in self._undelivered_locked()]
        results = self._as_last_read([self._switch_off_verified(ch) for ch in channels])
        if not self.link.is_open:               # it failed on the way: what was known before is looked at again
            try:
                self._ensure_link()
                self._read_states()
            except Exception:  # noqa: BLE001 - not known then
                pass
        with self._lock:
            self._error = "; ".join(f"{r.channel} may still be ON ({r.detail})" for r in results
                                    if r.outcome == "failed") or None
        log.warning("%s: OFF, which had not reached the instrument, was tried again now that it answers: %s",
                    self.instrument_id, ", ".join(f"{r.channel} {r.outcome}" for r in results))

    def _urgent_waiting(self) -> bool:
        with self._lock:
            return self._pending_stops > 0

    def _checkpoint(self, job: _Job | None) -> None:
        """Between two exchanges: is this job still wanted?"""
        if job is None:
            return
        if job.readonly:
            if self._urgent_waiting():
                raise _GiveWay()
            return
        with self._lock:
            self._checkpoint_locked(job)

    def _checkpoint_locked(self, job: _Job) -> None:
        if job.abandoned:
            raise Interrupted(f"{self.instrument_id}: whoever asked for it stopped waiting")
        if job.auth is not None and job.auth.epoch != self._epoch:
            raise Interrupted(f"{self.instrument_id}: cut short, {self._last_change}")

    def _ensure_link(self) -> None:
        if not self.link.is_open:
            self.link.open()

    def _ask_states(self, ch: str) -> dict[str, bool]:
        """One question: `ch`, and every output the same reply is about. A reply that is not a state drops the link:
        it may belong to another question."""
        query = self.profile.state_query(ch)
        reply = self.link.query(query)
        try:
            return {c: self.profile.parse_state(c, reply) for c, o in self._outputs.items()
                    if o.reportable and self.profile.state_query(c) == query}
        except ProtocolError:
            self.link.drop(f"{query!r} was answered with {reply!r}")
            raise

    def _read_state(self, ch: str, *, sure: bool = False) -> bool:
        """Ask the instrument whether `ch` is on: until two replies in a row agree, unless the first one only says what
        was known already on this link, of every output it is about, and none of them was switched off just now (one
        that came on again would be hidden by a single wrong reply). `sure`: something is about to be decided on it,
        so what was known does not count. One reply that says ON proves nothing if no other follows, but it is enough
        to owe the OFF of what was switched off just now again, on record before anything else is asked. If the next two
        say OFF, nothing is owed any more, and none is sent."""
        self._reads_on = {}

        def ask() -> dict[str, bool]:
            at = self._clock()
            states = self._ask_states(ch)
            for c, on in states.items():
                if on:
                    self._reads_on.setdefault(c, at)
            with self._lock:
                back = self._back_on_locked()
            if back:
                self._record_quietly()
            return states

        def as_known(states: dict[str, bool]) -> bool:
            with self._lock:
                return not sure and all(self._outputs[c].state is on and self._outputs[c].evidence_gen
                                        == self.link.generation and not self._may_come_back(self._outputs[c])
                                        for c, on in states.items())
        states = self.link.agreed(ask, f"whether {ch} is on", enough=as_known)
        self._reads_on = {c: at for c, at in self._reads_on.items() if states[c]}
        now, gen = self._clock(), self.link.generation
        with self._lock:
            self._answered_since_locked()
            for c, on in states.items():
                o = self._outputs[c]
                if o.state is not None and o.state != on:
                    o.unmeasured()              # switched by something else: its measurements were of before
                o.state, o.evidence_gen, o.evidence_at = on, gen, now
                if on:
                    o.contradicted = False      # its report follows it: an OFF it reports later is evidence
                    o.on_seen_at = now
                elif o.uncertain_since is not None and (o.on_seen_at is None or o.on_seen_at < o.uncertain_since):
                    # an ON may have gone out and it was never seen to: this OFF may be a report that lags
                    o.contradicted = True
                # A read alone never ends the doubt about an ON: it may land later, or the report may be late.
                if not on and not o.on_doubt() and o.last_command is not True:
                    self._discharge_locked(o)   # off, and nothing on its way
        return states[ch]

    def _answered_since_locked(self) -> None:
        """Under the lock: the instrument has answered. Every OFF that went out on this link before has reached it."""
        for o in self._outputs.values():
            if o.off_link and o.off_link == self.link.generation:
                o.off_arrived = True

    def _may_send(self, job: _Job, what: str) -> None:
        """Under the lock, right before a write that is not an OFF, with nothing that can block between this and
        the write: is it still wanted (its caller waits, its time has not run out), and still allowed (by the
        same rule that admitted it, `_gate_locked`: nothing changed since it was decided, its program is still in
        control, no OFF somebody else demanded is owed, ...)? Then it goes out. Raises `_NotSent`."""
        if job.abandoned:
            raise _NotSent(f"{self.instrument_id}: {what} was not sent: whoever asked for it stopped waiting")
        if job.deadline is not None and time.perf_counter() >= job.deadline:
            raise _NotSent(f"{self.instrument_id}: {what} was not sent: its time ran out")
        self._allowed_now(job, f"{self.instrument_id}: {what} was not sent")
        job.sent = True

    def _allowed_now(self, job: _Job, refused: str) -> None:
        """Under the lock: `_gate_locked` for a job about to change the instrument. Raises `_NotSent`, starting
        with `refused`."""
        if job.session is None or job.auth is None or job.auth.epoch != self._epoch \
                or self._controller != job.session:
            raise _NotSent(f"{refused}, {self._last_change}")
        try:
            self._gate_locked(job.session, job.auth, sending=True)
        except DsoError as exc:
            raise _NotSent(f"{refused}: {exc}") from None

    def _last_check(self, job: _Job, what: str) -> Callable[[], Callable[[], None]]:
        """`_may_send`, for the link to make after its pacing, immediately before the write
        (`ProtectedLink.write(before=...)`). This is where a write becomes irrevocable: from the check until the
        transport has it, `_handoff` is held, so whatever would stop it is admitted either before the check (and
        it is not sent) or after the write (and comes after it). Returns what the link calls once it is written."""
        def check() -> Callable[[], None]:
            self._handoff.acquire()
            try:
                with self._lock:
                    self._may_send(job, what)
            except BaseException:
                self._handoff.release()
                raise
            return self._handoff.release
        return check

    @contextlib.contextmanager
    def _after_handoff(self):
        """For what stops a write: wait for one already past its last check to be with the transport. A write
        that hangs is not waited for beyond `_HANDOFF_WAIT_S`: it passed its check, so it comes first anyway."""
        got = self._handoff.acquire(timeout=_HANDOFF_WAIT_S)
        if not got:
            log.warning("%s: a write is taking long to go out; what stops it comes after it", self.instrument_id)
        try:
            yield
        finally:
            if got:
                self._handoff.release()

    def _unreserve(self, job: _Job, o: _Output, r: _Reserved) -> None:
        """An ON that was reserved (`_reserve_on`) was not sent: as it was, and on record as such."""
        with self._lock:
            o.on_pending = False
            if o.activation is r.mine:
                o.activation = r.activation
            if o.state is None:
                o.state = r.state
            if o.last_command is None:
                o.last_command = r.last_command
            o.last_off = r.last_off
            self._not_in_block(o.channel, r)    # not switched on in the block after all
            self._back_on_locked()              # (the look before it may have found it on, though it was to be off)
        self._record_quietly()

    @staticmethod
    def _not_in_block(ch: str, r: _Reserved) -> None:
        """Under the lock: the block's record of `ch` as it was before this ON (if it is still this ON's)."""
        if r.snap is not None and r.snap.energised.get(ch) == r.mine.gen:
            if r.energised is None:
                del r.snap.energised[ch]
            else:
                r.snap.energised[ch] = r.energised

    def _reserve_on(self, job: _Job, ch: str, back: int | None, asked: bool) -> tuple[float | None, bool, _Reserved]:
        """Just before ON goes out: still authorized, with no setting in doubt? Then the session answers for it,
        for this ON (a new activation), and it counts as possibly on (pending, and on record as such) until a read
        after it went out shows that it landed. Then a last look: an output that already reads ON is not sent ON,
        and stays the ON it was, unless an OFF of it is owed. Then this takes that OFF back (`_commit`), which is an
        ON of its own: that its program acknowledged the one before does not cover it. `back`: it was on, and the job
        itself switched it off (the last OFF demanded before that, `off_gen`); `asked`: its program asked for ON, and not
        only for another mode. What was on since before a block, or was only put back, is not switched on in it.
        Returns the doubt that was there before, if any, whether it already reads ON, and what to put back if it is
        not sent after all (the last check is the link's, right before the write)."""
        self._settings_settled(ch)
        with self._lock:
            self._allowed_now(job, f"{self.instrument_id} {ch}: not switched on")
            o = self._outputs[ch]
            prior = o.uncertain_since
            snap = self._snapshot
            counted = snap is not None and snap.session == job.session and job.kind == "apply"
            was = o.activation
            mine = self._activate(o, job.session)
            r = _Reserved(mine, was, o.state, o.last_command, o.last_off, snap if counted else None,
                          snap.energised.get(ch) if counted else None)
            o.last_off = None                   # from now on it may be on because somebody wants it on
            if counted and back is not None and ch not in snap.energised and snap.on_before.get(ch) == back:
                snap.on_before[ch] = o.off_gen
            elif counted and (asked or ch in snap.energised):
                snap.energised[ch] = mine.gen
            o.state, o.last_command = None, None
            o.unmeasured()
            o.on_pending = True
        already = False
        try:
            try:
                self._on_record()               # before the ON can arrive: recovery depends on it
            except _StillWriting as exc:
                raise _NotSent(f"{self.instrument_id} {ch}: not switched on: {exc}") from None
            if o.reportable:
                already = self._read_state(ch)
            if already:
                with self._lock:
                    self._checkpoint_locked(job)
                    o.on_pending, o.last_command = False, True
                    if o.off is None and was is not None and was.owner == job.session:
                        o.activation = was      # the ON it answered for already: still that one
                    if o.off is None and (r.snap is None or r.snap.on_before.get(ch) == o.off_gen):
                        self._not_in_block(ch, r)   # it was on already: not switched on in the block by this
                    elif r.snap is not None and (asked or ch in r.snap.energised):
                        # it was to be off, before the block or in it, and is wanted on now
                        r.snap.energised[ch] = o.activation.gen
                    job.switched_on[ch] = o.activation
        except BaseException:
            self._unreserve(job, o, r)          # nothing was sent
            raise
        return prior, already, r

    def _obligations_locked(self) -> list[dict]:
        out = []
        for o in self._outputs.values():
            if o.responsible is not None or o.needs_off or o.on_doubt() or o.settings_doubt():
                s = self._sessions.get(o.responsible) if o.responsible else None
                out.append({"channel": o.channel, "session": None if s is None else s.name,
                            "pid": None if s is None else s.pid, "needs_off": o.needs_off,
                            "uncertain": o.on_pending or o.uncertain_since is not None,
                            "contradicted": o.contradicted, "settings_uncertain": o.settings_doubt()})
        return out

    def _switch(self, job: _Job | None, ch: str, on: bool, *, back: int | None = None,
                asked: bool = True) -> bool | None:
        """Switch and read it back (`back`, `asked`: see `_reserve_on`). None: nothing it reports can confirm it (it cannot
        report itself, or its report contradicted an ON). ON is sent once (not at all to an output that already reads
        ON, so that the read after it is evidence of this ON); OFF once more if the output still reads ON. An ON that
        is not seen to land may still take effect: for the window after it went out, and until an OFF sent after
        that."""
        o = self._outputs[ch]
        cmd = self.profile.switch_command(ch, on)
        prior = None
        window = self.profile.late_command_window_s
        if on:
            assert job is not None
            prior, already, reserved = self._reserve_on(job, ch, back, asked)
            if already:
                return True
        else:
            with self._lock:
                who = self._owed_to_now(o)
                if o.off is None or o.off.exempt not in (None, who):    # an imposed one over a program's own: everybody's
                    self._owe_off(o, who)
                o.state, o.off_arrived = None, False
                o.unmeasured()
        sent_at: float | None = None
        try:
            try:
                self.link.write(cmd, before=self._last_check(job, f"ON to {ch}") if on else None)
            except _NotSent:
                self._unreserve(job, o, reserved)
                raise
            except BaseException:
                if on:
                    with self._lock:            # it may have gone out: from now on, it may land
                        o.uncertain_since = max(self._clock(), o.uncertain_since or 0.0)
                        o.on_pending = False
                        job.switched_on[ch] = reserved.mine
                raise
            sent_at = self._clock()
            with self._lock:
                o.last_command = on
                if not on:
                    o.off_link = self.link.generation
                if on:
                    o.on_pending = False
                    job.switched_on[ch] = reserved.mine
                    if o.reportable:            # (one that cannot report itself: `on_sent_at`)
                        o.uncertain_since = sent_at
                if not o.reportable:
                    self._sent_unreportable(o, on)
            self.link.settle(self.profile.switch_settle_s())
            if not o.reportable:
                if not on:
                    self._make_sure_it_arrived(o)
                return None
            state = self._read_state(ch)
            if state is not on:
                if on:
                    self.link.settle(_SLOW_RELAY_S)
                else:
                    with self._lock:
                        o.off_arrived = False
                    self.link.write(cmd)
                    sent_at = self._clock()
                    self.link.settle(self.profile.switch_settle_s())
                state = self._read_state(ch, sure=True)
        except LinkLost as exc:
            if on:
                with self._lock:
                    o.uncertain_since = max(self._clock(), o.uncertain_since or 0.0)
                raise UncertainExecution(f"{self.instrument_id} {ch}: the link failed while ON was on its way, "
                                         f"so it may still take effect ({exc}). It is not sent again.") from exc
            raise
        if state is not on:
            if on:
                with self._lock:
                    o.contradicted = True       # it went out and it says OFF: its OFF is no proof any more
            said = "it still reads ON" if state else "it reads OFF"
            extra = "; it may still go on, so it is answered for as if it were on" if on else ""
            raise VerificationFailed(f"{self.instrument_id} {ch}: {'ON' if on else 'OFF'} was sent, but {said}"
                                     f"{extra}")
        with self._lock:
            if on:
                o.uncertain_since = prior       # this very ON landed; an older doubt (if any) stays
                return True
            if o.uncertain_since is not None and sent_at is not None and sent_at - o.uncertain_since >= window:
                o.uncertain_since = None        # OFF went out once no earlier ON could land any more
            if o.contradicted:
                return None                     # it reads OFF, but it read OFF while it was ON: a person looks
            if o.uncertain_since is None:       # else an earlier ON may still land: it is still answered for
                self._discharge_locked(o)
        return True

    def _make_sure_it_arrived(self, o: _Output) -> None:
        """OFF went out to an output that cannot report itself. An answer to anything asked after it says that it
        reached the instrument, if not that it worked. Without one it may be lost with the connection: `LinkLost`."""
        with self._lock:
            if o.off_arrived:
                return
        self.link.query("*IDN?")
        with self._lock:
            self._answered_since_locked()

    def _sent_unreportable(self, o: _Output, on: bool) -> None:
        """Under the lock: ON or OFF went out to an output that cannot report itself. An OFF settles it only if
        it went out after any earlier ON could still have landed."""
        now = self._clock()
        if on:
            o.on_sent_at = now
            return
        window = self.profile.late_command_window_s
        if o.uncertain_since is not None and now - o.uncertain_since >= window:
            o.uncertain_since = None
        if o.on_sent_at is not None and now - o.on_sent_at >= window:
            o.on_sent_at = None

    def _unsettled_for(self, o: _Output) -> float:
        """Under the lock: how much longer an earlier ON to an output that cannot report itself could land."""
        window, now = self.profile.late_command_window_s, self._clock()
        times = [t for t in (o.uncertain_since, o.on_sent_at) if t is not None]
        return max((t + window - now for t in times), default=0.0)

    def _settle_unreportable(self, ch: str) -> None:
        """OFF was sent to an output that cannot report itself: wait until no earlier ON can land any more, then
        send OFF once more, so that a person's word that it is off can be taken."""
        o = self._outputs[ch]
        for _ in range(_ATTEMPTS):
            with self._lock:
                left = self._unsettled_for(o)
                if o.uncertain_since is None and o.on_sent_at is None:
                    return
            if left > 0:
                self.link.settle(left)
            self._switch(None, ch, False)

    def _send_off(self, ch: str) -> bool:
        """Safe State's first pass: OFF to one output, at once, nothing waited for. False if it did not go out."""
        o = self._outputs[ch]
        try:
            self._ensure_link()
            with self._lock:
                o.state, o.off_arrived = None, False    # (owed: `_run_safe_state` said so for every output)
                o.unmeasured()
            self.link.write(self.profile.switch_command(ch, False))
        except Exception:  # noqa: BLE001 - the second pass tries again, on a new link
            return False
        with self._lock:
            o.last_command = False
            o.off_link = self.link.generation
            if not o.reportable:
                self._sent_unreportable(o, False)
        return True

    def _switch_off_verified(self, ch: str, *, sent: bool = False) -> SafeStateResult:
        """Never raises. Tried twice, the second time on a new link; an ON that may still land is waited for.
        `sent`: OFF has just gone out on this link, so the first attempt only reads it back. Otherwise the instrument
        has yet to get this one, whatever became of an OFF before it (`_undelivered_locked`)."""
        why = ""
        if not sent:
            with self._lock:
                self._outputs[ch].off_arrived = False
        for attempt in range(_ATTEMPTS):
            try:
                if attempt:
                    self.link.drop(f"switching {ch} off again: {why}")
                self._ensure_link()
                if attempt == 0 and sent:
                    confirmed = self._confirm_sent_off(ch)
                else:
                    confirmed = self._switch(None, ch, False)
                if confirmed is None:
                    self._settle_unreportable(ch)
                    return SafeStateResult(ch, "unconfirmed", self._why_unconfirmed(ch))
                if self._wait_out_late_on(ch):
                    return SafeStateResult(ch, "confirmed")
                why = "an earlier ON may still take effect"
            except InstrumentMismatch as exc:
                return SafeStateResult(ch, "failed", str(exc))
            except Exception as exc:  # noqa: BLE001 - the other outputs are still switched off
                why = str(exc) or type(exc).__name__
        with self._lock:
            o = self._outputs[ch]
            if not o.needs_off:
                self._owe_off(o, self._owed_to_now(o))
        return SafeStateResult(ch, "failed", why)

    def _as_last_read(self, results: Iterable[SafeStateResult]) -> list[SafeStateResult]:
        """(executor) What became of several outputs that were switched off, made to agree with the last read. A read
        for one of them often shows the others too: one that was confirmed off in its turn and reads ON by now, or did
        for a single reply that nothing was heard after, is switched off again, however long that took; if it does not
        stay off, it failed."""
        results = list(results)

        def back() -> list[int]:
            with self._lock:
                return [i for i, r in enumerate(results) if r.outcome == "confirmed" and (
                    self._outputs[r.channel].state is True
                    or self._outputs[r.channel].needs_off and self._outputs[r.channel].off_arrived)]
        for _ in range(_ATTEMPTS):
            for i in back():
                results[i] = self._switch_off_verified(results[i].channel)
        for i in back():
            with self._lock:
                self._owe_off(self._outputs[results[i].channel], None, arrived=True)
            results[i] = SafeStateResult(results[i].channel, "failed", "it read OFF after its OFF, and then ON again")
        return results

    def _run_off_again(self, ch: str) -> None:
        """An output that read ON again after its OFF was confirmed (`_came_back_locked`)."""
        with self._lock:
            o = self._outputs[ch]
            o.again = False
            if not o.needs_off:                 # it went off since, or never was on: this one is not sent
                o.sent_again = o.sent_again[:-1]
                return
        r = self._as_last_read([self._switch_off_verified(ch)])[0]
        if r.outcome == "failed":
            with self._lock:
                self._error = f"{ch} may still be ON ({r.detail})"
        log.warning("%s %s: OFF was sent again: %s", self.instrument_id, ch, r.outcome)

    def _why_unconfirmed(self, ch: str) -> str:
        if self._outputs[ch].reportable:
            return ("OFF was sent and it reads OFF, but it read OFF while an ON was on its way too, so that is no "
                    "proof: look at it, then confirm it is off")
        return "OFF was sent; this output cannot report itself"

    def _confirm_sent_off(self, ch: str) -> bool | None:
        """Read back an OFF that has just gone out; send it once more only if the output still reads ON."""
        o = self._outputs[ch]
        if not o.reportable:
            self._make_sure_it_arrived(o)
            return None
        self.link.settle(self.profile.switch_settle_s())
        if not self._read_state(ch):
            with self._lock:
                if o.contradicted:
                    return None
                if not o.on_doubt():
                    self._discharge_locked(o)
            return True
        return self._switch(None, ch, False)

    def _switch_off_and_wait(self, ch: str) -> bool:
        """An explicit OFF: confirmed, and not claimed while an earlier ON may still land. False: it went out,
        but its own report cannot prove it (it read OFF while an ON was on its way), so it may still be ON."""
        confirmed = self._switch(None, ch, False)
        if confirmed is None:
            self._settle_unreportable(ch)
            return not self._outputs[ch].reportable     # (one that cannot report itself: as proven as it gets)
        if not self._wait_out_late_on(ch):
            raise UncertainExecution(f"{self.instrument_id} {ch}: switched off, but an earlier ON may still take "
                                     "effect")
        return True

    def _off_before_settings(self, job: _Job, ch: str) -> None:
        """An explicit OFF that settings or a mode are to follow: only once it is proven off, and still reads off
        when the settings are about to change. Raises otherwise, saying what is known of it; nothing else is
        changed, and an output that reads ON again is answered for again."""
        what = "the input" if ch == LOAD_INPUT else ch
        proven = self._switch_off_and_wait(ch)
        if not self._outputs[ch].reportable:
            raise UncertainExecution(f"{self.instrument_id}: OFF was sent to {what}, which cannot report itself, so it "
                                     "is not proven off: nothing else was changed. Look at it, confirm it is off, "
                                     "then change its settings")
        if not proven:
            raise UncertainExecution(f"{self.instrument_id}: OFF was sent to {what}, but it is not proven off (it read "
                                     "OFF while an ON was on its way): it may still be ON, so nothing else was "
                                     "changed. Look at it, then confirm it is off")
        if self._live(ch):
            raise UncertainExecution(f"{self.instrument_id}: {what} read OFF after its OFF, but now it reads ON again "
                                     f"(or an ON may still land): nothing else was changed, and "
                                     f"{self._answered_again(job, ch)}")

    def _answered_again(self, job: _Job, ch: str) -> str:
        """An output that seemed off after an explicit OFF reads ON again (or may yet go on): its OFF is owed again, by
        everybody (its program was told, or is about to be, that nothing else was changed), and goes out again after
        this job; the program that switched it off answers for it until it is seen off. The block that OFF was asked
        for in, also one that has ended since, is about this ON now. Returns what to say of that OFF."""
        with self._lock:
            o = self._outputs[ch]
            if o.activation is None:
                self._activate(o, job.session)
            self._owe_off(o, None, arrived=True)
            said = self._send_again_locked(o)
            if job.block is not None and o.activation.owner == job.block.session:
                job.block.switched_off[ch] = o.activation.gen
                if ch in job.block.energised:
                    job.block.energised[ch] = o.activation.gen
        self._record_quietly()
        return said

    def _wait_out_late_on(self, ch: str) -> bool:
        """An ON that was not seen to land: wait until it can no longer land, then read once more (OFF again if
        it did land). True once it is off with nothing left that could switch it on."""
        o = self._outputs[ch]
        for _ in range(_ATTEMPTS):
            with self._lock:
                since = o.uncertain_since
            if since is None:
                return True
            left = since + self.profile.late_command_window_s - self._clock()
            if left > 0:
                self.link.settle(left)
            self._switch(None, ch, False)       # OFF once more, now that no earlier ON can land after it
        with self._lock:
            return o.uncertain_since is None

    # ---- settings that may still take effect ----------------------------------------------------------
    def _doubt_settings(self, ch: str) -> None:
        """A setting write went out (or may have) and was not verified: it may still take effect later. What was
        read of its settings is no longer known."""
        with self._lock:
            o = self._outputs[ch]
            lost = self.link.dropped_at if not self.link.is_open and self.link.dropped_at is not None else None
            o.settings_uncertain_since = max(self._clock(), lost or 0.0)
            o.readings = {k: None for k in o.readings}
            self._setting_changed_late(ch)

    def _note_setting(self, ch: str, name: str, value: Any) -> None:
        """A verified setting: what the next view shows. What was measured before it is not this moment's."""
        with self._lock:
            o = self._outputs[ch]
            r = {**o.readings, "v_meas": None, "i_meas": None, "p_meas": None}
            if name == "set_mode":
                r["mode"], r["level"] = value, None
            elif ch == LOAD_INPUT:
                r["level"] = value
            else:
                r[{"set_voltage": "v_set", "set_current": "i_set"}[name]] = value
            o.readings = r
            self._setting_changed_late(ch)

    def _found_setting(self, ch: str, name: str, value: Any) -> None:
        """A setting that already was what a job asked for: the next view shows it (a program decides its ON on that:
        `expect_volts`...). Nothing changed, so nothing that was decided ends; what was measured, or is known of a
        load's level, is not this moment's if somebody else had changed it."""
        key = {"set_mode": "mode", "set_voltage": "v_set", "set_current": "i_set"}.get(name, "level")
        with self._lock:
            o = self._outputs[ch]
            if o.readings.get(key) != value:
                stale = ("v_meas", "i_meas", "p_meas", *(("level",) if key == "mode" else ()))
                o.readings = {**o.readings, **dict.fromkeys(stale), key: value}

    def _setting_changed_late(self, ch: str) -> None:
        """Under the lock: a setting took effect (or may have) for a job whose decision is no longer current
        (control moved, an OFF came, ...): what was decided since was decided on the settings before it."""
        job = self._job
        if job is not None and job.auth is not None and job.auth.epoch != self._epoch:
            self._invalidate(f"a setting of {ch} took effect after it changed hands")

    def _settings_on_their_way(self, ch: str) -> None:
        """Just before a setting write goes out: on record, so that a restarted service still doubts it. (The
        last check is the link's, right before the write.)"""
        with self._lock:
            self._outputs[ch].settings_pending = True
        try:
            self._on_record()
        except BaseException as exc:
            with self._lock:
                self._outputs[ch].settings_pending = False      # nothing was sent
            self._record_quietly()
            if isinstance(exc, _StillWriting):
                raise _NotSent(f"{self.instrument_id} {ch}: the setting was not sent: {exc}") from None
            raise

    def _settings_arrived(self, ch: str) -> None:
        """The write is done, verified or in doubt (`_doubt_settings`): the record says which."""
        with self._lock:
            self._outputs[ch].settings_pending = False
        try:
            self._on_record()
        except Exception as exc:  # noqa: BLE001 - the record is behind: a restart doubts it, which is safe
            log.warning("%s: could not record that a setting of %s arrived: %s", self.instrument_id, ch, exc)

    def _settings_settled(self, ch: str) -> None:
        """Before a setting is changed or the output switched on: raises while an earlier, unverified setting
        write may still take effect, and once it no longer can, says to look again (the settings may differ
        from what was seen)."""
        with self._lock:
            o = self._outputs[ch]
            since = o.settings_uncertain_since
            if since is None:
                return
            left = since + self.profile.late_command_window_s - self._clock()
            if left <= 0:
                o.settings_uncertain_since = None
                o.readings = {k: None for k in o.readings}     # only a read from now on says what they are
                why = f"a setting of {ch} that was not verified may have taken effect"
                self._invalidate(why)
                raise StaleDecision(f"{self.instrument_id}: {why}: look at the settings again")
        raise UncertainExecution(f"{self.instrument_id} {ch}: a setting that was not verified may still take effect "
                                 f"for {left:.1f} s; nothing was changed")

    def _settle_doubts(self) -> None:
        """A status read: settings in doubt whose window has passed are read again, so they are seen."""
        with self._lock:
            now, window = self._clock(), self.profile.late_command_window_s
            for ch, o in self._outputs.items():
                since = o.settings_uncertain_since
                if since is not None and now - since >= window:
                    o.settings_uncertain_since = None
                    o.readings = {k: None for k in o.readings}     # only a read from now on says what they are
                    self._invalidate(f"a setting of {ch} that was not verified may have taken effect")

    # ---- jobs -------------------------------------------------------------------------------------------
    def _run_status(self, job: _Job, measure: bool, raise_errors: bool) -> EngineStatus:
        self._settle_doubts()
        try:
            self._ensure_link()
            self._read_states(job)
            if measure:
                self._read_settings(job)
            with self._lock:
                self._error = None
        except _GiveWay:
            return self.view("interrupted by a Safe State")
        except (DsoError, ProtocolError) as exc:
            if raise_errors:
                raise
            with self._lock:
                self._error = str(exc)
            return self.view()
        return self.view()

    def _read_states(self, job: _Job | None = None) -> None:
        """What each output that can report itself says."""
        asked: set[str] = set()
        for ch, o in self._outputs.items():
            self._checkpoint(job)
            if o.reportable and self.profile.state_query(ch) not in asked:
                asked.add(self.profile.state_query(ch))
                self._read_state(ch)

    def _read_settings(self, job: _Job) -> None:
        p, ident = self.profile, self.link.identity
        try:
            if p.kind == "supply":
                for ch in p.settable:
                    self._checkpoint(job)
                    switches = self._outputs[ch].switches
                    r: dict[str, Any] = {}
                    for key, name in (("v_set", "set_voltage"), ("i_set", "set_current")):
                        q = p.setpoint_query(name, ch)
                        r[key] = None if q is None else p.parse_setpoint(name, self.link.query(q), identity=ident)
                    for key, name in (("v_meas", "read_voltage"), ("i_meas", "read_current")):
                        q = p.measure_query(name, ch)
                        r[key] = None if q is None else p.measure(name, ch, self.link.query(q), identity=ident).value
                    self._keep_readings(ch, r, switches)
            else:
                switches = self._outputs[LOAD_INPUT].switches
                r = {"mode": self._read_mode(look=True)}
                q = p.setpoint_query(p.level_command(r["mode"]))
                name = p.level_command(r["mode"])
                r["level"] = None if q is None else p.parse_setpoint(name, self.link.query(q), identity=ident)
                for key, name in (("v_meas", "read_voltage"), ("i_meas", "read_current"), ("p_meas", "read_power")):
                    self._checkpoint(job)
                    q = p.measure_query(name)
                    r[key] = None if q is None else p.measure(name, None, self.link.query(q), identity=ident).value
                self._keep_readings(LOAD_INPUT, r, switches)
        except ProtocolError as exc:
            self.link.drop(f"a reply was not what was asked for: {exc}")
            raise

    def _keep_readings(self, ch: str, r: dict[str, Any], switches: int) -> None:
        """What a status read found, kept for the views: not while a setting write may still land (what it read
        may be about to change), only once nothing can land any more and it was read again. Its measurements
        not if it may have switched while they were taken (a Safe State on its own connection)."""
        with self._lock:
            o = self._outputs[ch]
            if o.switches != switches:
                r = {**r, "v_meas": None, "i_meas": None, "p_meas": None}
            o.readings = {k: None for k in r} if o.settings_doubt() else r

    def _read_mode(self, *, look: bool = False) -> str:
        """The load's mode, twice in a row the same (`look`: only to show it, so once will do)."""
        q = self.profile.setpoint_query("set_mode")
        if q is None:
            raise DsoError(f"{self.profile.name} cannot report its mode")

        def ask() -> str:
            reply = self.link.query(q)
            try:
                return self.profile.parse_mode(reply)
            except ProtocolError:
                self.link.drop(f"{q!r} was answered with {reply!r}")
                raise
        return self.link.agreed(ask, repr(q), enough=lambda _mode: look)

    def _setpoint(self, name: str, ch: str | None) -> float:
        """One setting as the instrument says it is, twice in a row the same (`ProtectedLink.agreed`). `ProtocolError`:
        it cannot say, or said something else (then the link is dropped)."""
        q = self.profile.setpoint_query(name, ch)
        if q is None:
            raise ProtocolError(f"{self.profile.name} cannot report its {name.removeprefix('set_')}")

        def ask() -> float:
            reply = self.link.query(q)
            try:
                return self.profile.parse_setpoint(name, reply, identity=self.link.identity)
            except ProtocolError as exc:
                self.link.drop(f"{q!r}: {exc}")
                raise
        return self.link.agreed(ask, repr(q))

    def _set(self, job: _Job, name: str, ch: str | None, value: float, *, below_ok: bool = True) -> float:
        """Write one setting and check its readback: below by up to one step, above by at most half of one. One
        that already has the value is not written: its readback could not show that the write took effect, and a late
        one could undo a later change. So what is there before is asked until two replies agree, also where the first
        one says that there is something to change. For the same reason a write whose readback did not move from what
        was there before stays in doubt. The write is on record as possibly taking effect before it goes out."""
        p = self.profile
        self._checkpoint(job)
        key = ch or LOAD_INPUT
        q = p.setpoint_query(name, ch)
        with self._lock:
            doubt = self._outputs[key].settings_uncertain_since is not None
        current: float | None = None
        if q is not None and not doubt:
            try:
                current = self._setpoint(name, ch)
            except ProtocolError as exc:
                raise VerificationFailed(f"{self.instrument_id}: {exc}") from exc
            if abs(current - value) <= _SAME:
                self._found_setting(key, name, current)
                return current
        self._settings_on_their_way(key)
        try:
            self.link.write(p.setpoint_write(name, ch, value), before=self._last_check(
                job, f"{ch + ' ' if ch else ''}{name.removeprefix('set_')} {value:g}"))
            self.link.settle(p.settle_s(name))
            if q is None:
                self._doubt_settings(key)   # nothing shows that it took effect, nor that it cannot any more
                return value
            try:
                got = self._setpoint(name, ch)
            except ProtocolError as exc:
                raise VerificationFailed(f"{self.instrument_id}: {exc}") from exc
            step = p.tolerance(name)
            low = step if below_ok else step / 2
            if value - got > low + 1e-9 or got - value > step / 2 + 1e-9:
                raise VerificationFailed(f"{self.instrument_id} {ch or ''} {name.removeprefix('set_')} readback "
                                         f"mismatch: asked {value:g}, got {got:g}".replace("  ", " "))
            if current is not None and abs(got - current) <= _SAME:
                self._doubt_settings(key)   # it reads as before: nothing shows that this write took effect
            else:
                self._note_setting(key, name, got)
            return got
        except _NotSent:
            raise                           # nothing went out
        except BaseException:
            self._doubt_settings(key)
            raise
        finally:
            self._settings_arrived(key)

    def _write_mode(self, job: _Job, mode: str, *, now: str | None = None) -> None:
        """Change a load's mode and check it. Any failure leaves its settings in doubt. A mode it already has
        (`now`, or read here) is not written: the readback could not show that the write took effect, and a late
        one could undo a later change."""
        p = self.profile
        self._checkpoint(job)
        if (now or self._read_mode()) == mode:
            return
        self._settings_on_their_way(LOAD_INPUT)
        try:
            self.link.write(p.mode_write(mode), before=self._last_check(job, f"mode {mode}"))
            self.link.settle(p.settle_s("set_mode"))
            got = self._read_mode()
            if got != mode:
                raise VerificationFailed(f"{self.instrument_id} mode readback mismatch: asked {mode}, got {got}")
            self._note_setting(LOAD_INPUT, "set_mode", mode)
        except _NotSent:
            raise
        except BaseException:
            self._doubt_settings(LOAD_INPUT)
            raise
        finally:
            self._settings_arrived(LOAD_INPUT)

    def _live(self, ch: str) -> bool:
        """May it be on? Only the instrument's own OFF says no, or our own OFF where it cannot report one."""
        o = self._outputs[ch]
        with self._lock:
            if o.on_doubt():
                return True                 # an ON may land at any moment, whatever it reads now
        if not o.reportable:
            return o.last_command is not False
        return self._read_state(ch, sure=True) is not False

    def _tells_on(self, job: _Job) -> tuple[tuple[str, int], ...]:
        """Under the lock, where that is decided: which ONs the answer of this job tells its program of. Those it can
        acknowledge from now on."""
        on = tuple((ch, a.gen) for ch, a in job.switched_on.items())
        if on:
            offered = self._sessions[job.session].offered
            offered.update(dict.fromkeys(on))
            while len(offered) > _IDS_KEPT:
                del offered[next(iter(offered))]
        return on

    def _commit(self, job: _Job, ch: str) -> ApplyResult:
        """(executor, at the end of a change) What its program is told, decided in one step with whether it may be
        told: on record first, then, under the lock, an ON it asked for is in the answer only if its caller still
        waits (`_give_up`), its time has not run out, its program is still open (`_submit_end`) and in control, and
        nothing changed since it was decided. Then that is the job's outcome, also for a caller that stops waiting
        from now on (`_wait`). Otherwise the program is not told (`Interrupted`), cannot acknowledge that ON, and so
        does not leave it on (`_run_end`). A program that is told of an ON it asked for has taken back an OFF of its
        own that had not been confirmed: an end that leaves on what it was told of does not act on that one."""
        self._record_quietly()
        with self._lock:
            why = self._untold_why_locked(job) if job.switched_on else None
            if why is not None:
                raise Interrupted(f"{self.instrument_id} {'the input' if ch == LOAD_INPUT else ch} is on, but {why}: "
                                  "its program is not told so, and an ON it was not told of is not left on for it")
            o = self._outputs[ch]
            if ch in job.switched_on and o.off is not None and o.off.exempt == job.session:
                o.off = None        # (a load that only goes on again after a change of mode has none: `to_be_off`)
            view = self.view()
            result = ApplyResult(ch, Auth(job.session, view.epoch), view.output(ch), moved=job.moved, view=view,
                                 on=self._tells_on(job))
            if not job.abandoned:
                job.outcome = result
        return result

    def _untold_why_locked(self, job: _Job) -> str | None:
        """Under the lock: why an ON this job brought about may not be told to its program now (None: it may)."""
        s = self._sessions.get(job.session) if job.session is not None else None
        if s is None or not s.alive:
            return "its program ended"
        if job.abandoned:
            return "whoever asked for it stopped waiting"
        if job.deadline is not None and time.perf_counter() >= job.deadline:
            return "its time ran out"
        if job.auth is None or job.auth.epoch != self._epoch or self._controller != job.session:
            return self._last_change
        return None

    def _as_decided(self, ch: str, expect: dict[str, float]) -> None:
        """Right before an ON: the settings it was decided on are the ones the output has, read now. Raises
        `StaleDecision` (nothing switched) if not."""
        if not expect:
            return
        p, key = self.profile, None if ch == LOAD_INPUT else ch
        have: dict[str, float] = {}
        for name in expect:
            if p.setpoint_query(name, key) is None:
                raise DsoError(f"{self.instrument_id} {ch} cannot report its {name.removeprefix('set_')}, so an ON "
                               "decided on it cannot be checked: nothing was switched on")
            try:
                have[name] = self._setpoint(name, key)
            except ProtocolError as exc:
                raise VerificationFailed(f"{self.instrument_id}: {exc}") from exc
        unit = {"set_voltage": " V", "set_current": " A"}
        # exactly, not at the profile's tolerance (a write's check) nor at what is shown: what the desktop sends is
        # what the engine itself read, so an unchanged setting is equal, and any tolerance has values on both sides
        # of a rounding boundary within it (0.0004 and 0.0006 show as 0.000 and 0.001)
        differ = [name for name, value in expect.items() if abs(have[name] - value) > _SAME * max(1.0, abs(value))]
        if differ:
            for name in have:           # what it has, for whoever looks again
                self._note_setting(ch, name, have[name])
            said = ", ".join(f"{n.removeprefix('set_')} {have[n]:g}{unit.get(n, '')}" for n in differ)
            seen = ", ".join(f"{expect[n]:g}{unit.get(n, '')}" for n in differ)
            raise StaleDecision(f"{self.instrument_id} {'the input' if ch == LOAD_INPUT else ch} has {said}, not the "
                                f"{seen} this was decided on: nothing was switched on. Look at it again")

    def _note_mode(self, mode: str) -> None:
        """A load found in another mode than the one decided on: that mode and its level, for whoever looks again
        (a level that cannot be read is not known; the refusal is raised anyway)."""
        self._note_setting(LOAD_INPUT, "set_mode", mode)
        name = self.profile.level_command(mode)
        with contextlib.suppress(Exception):    # what was decided on is refused all the same
            self._note_setting(LOAD_INPUT, name, self._setpoint(name, None))

    def _run_apply(self, job: _Job, ch: str, v: float | None, a: float | None, on: bool | None,
                   expect: dict[str, float] | None = None) -> ApplyResult:
        self._ensure_link()
        if on is False:
            if v is not None or a is not None:
                self._off_before_settings(job, ch)
            else:
                self._switch_off_and_wait(ch)
        if v is not None or a is not None or on:
            self._settings_settled(ch)
        if v is not None or a is not None:
            steps = [("set_voltage", v), ("set_current", a)]
            if v is not None and a is not None and self._live(ch):     # (also after an OFF that is not proven)
                if on is False:         # it read off after its OFF, and now it may be on: nothing is changed
                    raise UncertainExecution(f"{self.instrument_id}: {ch} read OFF after its OFF, but now it reads "
                                             "ON again (or an ON may still land): nothing else was changed, and "
                                             f"{self._answered_again(job, ch)}")
                try:
                    now_of = {name: self._setpoint(name, ch) for name, _value in steps}
                except ProtocolError as exc:
                    raise DsoError(f"{self.instrument_id} {ch} may be on and its present settings cannot be read, "
                                   "so there is no safe order to change them in: switch it off first") from exc
                if v >= now_of["set_voltage"]:  # the current limit first; if it rises too, the order does not matter
                    steps.reverse()
                first, value = steps[0]
                if value < now_of[first]:   # the one that must go down: seen to go down before the other rises
                    got = self._set(job, first, ch, value)
                    if got >= now_of[first] - 1e-9:
                        self._doubt_settings(ch)
                        raise VerificationFailed(f"{self.instrument_id} {ch} {first.removeprefix('set_')} did not go "
                                                 f"down (still {got:g}), so the other setting was not raised")
                    steps = steps[1:]
            elif (v is None or a is None) and on is not False and self._may_come_back(self._outputs[ch]):
                self._read_state(ch, sure=True)     # switched off just now: if it came on again, nothing is set on it
            for name, value in steps:
                if value is not None:
                    self._set(job, name, ch, value)
        if on:
            self._checkpoint(job)
            self._as_decided(ch, expect or {})
            self._switch(job, ch, True)
        return self._commit(job, ch)        # (switched on, and then cut short: its program is not told)

    def _run_apply_load(self, job: _Job, mode: str | None, level: float | None, on: bool | None,
                        expected: str | None, expect_level: float | None = None) -> ApplyResult:
        p = self.profile
        self._ensure_link()
        if on is False:
            if mode is None and level is None:
                self._switch_off_and_wait(LOAD_INPUT)
                return self._commit(job, LOAD_INPUT)
            self._off_before_settings(job, LOAD_INPUT)
        self._settings_settled(LOAD_INPUT)
        now = self._read_mode()
        if expected is not None and expected != now:
            self._note_mode(now)
            raise StaleDecision(f"{self.instrument_id}: the load is in {now} now, not {expected}: look again")
        canon = mode or now
        if canon == now:
            self._found_setting(LOAD_INPUT, "set_mode", now)
        if level is not None:
            _finite(f"{canon} level", level, p.limit(canon, "max"), "")
        state = self._read_state(LOAD_INPUT, sure=True) if self._outputs[LOAD_INPUT].reportable else None
        with self._lock:
            doubt = self._outputs[LOAD_INPUT].on_doubt()
            to_be_off = self._outputs[LOAD_INPUT].needs_off     # (an OFF that had not worked, or not held)
            last_off = self._outputs[LOAD_INPUT].off_gen        # (before this operation's own)
        live = state is not False or doubt
        was_on = state is True
        changing = mode is not None and canon != now
        if on is False and live:
            raise UncertainExecution(f"{self.instrument_id}: the input was switched off, but now it may be on again "
                                     "(or an ON of it may still land), so nothing else was changed, and "
                                     f"{self._answered_again(job, LOAD_INPUT)}")
        if changing and doubt:
            raise UncertainExecution(f"{self.instrument_id}: an ON of the input may still take effect (or it read OFF "
                                     "while one was on its way), so its mode was not changed: switch it off, and "
                                     "confirm it is off, first")
        if changing and level is None and (live or on):
            raise ValueError(f"changing to {canon} on a live load needs the new level too")
        if changing and live:
            self._checkpoint(job)
            self._switch(None, LOAD_INPUT, False)       # the operation's own step: it ends nothing
        try:
            if changing:
                self._write_mode(job, canon, now=now)
            if level is not None:
                self._set(job, p.level_command(canon), None, level, below_ok=False)
        except Exception as exc:
            if changing and live:
                raise type(exc)(f"{exc} (the input was left OFF)") from exc
            raise
        # an explicit OFF is never undone here, nor an earlier one that had not worked until this step
        back = changing and was_on and not to_be_off
        if on or (back and on is not False):
            self._checkpoint(job)
            if on and expect_level is not None:
                self._as_decided(LOAD_INPUT, {p.level_command(canon): expect_level})
            self._switch(job, LOAD_INPUT, True, back=last_off if back else None, asked=bool(on))
        return self._commit(job, LOAD_INPUT)

    def _read_saved(self, ch: str) -> dict[str, Any]:
        """The settings of one output as they are now, each read until two replies agree. Empty if it has none to
        restore."""
        p = self.profile
        if not p.restorable(ch):
            return {}
        if p.kind == "supply":
            return {name: self._setpoint(name, ch) for name in ("set_voltage", "set_current")}
        mode = self._read_mode()
        name = p.level_command(mode)
        return {"mode": mode, name: self._setpoint(name, None)}

    def _differs(self, ch: str, saved: dict[str, Any], now: dict[str, Any]) -> bool:
        for key, value in saved.items():
            if key == "mode":
                if now.get("mode") != value:
                    return True
            elif key not in now or abs(now[key] - value) > self.profile.tolerance(key) / 2 + 1e-9:
                return True
        return False

    def _run_begin_preserve(self, job: _Job) -> str:
        self._ensure_link()
        saved: dict[str, dict[str, Any]] = {}
        try:
            for ch, o in self._outputs.items():
                self._checkpoint(job)
                on = self._read_state(ch, sure=True) if o.reportable else o.last_command
                with self._lock:
                    on = on and not o.needs_off     # (its program's OFF of it has not worked yet: it is to be off)
                saved[ch] = {"on": on, "settings": self._read_saved(ch)}
                self._within_limits(ch, saved[ch]["settings"], "it could not be restored safely, so preserved() "
                                    "is refused")
        except ProtocolError as exc:
            self.link.drop(f"a reply was not what was asked for: {exc}")
            raise DsoError(f"{self.instrument_id}: the present settings could not be read, so they could not be "
                           f"saved: {exc}") from exc
        with self._lock:
            self._checkpoint(job)
            if self._snapshot is not None:
                raise DsoError(f"{self.instrument_id}: a preserved() block is already open")
            if job.abandoned:
                raise DsoError(f"{self.instrument_id}: whoever asked for the preserved() block stopped waiting")
            handle = secrets.token_hex(6)
            self._snapshot = _Snapshot(handle, job.session, self._disruptions, self._stop_rev, saved,
                                       on_before={ch: self._outputs[ch].off_gen for ch in saved if saved[ch]["on"]})
            job.outcome = handle
            return handle

    def _finish_and_retire(self, job: _Job, snap: _Snapshot, normal: bool) -> PreserveReport:
        try:
            report = self._run_finish_preserve(job, snap, normal)
            with self._lock:
                if job.outcome is _UNSENT and not job.abandoned:
                    job.outcome = report        # (one with errors: a complete one decided it, `_restored`)
            return report
        finally:
            self._retire_restoration(job)

    def _restored(self, job: _Job, notes: Iterable[str] = ()) -> PreserveReport:
        """(executor) A restoration is complete, or had nothing to do: on record first, and then, in one step, that
        is its outcome, unless its program ended or stopped waiting before it, or may not be told what was switched
        back on (`_commit`'s rule)."""
        self._record_quietly()
        with self._lock:
            why = self._untold_why_locked(job) if job.switched_on or job.abandoned else None
            if why is None:
                job.outcome = PreserveReport((), tuple(notes), self._tells_on(job))
                return job.outcome
        raise Interrupted(why + (", so what was switched back on goes off" if job.switched_on else ""))

    def _run_finish_preserve(self, job: _Job, snap: _Snapshot, normal: bool) -> PreserveReport:
        """The restoration, and whatever became of it: each output it did not switch on again is named. Also one that
        came on again by itself after its OFF: that is owed again, so it is about to go off."""
        report = self._restore(job, snap, normal)
        if job.outcome is report:
            return report                       # complete
        with self._lock:
            left = [ch for ch, o in self._outputs.items() if o.reportable and snap.saved[ch]["on"] is True
                    and ch not in snap.switched_off and (o.state is not True or o.needs_off and not any(
                        line.startswith(ch) for line in report.errors))]
        return replace(report, notes=(*report.notes, *(f"{ch} was on before the block, and was not switched on again"
                                                       for ch in left)))

    def _restore(self, job: _Job, snap: _Snapshot, normal: bool) -> PreserveReport:
        errors: list[str] = []
        notes: list[str] = []
        p = self.profile
        reenabled: list[str] = []
        trying: str | None = None
        off_done = False
        try:
            self._ensure_link()
            # what is different now
            now: dict[str, dict[str, Any]] = {}
            energised_unreportable = []
            for ch, o in self._outputs.items():
                self._checkpoint(job)
                if not o.reportable:
                    if o.last_command is True or o.responsible == snap.session:
                        energised_unreportable.append(ch)
                    continue
                try:
                    now[ch] = {"on": self._read_state(ch, sure=True), "settings": self._read_saved(ch)}
                except ProtocolError as exc:
                    self.link.drop(str(exc))
                    now[ch] = {"on": None, "settings": {}}
            with self._lock:
                owed = any(o.needs_off or o.settings_doubt() or o.on_doubt() for o in self._outputs.values())
            changed = (not normal or bool(energised_unreportable) or bool(snap.switched_off) or bool(snap.energised)
                       or owed or any(
                now[ch]["on"] != snap.saved[ch]["on"] or self._differs(ch, snap.saved[ch]["settings"],
                                                                     now[ch]["settings"])
                for ch in now))
            if not changed:
                return self._restored(job)
            # 1: everything that takes part goes off, confirmed, before any setting changes. One that is not proven
            # off may still be ON: nothing about it is changed, and it is not switched back on.
            failed: set[str] = set()
            for result in self._as_last_read([self._switch_off_verified(ch) for ch in [*now, *energised_unreportable]]):
                ch = result.channel
                if result.outcome == "failed":
                    failed.add(ch)
                    errors.append(f"{ch}: {result.detail}" + ("; its settings were left as they are"
                                                             if p.restorable(ch) else ""))
                elif result.outcome == "unconfirmed" and (self._outputs[ch].reportable
                                                          or snap.saved[ch]["settings"]):
                    failed.add(ch)
                    errors.append(f"{ch} may still be ON: OFF was sent, but it is not proven off ({result.detail}); "
                                  "its settings were left as they are, and it is not switched back on")
                elif result.outcome == "unconfirmed":
                    notes.append(f"OFF was sent to {ch}, which cannot report itself, so it may still be ON: look at it, "
                                 "then confirm it is off. It is not switched back on")
            off_done = True
            self._checkpoint(job)
            # 2: every setting back, and verified. A setting write that may still land is waited out first (all of
            # it is off by now), then looked at again: what is restored is what is there once nothing can land.
            for ch in now:
                o = self._outputs[ch]
                with self._lock:
                    since = o.settings_uncertain_since
                if since is None or ch in failed:
                    continue
                left = since + p.late_command_window_s - self._clock()
                if left > 0:
                    self.link.settle(left)
                with self._lock:
                    o.settings_uncertain_since = None
                    o.readings = {k: None for k in o.readings}
                now[ch]["settings"] = self._read_saved(ch)
            for ch in now:
                saved = snap.saved[ch]["settings"]
                if ch in failed or not saved:
                    continue
                if not self._differs(ch, saved, now[ch]["settings"]):
                    continue
                try:
                    back = self._off_again_first(ch)
                    if back is not None:
                        failed.add(ch)
                        errors.append(f"{back}; its settings were left as they are")
                        continue
                    self._restore_settings(job, ch, saved)
                except Interrupted:
                    raise
                except (DsoError, ProtocolError) as exc:
                    errors.append(f"{ch}: {exc}")
            # 3: ON again, only after a normal end and once everything is back (all of it known before the first ON)
            again = [ch for ch in now if normal and snap.saved[ch]["on"] is True]
            for ch in [ch for ch in again if ch in snap.switched_off]:
                if ch not in failed:
                    notes.append(f"{ch} was switched off in the block, so it stays off")
                again.remove(ch)
            for ch in again:
                if ch in p.settable and not snap.saved[ch]["settings"] and ch not in failed:
                    errors.append(f"{ch} was not switched back on: its settings cannot be read back, so they "
                                  "could not be restored")
            if not normal or errors:
                if normal:
                    errors.append("nothing was switched back on, as not all settings were restored")
                return PreserveReport(tuple(errors), tuple(notes))
            for ch in [*again, None]:           # (None: once more, after the last one)
                # what is to be off, or is not on again yet, and reads ON by now: off first
                back = [line for line in map(self._off_again_first_if_seen, [c for c in now if c not in reenabled])
                        if line is not None]
                if back:
                    errors += [*back, "so nothing more was switched back on"]
                    errors += self._off_where_still_mine(snap.session, reenabled, "switched back on")
                    return PreserveReport(tuple(errors), tuple(notes))
                with self._lock:                # (an OFF from before that came late; the last read shows it)
                    gone = [c for c in reenabled if self._outputs[c].state is False]
                if gone:
                    errors += [f"{c} was switched back on, and went off again" for c in gone]
                    errors += self._off_where_still_mine(snap.session, reenabled, "switched back on")
                    return PreserveReport(tuple(errors), tuple(notes))
                if ch is None:
                    break
                self._checkpoint(job)
                with self._lock:
                    if job.abandoned:
                        raise Interrupted("whoever asked for it stopped waiting, so nothing is switched back on")
                trying = ch
                try:
                    self._switch(job, ch, True)
                    reenabled.append(ch)
                    trying = None
                    self._checkpoint(job)   # switched on, and then cut short: the restoration is not complete
                except Interrupted:
                    raise
                except Exception as exc:  # noqa: BLE001 - whatever it was, what went on again goes off
                    errors.append(f"{ch}: {exc}")
                    errors += self._off_where_still_mine(snap.session, [*reenabled, ch], "switched back on")
                    return PreserveReport(tuple(errors), tuple(notes))
            return self._restored(job, notes)
        except Exception as exc:  # noqa: BLE001 - reported to the block's caller
            errors.append(f"restoring was cut short: {exc}" if isinstance(exc, Interrupted) else str(exc))
            if not off_done:
                errors += self._off_after_failed_restore(snap)
            else:       # what went on again goes off: the restoration is not complete
                errors += self._off_where_still_mine(snap.session, [*reenabled, *([trying] if trying else [])],
                                                     "switched back on")
        return PreserveReport(tuple(errors), tuple(notes))

    def _off_again_first(self, ch: str) -> str | None:
        """In a restoration, right before something is changed because `ch` is off: asked once more. If it is on, OFF
        goes out again. A line for the report if it does not go off, None once it is off."""
        if not self._live(ch):
            return None
        r = self._as_last_read([self._switch_off_verified(ch)])[0]
        return None if r.outcome == "confirmed" else f"{ch} may still be ON: it came on again after its OFF ({r.detail})"

    def _off_again_first_if_seen(self, ch: str) -> str | None:
        """The same, only if the last read showed it on (nothing is asked otherwise)."""
        with self._lock:
            seen = self._outputs[ch].state is True
        return self._off_again_first(ch) if seen else None

    def _run_preserve_cleanup(self, snap: _Snapshot) -> list[str]:
        """What the block switched on, and what it switched off and then on again, goes off if its program still
        answers for that very ON. No setting is touched, nobody else's decision, and no later ON of its program."""
        with self._lock:
            mine = self._block_switched_on(snap)
        return self._off_where_still_mine(snap.session, mine, "switched on in the block")

    def _off_where_still_mine(self, session: str, channels: list[str] | dict[str, int],
                              what: str) -> list[str]:
        """OFF to each of `channels` that `session` still answers for: for the activation given (a dict), or for
        any (a list). Returns a line for each that is not confirmed off by this."""
        gens = channels if isinstance(channels, dict) else dict.fromkeys(channels, _ANY)
        out, results = [], []
        for ch, gen in gens.items():
            with self._lock:
                if not self._still_answers(self._outputs[ch], session, gen):
                    continue                # off since, somebody else's now, or another ON of its program
            if self._urgent_waiting():
                out.append(f"{ch}, {what}, may still be ON: it is left to the Safe State under way, which switches "
                           "everything off")
                continue
            results.append(self._switch_off_verified(ch))
        for r in self._as_last_read(results):
            if r.outcome == "failed":
                out.append(f"{r.channel}, {what}, may still be ON ({r.detail})")
            elif r.outcome == "unconfirmed":
                out.append(f"{r.channel}, {what}, may still be ON: only a person can confirm that it is off "
                           f"({r.detail})")
        return out

    def _off_after_failed_restore(self, snap: _Snapshot) -> list[str]:
        """Restoring failed before every output was off: what the block switched on goes off now (a Safe State
        under way does that itself). Nothing that has been on since before the block is touched."""
        with self._lock:
            mine = [ch for ch, o in self._outputs.items()
                    if o.responsible == snap.session and snap.saved[ch]["on"] is not True
                    or ch in snap.switched_off or ch in snap.energised]
        return self._off_where_still_mine(snap.session, mine, "switched on in the block")

    def _within_limits(self, ch: str, settings: dict[str, Any], consequence: str) -> None:
        """Saved settings are written back only within the profile's limits, as any other change is."""
        p = self.profile
        try:
            if p.kind == "supply":
                if "set_voltage" in settings:
                    _finite(f"{ch} voltage", settings["set_voltage"], p.limit(ch, "v_max"), "V")
                if "set_current" in settings:
                    _finite(f"{ch} current", settings["set_current"], p.limit(ch, "i_max"), "A")
            elif "mode" in settings:
                name = p.level_command(settings["mode"])
                if name in settings:
                    _finite(f"{settings['mode']} level", settings[name], p.limit(settings["mode"], "max"), "")
        except ValueError as exc:
            raise DsoError(f"{self.instrument_id}: the instrument reports {exc}; {consequence}") from exc

    def _restore_settings(self, job: _Job, ch: str, saved: dict[str, Any]) -> None:
        self._within_limits(ch, saved, "it was not written back")
        self._settings_settled(ch)
        p = self.profile
        if p.kind == "supply":
            for name in ("set_voltage", "set_current"):
                self._set(job, name, ch, saved[name])
            return
        mode = saved["mode"]
        self._write_mode(job, mode)
        name = p.level_command(mode)
        self._set(job, name, None, saved[name], below_ok=False)

    def _inherit(self, records: list[dict]) -> None:
        """Outputs a program had switched on before the service restarted. Until they are confirmed off,
        changes are refused; they are switched off as soon as the instrument is proven to be the same one."""
        previous = _Session("previous-service", "a program connected before the service restarted", 0, False,
                            state="ended")
        with self._lock:
            self._sessions[previous.id] = previous
            channels = []
            now = self._clock()
            for r in records:
                o = self._outputs[r["channel"]]
                if r.get("settings_uncertain"):
                    o.settings_uncertain_since = now    # a setting write may still land: counted from now
                if r.get("settings_uncertain") and not (r.get("session") or r.get("needs_off")
                                                         or r.get("uncertain") or r.get("contradicted")):
                    continue                    # nothing about it may be on: only its settings are in doubt
                self._activate(o, previous.id)
                self._owe_off(o, None)
                o.contradicted = bool(r.get("contradicted"))
                # an ON that was on its way when the service stopped may still land: counted from now
                if not o.reportable:
                    o.on_sent_at = now
                elif r.get("uncertain"):
                    o.uncertain_since = now
                channels.append(o.channel)
                who = r.get("session") or "a program"
                previous.name = f"{who} (before the service restarted)"
            if not channels:
                return
            self._blocked = (f"before the service restarted, {', '.join(channels)} may have been left on; they must "
                             "be confirmed off first")
            job = _Job(OFF, "recover", lambda j: self._run_recover(j, channels), None, None)
            self._submit(job)

    def _inherit_latch(self, latch: dict) -> None:
        """A Safe State from before a restart: still latched. One that had not finished is done again."""
        try:
            revision = int(latch.get("revision", 1))
        except (TypeError, ValueError):
            revision = 1
        by = f"{latch.get('by') or 'somebody'} (before the service restarted)"
        with self._lock:
            if latch.get("latched") is False and not latch.get("pending"):
                self._stop_rev = max(0, revision)       # enabled again: only the revisions go on from it
                return
            if latch.get("pending"):
                self._stop_rev = max(0, revision - 1)
                self._admit_stop(None, f"{by} asked for a Safe State", None)
                self._last_change = f"{by} asked for a Safe State"
            else:
                self._stop_rev = max(1, revision)
                self._latched = True
                at = latch.get("at")
                self._last_stop = StopResult(self._stop_rev, (), by, float(at) if isinstance(at, (int, float))
                                             else time.time())
                self._invalidate(f"{by} did a Safe State")

    def _run_recover(self, job: _Job, channels: list[str]) -> list[SafeStateResult]:
        results = self._as_last_read([self._switch_off_verified(ch) for ch in channels])
        with self._lock:
            if any(r.outcome == "failed" for r in results):
                self._error = "; ".join(f"{r.channel} may still be ON ({r.detail})" for r in results
                                        if r.outcome == "failed")
        log.warning("%s: after the restart: %s", self.instrument_id,
                    ", ".join(f"{r.channel} {r.outcome}" for r in results))
        return results

    def _is_on_record_locked(self) -> bool:
        """Under both locks: does the record say how it is now?"""
        self._reap_sessions_locked()
        return self._obligations_locked() == self._sent_obligations and self._latch_record_locked() == self._sent_latch

    def _sync_obligations(self) -> None:
        """Write what a restarted service must know, as it is now: the outputs somebody still answers for, and
        the latch. One write at a time, each of the state as it is when it starts: an older one never lands after
        a newer one. Raises if it cannot be written; until one can, nothing more is admitted (OFFs still are)."""
        with self._persist_lock:
            with self._lock:
                if self._is_on_record_locked():
                    self._record_failed = None
                    return
                records, latch = self._obligations_locked(), self._latch_record_locked()
                sent_records, sent_latch = self._sent_obligations, self._sent_latch
            try:
                if self._on_state is not None:
                    self._on_state(records, latch)
                else:
                    if self._on_obligations is not None and records != sent_records:
                        self._on_obligations(records)
                    if self._on_latch is not None and latch != sent_latch:
                        self._on_latch(latch)
            except Exception as exc:
                why = (f"what a restarted service must know could not be written ({exc}): nothing more is "
                       "switched on or changed until it can be")
                with self._lock:
                    new, self._record_failed = why != self._record_failed, why
                if new:
                    log.error("%s: %s", self.instrument_id, why)
                raise
            with self._lock:
                self._sent_obligations, self._sent_latch = records, latch
                self._record_failed = None

    def _run_safe_state(self, job: _Job, why: str, request_id: str | None) -> StopResult:
        results: list[SafeStateResult] = []
        with self._lock:
            for o in self._outputs.values():
                self._owe_off(o, None)      # a barrier for everybody until confirmed, its own program too
        try:
            sent = {ch: self._send_off(ch) for ch in self.profile.outputs}  # first: no output waits for another
            for ch in self.profile.outputs:
                results.append(self._switch_off_verified(ch, sent=sent[ch] and self.link.is_open))
            results = self._as_last_read(results)
        finally:
            with self._lock:
                done = {r.channel for r in results}
                results += [SafeStateResult(ch, "failed", "not reached") for ch in self.profile.outputs
                            if ch not in done]
                self._stop_rev += 1
                self._latched = True
                self._pending_stops -= 1
                self._invalidate(f"Safe State {self._stop_rev} done")
                by = (self._sessions[job.session].name if job.session in self._sessions
                      else why.removesuffix(" asked for a Safe State") if job.session is None else str(job.session))
                stop = StopResult(self._stop_rev, tuple(results), by, time.time(), request_id)
                self._last_stop = stop
                if stop.failed:
                    self._error = "; ".join(f"{r.channel} may still be ON ({r.detail})" for r in stop.failed)
        log.log(logging.WARNING if stop.failed else logging.INFO, "%s: Safe State %d (%s): %s", self.instrument_id,
                stop.revision, why, ", ".join(f"{r.channel} {r.outcome}" for r in stop.results))
        return stop

    def _run_end(self, job: _Job, session: str, clean: bool, snap: _Snapshot | None,
                 rsnap: _Snapshot | None) -> list[SafeStateResult]:
        """(executor) A session's end, decided here, after every job of it that could switch something on has
        settled (`_submit_end` fenced it): an ON it acknowledged stays on at a clean end (or with
        `keep_outputs_on`); everything else it answers for goes off, and is switched off here, before the end is
        done: an OFF that is owed, an ON that may still land, one it did not acknowledge, what a block it never
        finished switched on, and what a restoration it no longer waited for switched back on."""
        with self._lock:
            s = self._sessions.get(session)
            keep = s is not None and s.keep_outputs_on
            told = {} if s is None else s.told
            # a block it never finished: what that switched on goes off, whatever kind of end this is; and so does
            # what a restoration it no longer waited for switches back on: not complete
            in_block = set() if snap is None else {*snap.switched_off, *snap.energised}
            if rsnap is not None:
                in_block |= {ch for ch in self._outputs if rsnap.saved[ch]["on"] is True or ch in rsnap.switched_off
                             or ch in rsnap.energised}
            mine = []
            for ch, o in self._outputs.items():
                if o.responsible != session:
                    continue
                if (o.needs_off or o.on_doubt() or told.get(ch) != o.activation.gen or not (clean or keep)
                        or ch in in_block):
                    mine.append(ch)
                else:
                    o.activation = None         # left on on purpose, by a program that knew: nobody answers for it,
                    if self._snapshot is not None and self._snapshot.session != session:    # and another one's block
                        self._snapshot.switched_off.pop(ch, None)                           # has no part in it
                        self._snapshot.energised.pop(ch, None)
            if s is not None:
                s.state = "ended"               # forgotten once it answers for nothing (`_reap_sessions_locked`)
        if not mine:
            return []
        log.warning("%s: the service switched off %s for %s", self.instrument_id, ", ".join(mine), self._who(session))
        results = []
        for ch in mine:
            with self._lock:
                still = self._still_answers(self._outputs[ch], session, _ANY)
            if still:
                results.append(self._switch_off_verified(ch))
        return self._as_last_read(results)

    def _run_override(self, job: _Job, session: str, target: str, channels: list[str], why: str,
                      admitted: int) -> OverrideResult:
        log.warning("%s: %s", self.instrument_id, why)
        results = tuple(self._as_last_read([self._switch_off_verified(ch) for ch in channels]))
        with self._lock:
            open_ = tuple(o.channel for o in self._outputs.values()
                          if o.responsible == target and o.answered()
                          or o.off is not None and o.off.exempt != session)
            me = self._sessions.get(session)
            refusal = ("" if self._epoch == admitted else f"it changed after the override was asked for "
                       f"({self._last_change})")
            if job.abandoned:
                refusal = "whoever asked for it stopped waiting"
            elif job.deadline is not None and time.perf_counter() >= job.deadline:
                refusal = "its time ran out"
            elif open_:
                refusal = f"{', '.join(open_)} must be confirmed off first"
            elif self._pending_stops or self._latched:
                refusal = "a Safe State came first"
            elif me is None or not me.alive or self._controller is not None:
                refusal = refusal or "somebody else has it now"
            granted = not refusal
            if granted:
                self._controller = session
                if me is not None:
                    me.ended_why = None
            t = self._sessions.get(target)
            name = t.name if t is not None else target
            job.outcome = OverrideResult(name, results, Auth(session, self._epoch), granted, open_, refusal)
            return job.outcome


__all__ = ["ApplyResult", "Auth", "EngineStatus", "OutputEngine", "OutputView", "OverrideResult", "PreserveReport",
           "StopResult"]
