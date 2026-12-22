"""The Python API of a power supply or electronic load: `SupplyDriver` and `LoadDriver`.

Every decision is the output engine's. A real instrument is reached only through the MetriDeck service (which is
started if it is not running); a simulated one (`fake=True`) gets an engine of its own in this process, on a
simulator with virtual time. Both go through the same backend interface, so a script cannot tell them apart.

What a script decides, it decides when it calls: each call carries the authorization of that moment. A Safe State,
somebody else's OFF or a change of control since is refused (`SafeStateLatched`, `ControlEnded`, ...), never
worked around."""
from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Iterable, Iterator
from typing import Any

from ..drivers.protocols import LoadReading, Measurement, OutputState, PowerReading, SafeStateResult
from ..drivers.scpi_profile import LOAD_INPUT, ScpiProfile
from ..errors import DsoError, SafeStateError, SafeStateLatched, StaleDecision
from .client import NOW, OneEnd, OutputClient, SeenViews, left_open
from .engine import ApplyResult, Auth, EngineStatus, OutputEngine, OutputView, PreserveReport, StopResult
from .profile import compiled
from .sim import SimInstrument

log = logging.getLogger(__name__)

SUPPLY, LOAD = "power_stimulus", "electronic_load"


def is_protected(profile: ScpiProfile) -> bool:
    """A supply or load: switched only through an output engine."""
    return profile.archetype in (SUPPLY, LOAD)


# ---- backends ---------------------------------------------------------------------------------------------
class _VirtualClock:
    """Time for a simulated instrument: settle times pass at once."""

    def __init__(self) -> None:
        self.now = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.now += max(0.0, float(seconds))


class LocalBackend(SeenViews):
    """An engine of its own, in this process (a simulated instrument). The same calls as `OutputClient`."""

    def __init__(self, engine: OutputEngine, *, name: str, keep_outputs_on: bool = False,
                 owns_engine: bool = True, pid: int | None = None) -> None:
        """`owns_engine`: closing this ends the engine too (else other sessions go on using it). `pid`: the
        program this session is (this one by default)."""
        self.engine = engine
        self._owns = owns_engine
        self.session = engine.open_session(name, pid=os.getpid() if pid is None else int(pid),
                                           keep_outputs_on=keep_outputs_on)
        self._start_seen(engine.view())
        self.client_id: int | None = None
        self.lost = False
        self.transition: tuple[str, int, int] | None = None    # the epoch change the last OFF or release made
        self._end = OneEnd(engine.instrument_id, lambda: not engine.in_callback())

    def _moved(self, moved) -> None:
        self.transition = None if not moved else (self.engine.incarnation, moved[0], moved[1])

    def _auth(self, auth: Auth | str | None) -> Auth:
        if auth == NOW:
            return self.engine.auth(self.session)
        return self.auth if auth is None else auth

    def _result(self, result: ApplyResult) -> ApplyResult:
        self._moved(result.moved)
        if result.view is not None:
            self._seen(result.view)     # in order with every other view (see `OutputClient._result`)
        return self._received(result)

    def _received(self, answer: Any) -> Any:
        """What the engine answered has reached the program: it acknowledges every ON it says (as `OutputClient`
        does through the service)."""
        if answer.on:
            self.engine.acknowledge_on(self.session, answer.on)
        return answer

    def view(self) -> EngineStatus:
        return self._seen(self.engine.view())

    def status(self, *, measure: bool = True) -> EngineStatus:
        return self._seen(self.engine.status(self.session, measure=measure))

    def query(self, cmd: str) -> str:
        return self.engine.query(self.session, cmd)

    def apply(self, channel: str, *, auth: Auth | str | None = None, **kw: Any) -> ApplyResult:
        self.transition = None
        return self._result(self.engine.apply(self.session, self._auth(auth), channel, **kw))

    def apply_load(self, *, auth: Auth | str | None = None, **kw: Any) -> ApplyResult:
        self.transition = None
        return self._result(self.engine.apply_load(self.session, self._auth(auth), **kw))

    def safe_state(self, *, request_id: str | None = None) -> StopResult:
        stop = self.engine.safe_state(self.session, request_id=request_id)
        self._seen(self.engine.view())
        return stop

    def rearm(self, revision: int, *, incarnation: str | None = None) -> Auth:
        if incarnation is not None and incarnation != self.engine.incarnation:
            raise StaleDecision(f"{self.engine.instrument_id}: it was restarted since you looked: look again")
        return self._adopt(self.engine.rearm(self.session, revision), self.engine.incarnation)

    def acknowledge_off(self, channel: str, *, generation: int | None = None,
                        incarnation: str | None = None) -> None:
        if generation is not None and not incarnation:
            raise ValueError("a confirmation about a given OFF (generation) must also say which engine it was seen on "
                             "(incarnation): an OFF's number on another engine is another OFF")
        if generation is None:
            generation = self.last_view.output(channel).off_generation
            incarnation = incarnation or self.last_view.incarnation
        self.engine.acknowledge_off(self.session, channel, generation=generation,
                                    expected_incarnation=incarnation)

    def release(self) -> bool:
        released, moved = self.engine.release_control(self.session)
        self._moved(moved)
        return released

    def set_keep_outputs_on(self, keep: bool) -> None:
        self.engine.set_keep_outputs_on(self.session, keep)

    def override(self, *, expected_controller: str, expected_epoch: int, incarnation: str | None = None):
        result = self.engine.override(self.session, expected_controller=expected_controller,
                                      expected_epoch=expected_epoch, expected_incarnation=incarnation)
        self._adopt(result.auth, self.engine.incarnation)
        return result

    def begin_preserve(self, auth: Auth | str | None = None) -> str:
        return self.engine.begin_preserve(self.session, self._auth(auth))

    def finish_preserve(self, handle: str, *, normal: bool) -> PreserveReport:
        return self._received(self.engine.finish_preserve(self.session, handle, normal=normal))

    def close(self, *, clean: bool = True) -> list[SafeStateResult]:
        """As `OutputClient.close`: closed again, it says what the first close did."""
        def end() -> list[SafeStateResult]:
            try:
                return self.engine.end_session(self.session, clean=clean)
            finally:
                if self._owns:
                    self.engine.close()
        return self._end.once(end)

    def abort(self) -> None:
        self.close(clean=False)


