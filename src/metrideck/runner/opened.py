"""The instruments of a run: opened once each, whatever number of roles they have, read, switched, and switched off again.

There is no safety mechanism here. Supplies and loads are switched by their output engine and boards by their controller, as
for any other program. This only remembers what the run has switched, so that it can end with everything off."""
from __future__ import annotations

import contextlib
import logging
import math
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from .. import bench_safe_state, open_instrument
from .. import hardware as hw
from ..auxio.driver import IoDriver
from ..datalog.sources import FlukeSource
from ..drivers.loader import REGISTRY
from ..errors import DsoError, NoTrigger, Preempted, SafeStateError, ScopeBusy
from ..instruments.fluke import Fluke123
from ..instruments.fluke.profiles import PROFILES as FLUKES
from ..instruments.fluke.scopemeter import FlukeScopeMeter
from ..instruments.openlcr.driver import OpenLCR
from ..instruments.scpi_scopes import ScpiScopeBase
from ..outputs.driver import LoadDriver, OutputDriver, SupplyDriver
from ..records.run_record import OutputRecord, RoleRecord
from ..scope import PANEL_KEYS, Scope, _hold_for, sample_item
from ..waveform import Capture
from .bind import BoundRole

log = logging.getLogger(__name__)

NAME = "metrideck run"                      # what other programs see
WAIT_S = 10.0                               # for another program to finish with an instrument
_ASK_AGAIN_S = 0.1                          # whether a scope has triggered, or whether the run is to stop meanwhile
_STEP_OF_A_DIV = 0.1                        # so exactly the Hantek takes a level or an offset
_GENERATOR_STEP_V = 0.01
_KEEP_UP_S = 0.25                           # simulated: at least so often a board hears from us
_FROM_RESULT = {"confirmed": "off", "unconfirmed": "unconfirmed", "failed": "may_be_on"}
Pause = Callable[[float], None]


@dataclass(frozen=True)
class Got:
    """What a reading said. `value` None: `why`."""

    value: float | str | None
    unit: str | None = None
    why: str = ""
    at: float | None = None                 # when it was read, if it is not new; on any clock
    lost: bool = False                      # there is no contact with the instrument


@dataclass(frozen=True)
class Opening:
    """How real instruments are opened. `cancel`, `on_socket`: to give it up, as in `RemoteTransport.connect`. `on_wait`:
    another program has one, in words."""

    cancel: threading.Event | None = None
    on_socket: Callable[[socket.socket], None] | None = None
    on_wait: Callable[[str], None] = lambda _text: None


class Scene(Protocol):
    """What simulated instruments read (`faults.Scene`)."""

    def read(self, name: str, got: Got) -> Got: ...


class Opened:
    """One instrument, and what it is asked by the steps. `has_switched`: it may have something to be switched off."""

    has_switched = False

    def __init__(self, bound: BoundRole, driver: Any) -> None:
        self.bound, self.driver = bound, driver
        self.roles = [bound]
        self.lock = threading.RLock()                       # (a guard reads it from a thread of its own)
        self.closed = False

    def who(self) -> dict[str, str]:
        """`identity`, `serial`, `firmware`, as far as it says."""
        identity = self.driver.identity
        words = [word.strip() for word in str(identity).split(",")]
        serial, firmware = (words[2], words[3]) if len(words) == 4 else ("", "")
        return {"identity": str(identity), "serial": serial, "firmware": firmware}

    def read(self, bound: BoundRole, name: str, pause: Pause) -> Got:
        m = self.driver.read_measurements([name])[name]
        return Got(None, m.unit or None, "overload" if m.overload else "no reading") if m.value is None or m.overload else \
            Got(float(m.value), m.unit or None)

    def look(self, bound: BoundRole, name: str) -> Got:
        """The same for a guard."""
        return self.read(bound, name, lambda _seconds: None)

    def locked(self) -> str:
        """Not empty: a Safe State has locked it."""
        return ""

    def lost(self) -> str:
        """Not empty: the run has switched something here, and does not control it any more: what it has switched on is not
        on any more, or not for long."""
        return ""

    def taken(self) -> str:
        """Not empty: another program controls it, so the run could change nothing here."""
        return ""

    def gone_off(self) -> str:
        """Not empty: what the run has on is off, and the run has not switched it off. The instrument is asked. Raises
        `DsoError` if it does not say."""
        return ""

    @property
    def service_lost(self) -> bool:
        """The connection is gone because the service is: a new service can switch off what was left on."""
        return bool(getattr(self.driver, "service_lost", None))

    def connected_again(self, driver: Any) -> None:
        """To a service that was started again."""
        self.driver = driver

    def switch_off(self) -> list[OutputRecord]:
        """Everything that the run has switched on and that is not confirmed off yet. It does not raise."""
        return []

    def close(self, *, clean: bool) -> None:
        self.driver.close()


# ---- what is switched ------------------------------------------------------------------------------------------
class SupplyOrLoad(Opened):
    driver: OutputDriver

    def __init__(self, bound: BoundRole, driver: OutputDriver) -> None:
        super().__init__(bound, driver)
        self._switched: dict[str, str] = {}                 # output -> its name in the record
        self._said: dict[str, dict[str, Any]] = {}          # output -> what it said that it was set to, right after that
        self._on: set[str] = set()                          # outputs that are on, as far as the run knows

    @property
    def has_switched(self) -> bool:                         # type: ignore[override]
        return bool(self._switched)

    def set(self, bound: BoundRole, settings: Mapping[str, Any]) -> None:
        """Settings first. An ON then names those that the instrument has, as it said itself: if anybody has changed them
        since, it is refused."""
        channel = bound.channel if isinstance(self.driver, SupplyDriver) else "input"
        assert channel is not None
        wanted = {key: value for key, value in settings.items() if key != "on"}
        on = settings.get("on")
        if on:                                              # (before anything is sent: from now on it is looked after)
            self._switched[channel] = f"{bound.role.name}.{bound.channel}" if bound.channel else bound.role.name
        if on is False:
            self._on.discard(channel)
            self._apply(channel, on=False, **wanted)
            return
        if wanted:
            self._apply(channel, **wanted)
        if on:
            now = self.driver.status(measure=False)
            if now.error:
                raise DsoError(now.error)
            out = now.output(channel)
            expect: dict[str, Any] = {}
            if out.on_checkable:
                expect = {"expect_volts": out.v_set, "expect_amps": out.i_set} if isinstance(self.driver, SupplyDriver) else \
                    {"expected_mode": out.mode, "expect_level": out.level}
                self._still_the_plans(channel, out)
            self._apply(channel, on=True, **expect)
            self._on.add(channel)

    def _apply(self, channel: str, **change: Any) -> None:
        if isinstance(self.driver, SupplyDriver):
            out = self.driver.apply_output(channel, **change).output
            set_now = {"volts": out.v_set, "amps": out.i_set}
        else:
            assert isinstance(self.driver, LoadDriver)
            out = self.driver.apply_input(**change).output
            set_now = {"mode": out.mode, "level": out.level}
        self._said.setdefault(channel, {}).update(
            {key: value for key, value in set_now.items() if key in change and value is not None})

    def _still_the_plans(self, channel: str, out: Any) -> None:
        now = {"volts": out.v_set, "amps": out.i_set, "mode": out.mode, "level": out.level}
        for key, value in self._said.get(channel, {}).items():
            if now[key] is not None and now[key] != value:
                raise DsoError(f"{self.bound.instrument} {channel} has {key} {now[key]}, not the {value} that the plan has set: "
                               "somebody has changed it. It was not switched on")

    def locked(self) -> str:
        view = self.driver.view()
        return f"{self.bound.instrument} is locked after a Safe State" if view.latched or view.pending_stops else ""

    def lost(self) -> str:
        view = self.driver.view()
        if not self.has_switched or view.controller == self.driver.session:
            return ""
        return f"{_not_ours(self)}{f': {view.controller_name} has it' if view.controller_name else ''}"

    def taken(self) -> str:
        return _controlled_by_another(self)

    def gone_off(self) -> str:
        if not self._on:
            return ""
        now = self.driver.status(measure=False)
        if now.error:
            raise DsoError(now.error)
        # (one that cannot report itself is never `off`, and nobody can know)
        return next((_is_off(self._switched[ch]) for ch in sorted(self._on) if now.output(ch).state == "off"), "")

    def switch_off(self) -> list[OutputRecord]:
        return [self._off(channel, name) for channel, name in self._switched.items()]

    def _off(self, channel: str, name: str) -> OutputRecord:
        trouble = ""
        try:
            out = self.driver.view().output(channel)
            if out.state != "off" or out.needs_off or out.uncertain:
                out = (self.driver.apply_output(channel, on=False) if isinstance(self.driver, SupplyDriver) else
                       self.driver.apply_input(on=False)).output       # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - whatever it is, the other outputs go off, too
            trouble = str(exc) or type(exc).__name__
            try:
                out = self.driver.view().output(channel)
            except Exception:  # noqa: BLE001
                return OutputRecord(name, "may_be_on", trouble)
        if out.state == "off" and not out.needs_off and not out.uncertain:
            return OutputRecord(name, "off")
        if out.needs_word() and out.last_command is False and not out.uncertain:
            return OutputRecord(name, "unconfirmed", "it was switched off. It says so, but it said the same when it was "
                                "told to go on: look at it" if out.contradicted else
                                "it was switched off, and cannot report itself: look at it")
        return OutputRecord(name, "may_be_on", trouble or f"it says {out.state}")

    def safe_state(self) -> None:
        self.driver.safe_state()

    def close(self, *, clean: bool) -> None:
        self.driver.close(clean=clean)