# ---- the drivers --------------------------------------------------------------------------------------------
class OutputDriver:
    """What a supply and a load have in common. Use `SupplyDriver` or `LoadDriver` (`open_output_driver`)."""

    def __init__(self, profile: ScpiProfile, backend: Any, *, sim: SimInstrument | None = None,
                 instrument_id: str | None = None, reopen: Any = None) -> None:
        self.profile = profile
        self.protected = compiled(profile)
        self._backend = backend
        self.sim = sim                              # the simulated instrument, for `fake=True`
        self.instrument_id = instrument_id
        self._reopen = reopen
        self._lock = threading.RLock()
        self._refused = False                       # see `refuse_to_switch_on`
        self._renew = False                         # see `regain_control`
        self._keep = False
        self._closed = False
        self._unsure: set[str] = set()              # outputs whose last look may be out of date (a failed change)
        self._changing: dict[str, int] = {}         # outputs with a change on its way: the last look is old
        self._changing_lock = threading.Lock()
        self.last_stop: StopResult | None = None
        self.last_preserved: PreserveReport | None = None       # what the last `preserved()` block's end did
        self.identity: str = self._backend.last_view.identity or ""
        self.reading_fields: tuple[str, ...] = profile.to_model_description().readings

    # ---- state ----------------------------------------------------------------------------------------
    @property
    def session(self) -> str:
        return self._backend.session

    @property
    def auth(self) -> Auth:
        return self._backend.auth

    @property
    def transport(self) -> Any:
        """For code that asked the old driver's connection for its `client_id`."""
        return self._backend

    @property
    def transition(self) -> tuple[str, int, int] | None:
        """`(incarnation, before, after)`: the epoch change this driver's last OFF or release made itself."""
        return getattr(self._backend, "transition", None)

    @property
    def link_lost(self) -> bool:
        """The connection to the service is gone: `reconnect()` opens a new session."""
        return bool(self._backend.lost)

    @property
    def keep_outputs_on(self) -> bool:
        return self._keep

    @keep_outputs_on.setter
    def keep_outputs_on(self, keep: bool) -> None:
        self._keep = bool(keep)
        if not self._closed:
            self._backend.set_keep_outputs_on(self._keep)

    def view(self) -> EngineStatus:
        """What the service knows now, without asking the instrument."""
        view = self._backend.view()
        self._unsure.clear()
        return view

    @contextlib.contextmanager
    def _change(self, channels: Iterable[str]) -> Iterator[None]:
        """A change of these outputs is on its way: until it is done and looked at again, what was seen of them
        before no longer counts (`output_state` says they may be on)."""
        channels = list(channels)
        with self._changing_lock:
            for ch in channels:
                self._changing[ch] = self._changing.get(ch, 0) + 1
        try:
            yield
        finally:
            self._look_after(channels)          # what is known now, for `output_state`, whatever came of it
            with self._changing_lock:
                for ch in channels:
                    self._changing[ch] -= 1
                    if not self._changing[ch]:
                        del self._changing[ch]

    def _look_after(self, channels: Iterable[str]) -> None:
        """After a change: what the engine knows now. If that cannot be had, the last look at these outputs no
        longer counts (`output_state` says they may be on)."""
        try:
            self.view()
        except Exception:  # noqa: BLE001 - the change's own outcome is what the caller gets
            self._unsure.update(channels)

    @property
    def last_view(self) -> EngineStatus:
        """The last look (`view()`, `status()` or an operation), without asking anybody."""
        return self._backend.last_view

    def status(self, *, measure: bool = True) -> EngineStatus:
        """Ask the instrument: output states and (with `measure`) settings and readings."""
        status = self._backend.status(measure=measure)
        self._unsure.clear()
        return status

    def _read(self, channel: str) -> OutputView:
        """Ask the instrument; an error in doing so is raised (what is known stays in `output_state`)."""
        status = self.status(measure=True)
        if status.error:
            raise DsoError(status.error)
        return status.output(channel)

    def _output(self, channel: str) -> OutputView:
        return self._backend.last_view.output(self._channel(channel))

    def output_state(self, channel: str = LOAD_INPUT) -> OutputState:
        """What is known of one output from the last look (`view()`, `status()` or an operation)."""
        o = self._output(channel)
        with self._changing_lock:
            changing = o.channel in self._changing
        if changing or o.channel in self._unsure:
            return OutputState(on=None, confirmed_at=None, last_on=None, may_be_on=True)
        on = {"on": True, "off": False}.get(o.state)
        may_be_on = on is not False and (o.last_command is True or o.needs_off or o.uncertain)
        return OutputState(on=on, confirmed_at=None, last_on=on, may_be_on=bool(may_be_on))

    def last_command(self, channel: str = LOAD_INPUT) -> bool | None:
        return self._output(channel).last_command

    def can_report(self, channel: str = LOAD_INPUT) -> bool:
        return self.protected.reportable(self._channel(channel))

    def _channel(self, channel: str) -> str:
        ch = str(channel).strip()
        for known in self.protected.outputs:
            if known.casefold() == ch.casefold():
                return known
        raise ValueError(f"unknown channel {channel!r} for {self.profile.display_name} "
                         f"(valid: {', '.join(self.protected.outputs)})")

    def snapshot(self) -> dict[str, str]:
        """Settings for logging and library metadata (from one look at the instrument)."""
        out: dict[str, str] = {"Model": self.profile.display_name}
        try:
            status = self.status(measure=True)
        except DsoError:
            return out
        for o in status.outputs:
            if o.channel == LOAD_INPUT:
                if o.mode:
                    out["Mode"] = o.mode
                if o.state != "unknown":
                    out["Input"] = o.state
                continue
            if o.v_set is not None:
                out[f"{o.channel} V set"] = f"{o.v_set:g} V"
            if o.i_set is not None:
                out[f"{o.channel} I limit"] = f"{o.i_set:g} A"
            if o.state != "unknown":
                out[f"{o.channel} output"] = o.state
        return out

    def read_measurements(self, fields: Iterable[str] | None = None) -> dict[str, Measurement]:
        """Readings by name: `CH1.voltage`, `CH1.current` for a supply; `voltage`, `current`, `power` for a load.
        One look at the instrument for all of them."""
        status = self.status(measure=True)
        if status.error:
            raise DsoError(status.error)
        values: dict[str, Measurement] = {}
        for o in status.outputs:
            if o.channel == LOAD_INPUT:
                mode = o.mode or ""
                power = o.p_meas if o.p_meas is not None else (
                    None if o.v_meas is None or o.i_meas is None else o.v_meas * o.i_meas)
                values.update(voltage=Measurement(o.v_meas, unit="V", mode=mode),
                              current=Measurement(o.i_meas, unit="A", mode=mode),
                              power=Measurement(power, unit="W", mode=mode))
            elif o.settable:
                values[f"{o.channel}.voltage"] = Measurement(o.v_meas, unit="V", mode="DC V")
                values[f"{o.channel}.current"] = Measurement(o.i_meas, unit="A", mode="DC A")
        if fields is None:
            return values
        return {name: values[name] for name in fields if name in values}

    def identify(self) -> str:
        return self._backend.query("*IDN?")

    def query(self, cmd: str) -> str:
        """One of the profile's own queries (nothing else is accepted)."""
        return self._backend.query(cmd)

    # ---- deciding -------------------------------------------------------------------------------------
    def _decision(self, on: bool | None, auth: Auth | None = None, renew: bool | None = None) -> dict[str, Any]:
        """`auth`: decided on what was known then (a person's click on what was shown); else now."""
        if on and self._refused:
            raise SafeStateLatched(f"{self.profile.display_name}: switching on is refused here for now")
        regain, self._renew = self._renew, False
        return {"auth": NOW if auth is None else auth, "renew": regain if renew is None else bool(renew)}

    def refuse_to_switch_on(self, refuse: bool) -> None:
        """Refuse every ON from this driver until told otherwise (the engine's latch does the rest)."""
        self._refused = bool(refuse)

    def regain_control(self) -> None:
        """The next change goes on although somebody else switched an output off since: only for something a
        person has asked for anew. A Safe State still needs `rearm()`."""
        self._renew = True

    def release_control(self) -> bool:
        """Let other programs change it while this one stays connected. False: something this driver switched
        on may still be on, so it keeps control."""
        return self._backend.release()

    def override(self, *, expected_controller: str, expected_epoch: int, incarnation: str | None = None):
        """Take control from exactly the program seen in control at `expected_epoch` (of the engine
        `incarnation`, if given): what it switched on goes off first, and control is handed over only once all of
        it is confirmed off (`result.granted`). `StaleDecision` if anything changed since."""
        result = self._backend.override(expected_controller=expected_controller, expected_epoch=expected_epoch,
                                        incarnation=incarnation)
        with contextlib.suppress(DsoError):
            self._backend.view()
        return result

    # ---- Safe State -----------------------------------------------------------------------------------
    def safe_state(self) -> list[SafeStateResult]:
        """Every output OFF now, whoever controls it, on a connection of its own. Raises `SafeStateError` if an
        output may still be on. Until `rearm()`, nothing is switched on or changed (by anyone)."""
        stop = self._backend.safe_state()       # and what is known now, for `output_state`
        self.last_stop = stop
        results = list(stop.results)
        failed = [r for r in results if r.outcome == "failed"]
        if failed:
            raise SafeStateError(f"{self.profile.display_name}: " + "; ".join(
                f"{r.channel} may still be ON ({r.detail})" for r in failed), results)
        return results

    emergency_off = safe_state

    def urgent_off(self) -> StopResult:
        """The Safe State request alone, from any thread, while another call of this driver may be waiting (it
        goes on a connection of its own). Raises nothing for an output that failed: see the result."""
        stop = self._backend.safe_state()
        self.last_stop = stop
        return stop

    def rearm(self, revision: int | None = None, *, incarnation: str | None = None) -> None:
        """Allow changes again after a Safe State: the latest one, or `revision` (it must be the latest, on the
        engine `incarnation` if given)."""
        if revision is None:
            view = self.view()
            revision, incarnation = view.stop_revision, view.incarnation
        self._backend.rearm(int(revision), incarnation=incarnation)

    def acknowledge_off(self, channel: str, *, generation: int | None = None,
                        incarnation: str | None = None) -> None:
        """Say, having looked, that an output only a person can confirm is off (after OFF was sent to it): one
        that cannot report itself, or whose report contradicted an ON. `generation`: of the OFF looked at
        (`OutputView.off_generation`) on the engine `incarnation` (`EngineStatus.incarnation`), by default the
        one in the last view; refused if another OFF was asked for since, or on another engine."""
        self._backend.acknowledge_off(self._channel(channel), generation=generation, incarnation=incarnation)

    # ---- preserved() ----------------------------------------------------------------------------------
    @contextlib.contextmanager
    def preserved(self) -> Iterator["OutputDriver"]:
        """Settings and outputs as they were, after the block: every output in scope OFF, every setting back and
        verified, and (after a normal end) ON again for what was on. An output switched off in the block stays
        off. After a Safe State or a change of control in the block, nothing is restored. Blocks do not nest. What
        was deliberately left, such as an output only a person can confirm off, is logged as a warning, and is in
        `last_preserved` (`notes`)."""
        handle = self._backend.begin_preserve(NOW)
        try:
            yield self
        except BaseException:
            try:
                with self._change(self.protected.outputs):
                    report = self._backend.finish_preserve(handle, normal=False)
                self._say_preserved(report, *report.errors)
            except Exception:  # noqa: BLE001 - the block's own exception is what the caller gets
                log.exception("%s: restoring after the block failed", self.profile.display_name)
            raise
        with self._change(self.protected.outputs):
            report = self._backend.finish_preserve(handle, normal=True)
        self._say_preserved(report)
        if report.errors:
            raise DsoError(f"{self.profile.display_name}: " + "; ".join(report.errors))

    def _say_preserved(self, report: PreserveReport, *errors: str) -> None:
        self.last_preserved = report
        for line in (*errors, *report.notes):
            log.warning("%s: %s", self.profile.display_name, line)

    # ---- the end --------------------------------------------------------------------------------------
    def reconnect(self) -> None:
        """A new session after the connection was lost (the old one ended abnormally: what it switched on was
        switched off unless `keep_outputs_on`), or after this driver was closed: it is open again, and to be closed
        again."""
        if self._reopen is None:
            raise DsoError(f"{self.profile.display_name}: this connection cannot be opened again")
        with self._lock:
            with contextlib.suppress(Exception):
                self._backend.abort()
            self._backend = self._reopen()
            self._closed = False                # from here on this session is this driver's to end
            if self._keep:
                self._backend.set_keep_outputs_on(True)

    def close(self, *, clean: bool = True) -> list[SafeStateResult]:
        """End the session. `clean` (the default): what was left on stays on, on purpose. Otherwise it is
        switched off, unless `keep_outputs_on`. Returns what was switched off, and how that went; closed again, it
        returns (or raises) the same."""
        with self._lock:
            self._closed = True
            backend = self._backend
        return backend.close(clean=clean)       # (not under the lock: `abandon` waits for nothing)

    def abandon(self) -> None:
        """Drop the connection as a crash would, also while it is being closed."""
        with self._lock:
            self._closed = True
            backend = self._backend
        backend.abort()

    def __enter__(self) -> "OutputDriver":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        # an exception in the block is an abnormal end: what this program switched on goes off (unless kept)
        if exc_type is not None and self._closed:
            return                          # closed in the block, which said how that went: its exception counts
        for line in left_open(self.close(clean=exc_type is None)):      # (`with` drops what `close` returns)
            log.warning("%s: %s", self.profile.display_name, line)