class Board(Opened):
    driver: IoDriver

    def __init__(self, bound: BoundRole, driver: IoDriver) -> None:
        super().__init__(bound, driver)
        self._changed_before = False                        # on a connection that is gone
        self._away: set[str] = set()                        # outputs that the run has set to something else than their safe value

    @property
    def has_switched(self) -> bool:                         # type: ignore[override]
        return self._changed_before or self.driver.has_changed

    def connected_again(self, driver: IoDriver) -> None:
        self._changed_before = self.has_switched
        super().connected_again(driver)

    def who(self) -> dict[str, str]:
        profile = self.driver.profile
        return {"identity": f"{profile.display_name}, description {profile.fingerprint}", "serial": "", "firmware": ""}

    def read(self, bound: BoundRole, name: str, pause: Pause) -> Got:
        found = self.driver.read(name)
        if found.fault is not None or found.value is None:
            return Got(None, found.unit or None, f"fault: {found.fault}" if found.fault else "not read yet")
        return Got(found.value if isinstance(found.value, str) else float(found.value), found.unit or None)

    def look(self, bound: BoundRole, name: str) -> Got:
        """What is known of it: it is read all the time anyway."""
        view = self.driver.view()
        if view.contact != "open":
            return Got(None, why="no contact with the board", lost=True)
        found = next((reading for reading in view.inputs if reading.channel == name), None)
        if found is None:
            out = view.output(name)
            if out.state == "unknown" or out.value is None:
                return Got(None, out.unit or None, "the board does not say what it is")
            return Got(out.value if isinstance(out.value, str) else float(out.value), out.unit or None)
        if found.fault is not None or found.value is None:
            return Got(None, found.unit or None, f"fault: {found.fault}" if found.fault else "not read yet", lost=found.fault == "stale")
        return Got(found.value if isinstance(found.value, str) else float(found.value), found.unit or None, at=found.at)

    def set(self, outputs: Mapping[str, float | str]) -> dict[str, float | str]:
        """What the board then reads back, or was told."""
        found = {}
        for name, value in outputs.items():
            self._away.discard(name)
            found[name] = self.driver.set(name, value)
            if value != self.driver.profile.outputs[name].safe:
                self._away.add(name)
        return found

    def locked(self) -> str:
        return f"{self.bound.instrument} is locked after a Safe State" if self.driver.view().latched else ""

    def lost(self) -> str:
        view = self.driver.view()
        if not self.has_switched or view.controller == self.driver.session:
            return ""
        return f"{_not_ours(self)}{f': {view.note}' if view.note else ''}".rstrip(".")

    def taken(self) -> str:
        return _controlled_by_another(self)

    def gone_off(self) -> str:
        """The service reads the board all the time, so it knows already."""
        if not self._away:
            return ""
        view = self.driver.view()
        return next((f"{self._names[ch]} is at its safe value, and this run has not set it to that" for ch in sorted(self._away)
                     if view.output(ch).state == "safe"), "")

    @property
    def _names(self) -> dict[str, str]:
        """Of the outputs, in the record."""
        return {name: f"{b.role.name}.{name}" for b in reversed(self.roles) for name in b.switches}

    def switch_off(self) -> list[OutputRecord]:
        if not self.has_switched:
            return []
        names, trouble = self._names, ""
        try:
            view = self.driver.status()
            if view.contact != "open" or any(out.state != "safe" for out in view.outputs):
                self.driver.safe_state() if view.latched else self.driver.all_safe()
        except SafeStateError as exc:
            trouble = str(exc)
            failed = {r.channel: r for r in exc.results}
            return [OutputRecord(names.get(ch, f"{self.bound.role.name}.{ch}"), _board_state(r.outcome), r.detail)
                    for ch, r in failed.items() if ch in names or r.outcome == "failed"]
        except Exception as exc:  # noqa: BLE001 - as above
            trouble = str(exc) or type(exc).__name__
        try:
            found = {out.channel: out for out in self.driver.view().outputs}
        except Exception as exc:  # noqa: BLE001
            return [OutputRecord(name, "may_be_on", trouble or str(exc)) for name in names.values()]
        results = []
        for channel, out in found.items():
            told = out.state == "sent" and out.asked == out.safe
            state = "safe" if out.state == "safe" else "unconfirmed" if told else "may_be_on"
            if channel in names or state == "may_be_on":
                detail = "it cannot report itself: look at it" if told else "" if state == "safe" else \
                    trouble or "it does not say that it is at its safe value"
                results.append(OutputRecord(names.get(channel, f"{self.bound.role.name}.{channel}"), state, detail))
        return results

    def safe_state(self) -> None:
        self.driver.safe_state()

    def close(self, *, clean: bool) -> None:
        self.driver.close(clean=clean)


def _not_ours(opened: Opened) -> str:
    return f"{opened.bound.role.name} ({opened.bound.instrument}) is no longer controlled by this run"


def _controlled_by_another(opened: Opened) -> str:
    view = opened.driver.view()
    if view.controller in (None, opened.driver.session):
        return ""
    return f"{opened.bound.instrument} is controlled by {view.controller_name or 'another program'} (PID {view.controller_pid})"


def _is_off(name: str) -> str:
    return f"{name} is off, and this run has not switched it off"


def _board_state(outcome: str) -> str:
    return {"off": "safe"}.get(_FROM_RESULT[outcome], _FROM_RESULT[outcome])


# ---- scopes and meters ----------------------------------------------------------------------------------------
class AScope(Opened):
    """Of any kind: it is set up, and it captures."""

    def setup(self, channels: Mapping[int, Mapping[str, Any]], timebase: float | None, trigger: Mapping[str, Any]) -> None:
        raise NotImplementedError

    def capture(self, numbers: tuple[int, ...], timeout_s: float, pause: Pause) -> tuple[Capture, dict[str, str]]:
        """A new one. `NoTrigger` if there is none in time."""
        raise NotImplementedError

    def restore(self) -> None:
        """The settings that the run has changed, as they were."""


def sampled(capture: Capture, channel: int, item: str) -> Got:
    if channel not in capture.traces:
        return Got(None, None, f"channel {channel} is not in the capture")
    trace = capture.traces[channel]
    value, why = sample_item(trace, item)
    return Got(value, hw.MEASURE_UNITS.get(item, trace.unit), why)      # (an input with a current clamp is in A)