class SupplyDriver(OutputDriver):
    """A programmable DC power supply."""

    @property
    def channels(self) -> tuple[str, ...]:
        return self.profile.channels

    def apply_output(self, channel: str, *, volts: float | None = None, amps: float | None = None,
                     on: bool | None = None, auth: Auth | None = None, renew: bool | None = None,
                     expect_volts: float | None = None, expect_amps: float | None = None) -> ApplyResult:
        """Settings and switch together, in an order that is safe while the output is live. `auth`: decided on
        what was known then (refused if anything changed since); `renew`: a new decision after losing control.
        `expect_volts`, `expect_amps`: the settings an ON was decided on (refused at any others)."""
        ch = self._channel(channel)
        expect = {k: v for k, v in (("expect_volts", expect_volts), ("expect_amps", expect_amps)) if v is not None}
        with self._change([ch]):
            return self._backend.apply(ch, volts=volts, amps=amps, on=on, **expect,
                                       **self._decision(on, auth, renew))

    def set_voltage(self, channel: str, volts: float) -> None:
        self.apply_output(channel, volts=volts)

    def set_current(self, channel: str, amps: float) -> None:
        self.apply_output(channel, amps=amps)

    def set_output(self, channel: str, on: bool) -> None:
        self.apply_output(channel, on=bool(on))

    def read_output(self, channel: str) -> PowerReading:
        ch = self._channel(channel)
        o = self._read(ch)
        power = o.p_meas
        if power is None and o.v_meas is not None and o.i_meas is not None:
            power = o.v_meas * o.i_meas
        return PowerReading(ch, o.v_meas, o.i_meas, power, {"on": True, "off": False}.get(o.state),
                            o.v_set, o.i_set)