class Hantek(AScope):
    """The DSO2D15: a scope and a generator."""

    driver: Scope

    def __init__(self, bound: BoundRole, driver: Scope) -> None:
        super().__init__(bound, driver)
        self._undo = contextlib.ExitStack()
        self._changed = False
        self._generator = ""                                # its name in the record, once it has been switched on
        self._is_on = False                                 # as far as the run knows
        self._may_be_on = False                             # at the end
        self._capturing = False

    @property
    def has_switched(self) -> bool:                         # type: ignore[override]
        return bool(self._generator)

    def who(self) -> dict[str, str]:
        found = self.driver.identity
        return {"identity": f"{found.vendor},{found.model},{found.serial},{found.firmware}", "serial": found.serial,
                "firmware": found.firmware}

    def read(self, bound: BoundRole, name: str, pause: Pause) -> Got:
        channel, _, item = name.partition(".")
        try:
            with _hold_for(self.driver):
                if not self.driver._is_live():              # a stopped scope shows an old frame: as `Scope.check`
                    raise DsoError(f"{self.bound.role.name}: {self.driver._not_live_reason()}")
                value = self.driver.measure(int(channel[2:]), item, invalid="none")[item]
        except NoTrigger as exc:
            return Got(None, None, f"no trigger: {exc}")
        unit = hw.MEASURE_UNITS.get(item, "V")
        return Got(None, unit, "no valid measurement (no signal, or clipped)") if value is None else Got(float(value), unit)

    def setup(self, channels, timebase, trigger) -> None:
        if not self._changed:                               # (a generator that was on before must not go on again at the end)
            self._undo.enter_context(self.driver.preserved(but_not=":DDS"))
            self._changed = True
        for number, settings in channels.items():
            channel = self.driver.channel(number)
            self._took(f"ch{number}", settings, channel.set(**settings), _STEP_OF_A_DIV * channel.scale)
        if timebase is not None:
            self._took("timebase", {"scale": timebase}, self.driver.timebase.set(scale=timebase))
        edge = {key: trigger[key] for key in ("source", "level", "slope") if key in trigger}
        if edge:
            kept = self.driver.trigger.edge(**edge)
            source = self.driver.channel(self.driver.trigger.source)
            self._took("trigger", edge, kept, _STEP_OF_A_DIV * source.scale)
        if "sweep" in trigger:
            self.driver.trigger.sweep = trigger["sweep"]
            self._took("trigger", {"sweep": trigger["sweep"]}, {"sweep": self.driver.trigger.sweep})

    def _took(self, what: str, asked: Mapping[str, Any], kept: Mapping[str, Any], step: float = 0.0) -> None:
        """A scope that did not take a setting would measure something else than the plan says. `step`: of a level or offset,
        which the scope can only have in steps."""
        for key, value in asked.items():
            got = kept[key]
            same = math.isclose(value, got, rel_tol=0.01, abs_tol=step if key in ("level", "offset") else 1e-12) if \
                isinstance(value, float) and isinstance(got, (int, float)) else value == got
            if not same:
                raise DsoError(f"{self.bound.role.name}: {what} {key} was to be {value}, and the instrument has {got}")

    def capture(self, numbers, timeout_s, pause):
        looked_at = time.monotonic()

        def still() -> None:
            nonlocal looked_at
            if time.monotonic() - looked_at >= _ASK_AGAIN_S:
                pause(0.0)
                looked_at = time.monotonic()
        self._capturing = True                              # (nothing else is asked in the middle of a transfer)
        try:
            capture = self.driver.capture(timeout_s, check_cancel=still)
        finally:
            self._capturing = False
        if off := [f"CH{n}" for n in numbers if n not in capture.traces]:
            raise DsoError(f"{self.bound.role.name}: {' and '.join(off)} {'is' if len(off) == 1 else 'are'} off")
        if capture.fresh is False:
            raise DsoError(f"{self.bound.role.name}: the scope is stopped, so there is no new capture")
        capture.traces = {n: capture.traces[n] for n in numbers}
        return capture, self.driver.settings(PANEL_KEYS)

    def restore(self) -> None:
        self._undo.close()

    def generate(self, bound: BoundRole, settings: Mapping[str, Any], on: bool | None) -> None:
        """`settings`: all that the plan has set so far."""
        generator = self.driver.gen
        if on is False:
            self._is_on = False
            generator.enabled = False
            return
        if on:
            self._generator = f"{bound.role.name}.generator"
        kept = generator.set(settings["shape"], settings["freq"], settings["amplitude"], settings.get("offset", 0.0),
                             settings.get("duty"))
        self._took("generator", settings, kept, _GENERATOR_STEP_V)
        if on:
            generator.enabled = True
            if not generator.enabled:
                raise DsoError(f"{bound.role.name}: the generator did not go on")
            self._is_on = True

    def gone_off(self) -> str:
        if not self._is_on or self._capturing:
            return ""
        try:
            return "" if self.driver.gen.enabled else _is_off(self._generator)
        except Preempted as exc:
            return f"{_not_ours(self)}: {exc}"

    @property
    def service_lost(self) -> bool:
        return bool(getattr(self.driver.transport, "lost", None))

    def switch_off(self) -> list[OutputRecord]:
        if not self._generator:
            return []
        self._is_on, self._may_be_on = False, True
        try:
            if self.driver.gen.enabled:
                self.driver.gen.enabled = False
            on = self.driver.gen.enabled
        except Preempted as exc:                            # (the service sees to it before it hands the scope over)
            self._may_be_on = False
            return [OutputRecord(self._generator, "unconfirmed", f"{exc}: the MetriDeck service then switches the generator off, "
                                                                 "but this run cannot ask any more: look at it")]
        except Exception as exc:  # noqa: BLE001 - as above
            return [OutputRecord(self._generator, "may_be_on", f"{str(exc) or type(exc).__name__}: switch it off at the scope")]
        self._may_be_on = on
        return [OutputRecord(self._generator, "may_be_on", "it says that it is on: switch it off at the scope") if on else
                OutputRecord(self._generator, "off")]

    def close(self, *, clean: bool) -> None:
        """A generator that may still be on: as if the run had crashed, so that the service tries to switch it off, too."""
        drop = getattr(self.driver.transport, "abort", None) if self._may_be_on else None
        drop() if drop is not None else self.driver.close()