class LoadDriver(OutputDriver):
    """A programmable DC electronic load: one input."""

    channels: tuple[str, ...] = (LOAD_INPUT,)

    def apply_input(self, *, mode: str | None = None, level: float | None = None, on: bool | None = None,
                    expected_mode: str | None = None, auth: Auth | None = None,
                    renew: bool | None = None, expect_level: float | None = None) -> ApplyResult:
        """Mode, level and switch together, in an order that is safe while the input is live. `expected_mode`: a
        level alone is meant for this mode, and refused if the load is in another; with `expect_level`, what an
        ON was decided on (refused at any other)."""
        kw: dict[str, Any] = {} if expected_mode is None else {"expected_mode": expected_mode}
        if expect_level is not None:
            kw["expect_level"] = expect_level
        with self._change([LOAD_INPUT]):
            return self._backend.apply_load(mode=mode, level=level, on=on, **kw, **self._decision(on, auth, renew))

    def set_mode(self, mode: str) -> None:
        self.apply_input(mode=mode)

    def set_level(self, value: float, *, mode: str | None = None) -> None:
        self.apply_input(mode=mode, level=value)

    def set_input(self, on: bool) -> None:
        self.apply_input(on=bool(on))

    def read_input(self) -> LoadReading:
        o = self._read(LOAD_INPUT)
        power = o.p_meas
        if power is None and o.v_meas is not None and o.i_meas is not None:
            power = o.v_meas * o.i_meas
        return LoadReading(o.v_meas, o.i_meas, power, {"on": True, "off": False}.get(o.state), o.mode or "",
                           o.level)