class NetworkScope(AScope):
    """Siglent, Rigol, and the Hantek handhelds as a scope."""

    driver: ScpiScopeBase
    _SLOPES = {"rise": "RISING", "fall": "FALLING", "either": "ALTERNATE"}

    def __init__(self, bound: BoundRole, driver: ScpiScopeBase) -> None:
        super().__init__(bound, driver)
        self._before: dict[str, str] | None = None

    def who(self) -> dict[str, str]:
        self.driver.identify()
        return super().who()

    def read(self, bound: BoundRole, name: str, pause: Pause) -> Got:
        channel, _, item = name.partition(".")
        number = int(channel[2:])
        try:
            capture, _settings = self.capture((number,), 5.0, pause)
        except NoTrigger as exc:
            return Got(None, None, str(exc))
        return sampled(capture, number, item)

    def setup(self, channels, timebase, trigger) -> None:
        with self.driver.hold():
            if self._before is None:
                self._before = self.driver.settings()
            for number, settings in channels.items():
                self.driver.set_channel(number, **{"vdiv" if k == "scale" else k: v for k, v in settings.items()})  # type: ignore[attr-defined]
            if timebase is not None:
                self.driver.set_timebase(timebase)          # type: ignore[attr-defined]
            words = {"mode" if k == "sweep" else k: self._SLOPES[v] if k == "slope" else v.upper() if k == "sweep" else v
                     for k, v in trigger.items()}
            if words:
                self.driver.set_trigger(**words)            # type: ignore[attr-defined]

    def capture(self, numbers, timeout_s, pause):
        waited = 0.0
        while True:
            capture, settings = self.driver.capture_with_settings(channels=list(numbers), depth=None)
            if capture.fresh is not False:
                return capture, settings
            if capture.triggered:
                raise DsoError(f"{self.bound.role.name}: the scope is stopped, so there is no new capture")
            if waited >= timeout_s:
                raise NoTrigger(f"no trigger within {timeout_s:g} s")
            pause(_ASK_AGAIN_S)
            waited += _ASK_AGAIN_S

    def restore(self) -> None:
        before, self._before = self._before, None
        if before is not None:
            self.driver.set_settings({k: v for k, v in before.items() if k.startswith(":") and k != ":TRIGger:TYPE"})


class Fluke(AScope):
    driver: FlukeScopeMeter

    def read(self, bound: BoundRole, name: str, pause: Pause) -> Got:
        source = FlukeSource(self.driver, bound.instrument)         # type: ignore[arg-type]
        value, why = source.read([name])[name]
        unit = source.slot_sources().get(name, ("", source.units([name])[name]))[1]
        # (`why` beside a value: its display is held, and the value may be an old one)
        return Got(None, unit, why) if value is None or why else Got(float(value), unit)

    def capture(self, numbers, timeout_s, pause):
        return self.driver.capture("".join(self.driver.profile.inputs[n - 1] for n in sorted(numbers)))


class Lcr(Opened):
    driver: OpenLCR

    def who(self) -> dict[str, str]:
        found = self.driver.identity
        return {"identity": found.raw, "serial": found.serial, "firmware": found.firmware}

    def read(self, bound: BoundRole, name: str, pause: Pause) -> Got:
        found = self.driver.measure()
        value, unit = {"primary": (found.value, found.unit), "secondary": (found.sec_value, found.sec_unit),
                       "z": (found.z_ohm, "Ω"), "theta": (found.theta_deg, "°")}[name]
        why = "open: no component is connected" if found.is_open else "" if found.is_stable else \
            f"the meter calls this reading {found.state!r}, not stable"
        return Got(None, unit or None, why or "no valid measurement") if value is None or why else Got(float(value), unit or None)


# ---- all of them ----------------------------------------------------------------------------------------------
class _EngineTime:
    """The shared time, as a simulated supply or load waits for it. A board has to hear from us meanwhile, or it goes safe by
    itself: in reality the service sees to that."""

    def __init__(self, clock: Any, boards: Callable[[], list[Board]]) -> None:
        self._clock, self._boards = clock, boards
        self._heard_at = clock()

    def __call__(self) -> float:
        return self._clock()

    def sleep(self, seconds: float) -> None:
        while seconds > 0:
            self._clock.sleep(min(seconds, _KEEP_UP_S))
            seconds -= _KEEP_UP_S
            if self._clock() - self._heard_at < _KEEP_UP_S:     # (many short waits are a long one, too)
                continue
            for board in self._boards():
                with contextlib.suppress(DsoError):
                    board.driver.view()
            self._heard_at = self._clock()