# ---- opening ------------------------------------------------------------------------------------------------
def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on") if not isinstance(value, bool) else value


def open_output_driver(profile: ScpiProfile, endpoint: str | None = None, *, fake: bool = False,
                       timeout_ms: int = 3000, options: dict[str, Any] | None = None,
                       instrument_id: str | None = None, name: str | None = None) -> OutputDriver:
    """A `SupplyDriver` or `LoadDriver`. A real one only through the service, by its registered name."""
    opts = dict(options or {})
    keep = _truthy(opts.get("keep_outputs_on", False))
    cls = SupplyDriver if profile.archetype == SUPPLY else LoadDriver
    name = name or "python"
    if fake:
        sim = SimInstrument(profile)
        clock = _VirtualClock()

        def local() -> LocalBackend:
            engine = OutputEngine(compiled(profile), sim.connect, instrument_id=instrument_id or profile.id,
                                  clock=clock, sleep=clock.sleep)
            return LocalBackend(engine, name=name, keep_outputs_on=keep)
        drv = cls(profile, local(), sim=sim, instrument_id=instrument_id, reopen=local)
        drv._keep = keep
        return drv
    if opts.get("direct"):
        raise DsoError(f"{profile.display_name} is a power supply or load: it is switched only through the "
                       "MetriDeck service, never directly")
    if not instrument_id:
        raise DsoError(f"{profile.display_name} is a power supply or load, used only through the MetriDeck service: "
                       "register it first (metrideck instruments add NAME --model "
                       f"{profile.id} --address {endpoint or 'ADDRESS'}), then open it by that name")
    from ..instruments.registry import normal_endpoint
    from ..service import launch

    registered = normal_endpoint(endpoint, connection=profile.connection, default_port=profile.default_port)
    expect = {"model": profile.id, "endpoint": registered}

    def remote() -> OutputClient:
        launch.ensure_service()
        found = launch.service_entry(instrument_id, model=profile.id, endpoint=registered)
        if found is None:
            raise DsoError(f"the running MetriDeck service does not have '{instrument_id}': it may have been "
                           "registered after the service started (metrideck service --stop, then try again)")
        return OutputClient.connect(found[0], instrument_id, name=name,
                                    timeout_ms=int(opts.get("timeout_ms", timeout_ms)), keep_outputs_on=keep,
                                    expect=expect)
    drv = cls(profile, remote(), instrument_id=instrument_id, reopen=remote)
    drv._keep = keep
    return drv


__all__ = ["LoadDriver", "LocalBackend", "OutputDriver", "SupplyDriver", "is_protected", "open_output_driver"]