class OpenBench:
    """Every instrument of the plan's roles. `opened`: by role. `scene`: of a simulated bench, what its instruments read."""

    def __init__(self, roles: Mapping[str, BoundRole], *, simulated: bool, clock: Any = None, way: Opening | None = None) -> None:
        """`clock`: the one that all simulated instruments share. `way`: how real ones are opened. Raises `DsoError` if one
        cannot be opened, is locked, or is used by another program: then all are closed again, and nothing was switched."""
        self.simulated = simulated
        self.opened: dict[str, Opened] = {}
        self.scene: Scene | None = None
        self._no_service = False                            # it could not be started again
        by_unit: dict[str, Opened] = {}
        try:
            for name, bound in roles.items():
                if (there := by_unit.get(bound.unit)) is not None:
                    there.roles.append(bound)
                else:
                    try:
                        there = by_unit[bound.unit] = _open(
                            bound, simulated, clock if clock is None or bound.limits is None else
                            _EngineTime(clock, lambda: [each for each in by_unit.values() if isinstance(each, Board)]), way)
                    except ScopeBusy as exc:
                        raise DsoError(f"{name} ({bound.instrument}) is in use by {_who_has_it(exc.holder)}. The run waited for "
                                       f"{WAIT_S:g} s") from exc
                    except (DsoError, ValueError, OSError) as exc:
                        raise DsoError(f"{name} ({bound.instrument}) cannot be opened: {exc}") from exc
                    if locked := there.locked():
                        raise DsoError(f"{name}: {locked}. Enable it again first")
                    if taken := there.taken():
                        raise DsoError(f"{name}: {taken}, so the run could change nothing there")
                self.opened[name] = there
            self.records = [RoleRecord(name, b.role.kind, b.instrument, b.model.id, b.channel, **self.opened[name].who(),
                                       tested=None if simulated else b.tested) for name, b in roles.items()]
        except BaseException:
            for each in by_unit.values():
                with contextlib.suppress(Exception):
                    each.close(clean=True)
            raise
        self.units = list(by_unit.values())

    def _with(self, name: str) -> tuple[Opened, BoundRole, str]:
        role, _, reading = name.partition(".")
        opened = self.opened[role]
        return opened, next(b for b in opened.roles if b.role.name == role), reading

    def read(self, name: str, pause: Pause) -> Got:
        """`ROLE.READING`: the instrument is asked."""
        opened, bound, reading = self._with(name)
        with opened.lock:
            got = opened.read(bound, reading, pause)
        return got if self.scene is None else self.scene.read(name, got)

    def look(self, name: str) -> Got:
        """The same for a guard: what is known of a board will do."""
        opened, bound, reading = self._with(name)
        with opened.lock:
            got = opened.look(bound, reading)
        return got if self.scene is None else self.scene.read(name, got)

    def sampled(self, role: str, capture: Capture, channel: int, item: str) -> Got:
        got = sampled(capture, channel, item)
        return got if self.scene is None else self.scene.read(f"{role}.ch{channel}.{item}", got)

    def locked(self) -> str:
        """Not empty: a Safe State has locked something that this run has switched, or would switch."""
        return next((why for each in self.units if (why := each.locked())), "")

    def lost(self) -> tuple[Opened, str] | None:
        """An instrument that this run has switched and does not control any more, and why."""
        return next(((each, why) for each in self.units if (why := each.lost())), None)

    def gone_off(self) -> tuple[Opened, str] | None:
        """Something that this run has on is off, and the run has not switched it off; or it does not say, asked twice."""
        for each in self.units:
            try:
                try:
                    why = each.gone_off()
                except DsoError:                            # (one lost reply is no reason to end an hour of testing)
                    why = each.gone_off()
            except DsoError as exc:
                why = f"{each.bound.role.name} does not say whether it is still on: {exc}"
            if why:
                return each, why
        return None

    def restore(self) -> Iterator[str]:
        """The settings of the scopes. What did not work."""
        for each in self.units:
            if isinstance(each, AScope):
                try:
                    each.restore()
                except Exception as exc:  # noqa: BLE001 - it is said, and nothing depends on it
                    yield f"the settings of {each.bound.role.name} were not all restored: {exc}"

    def switch_off(self) -> list[OutputRecord]:
        """Loads and supplies first, then the generator, then boards to their safe values."""
        def turn(each: Opened) -> int:
            return 0 if isinstance(each.driver, LoadDriver) else 1 if isinstance(each, SupplyOrLoad) else \
                3 if isinstance(each, Board) else 2
        return [result for each in sorted(self.units, key=turn) for result in self._off(each)]

    def _off(self, each: Opened) -> list[OutputRecord]:
        results = each.switch_off()
        if self.simulated or self._no_service or not each.service_lost or all(r.state != "may_be_on" for r in results):
            return results
        try:                                                # the service is gone. A new one knows what the last one left on
            each.connected_again(_open_real(each.bound, Opening()))
        except Exception as exc:  # noqa: BLE001 - what may still be on is in the results
            log.error("%s could not be connected again: %s", each.bound.instrument, exc)
            self._no_service = not isinstance(exc, ScopeBusy)
            return results
        return each.switch_off()

    def generators_off(self) -> None:
        """At once, without the answer to a Safe State, which does not cover them. What becomes of it, `switch_off` says."""
        for each in self.units:
            if isinstance(each, Hantek):
                each.switch_off()

    def safe_state(self) -> str:
        """The Safe State of the whole bench, which stays locked. From any thread. What may still be on, or empty."""
        if not self.simulated:
            try:
                bench_safe_state(name=NAME)
            except DsoError as exc:
                return str(exc)
            return ""
        failed: list[str] = []

        def ask(each: Any) -> None:
            try:
                each.safe_state()
            except Exception as exc:  # noqa: BLE001 - the others go on
                if not each.closed:                         # (a simulated one is gone with its run)
                    failed.append(f"{each.bound.role.name}: {str(exc) or type(exc).__name__}")

        for kind in (SupplyOrLoad, Board):                  # (a relay does not open under load)
            threads = [threading.Thread(target=ask, args=(each,), daemon=True) for each in self.units if isinstance(each, kind)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        return "; ".join(failed)

    def close(self, *, clean: bool) -> Iterator[str]:
        """`clean` False: something may still be on. The service then goes on switching it off."""
        for each in self.units:
            try:
                each.closed = True
                each.close(clean=clean)
            except Exception as exc:  # noqa: BLE001 - the others are closed, too
                yield f"{each.bound.role.name} was not closed properly: {exc}"


def _open(bound: BoundRole, simulated: bool, clock: Any = None, way: Opening | None = None) -> Opened:
    driver = open_instrument(bound.config if bound.config is not None else bound.instrument, fake=True, options=_options(bound),
                             clock=clock) if simulated else _open_real(bound, way or Opening())
    kinds: tuple[tuple[type, type[Opened]], ...] = (
        (OutputDriver, SupplyOrLoad), (IoDriver, Board), (Scope, Hantek), (ScpiScopeBase, NetworkScope), (FlukeScopeMeter, Fluke),
        (OpenLCR, Lcr))
    return next((wrapper for kind, wrapper in kinds if isinstance(driver, kind)), Opened)(bound, driver)


def _options(bound: BoundRole) -> dict[str, Any]:
    """Whatever the instrument list says, if this program dies, what it has switched on goes off."""
    return {"keep_outputs_on": False} if bound.limits is not None or bound.board is not None else {}


def _open_real(bound: BoundRole, way: Opening) -> Any:
    """Only through the service, which switches off what a run that has died left on. Nobody else gets the instrument until the
    run lets go of it: another program could select another range between two steps. (A supply, load or board can be read by
    others, and is changed only by who controls it.)"""
    config = bound.config
    assert config is not None                               # (the check finds only those of the instrument list)
    where = config.address or config.port

    def waiting(holder: dict | None) -> None:
        way.on_wait(f"{bound.role.name} ({config.id}) is in use by {_who_has_it(holder)}: waiting for {WAIT_S:g} s at most")
    how: dict[str, Any] = {"name": NAME, "wait_s": WAIT_S, "on_wait": waiting, "cancel": way.cancel, "on_socket": way.on_socket}
    if config.model == "dso2d15":
        return Scope.open(service_only=True, **how)
    if config.model == "openlcr":
        return OpenLCR.connect(config.id, expect_port=where, **how)
    if config.model in FLUKES:
        return Fluke123.connect(config.id, expect_port=where, **how)
    return REGISTRY.open_for_log(config.model, where, instrument_id=config.id, fake=False, share=False,
                                 options={**config.options_dict, **_options(bound)}, **how)


def _who_has_it(holder: dict | None) -> str:
    return f"{holder.get('name', 'another program')} (PID {holder.get('pid', '?')})" if holder else "another program"


__all__ = ["NAME", "AScope", "Board", "Got", "Hantek", "Lcr", "OpenBench", "Opened", "Opening", "SupplyOrLoad", "sampled"]
