"""An I/O board in a script: `open_instrument("fixture")` gives an `IoDriver`.

A real board is reached only through the MetriDeck service (which is started if it does not run), a simulated one
(`fake=True`) has a controller of its own in this process, in virtual time. A script cannot tell them apart."""
from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from ..drivers.protocols import SafeStateResult
from ..errors import ControlDenied, DsoError, SafeStateError, SafeStateLatched
from ..names import program_name
from .client import IoClient
from .controller import IoController
from .link import open_link
from .profile import IoProfile
from .sim import SimBoard, VirtualClock
from .types import ErrorEntry, IoStop, IoView, Reading, SetResult, Value

log = logging.getLogger(__name__)

_LOST_FIRST_S = 1.0                 # simulated: for so long a board is only said to be out of reach, before it is tried again


class LocalBoard:
    """The same calls as `IoClient`, to the controller of a simulated board."""

    def __init__(self, io: IoController, *, name: str, keep_outputs_on: bool, clock: Callable[[], float]) -> None:
        self._io, self._name, self._clock = io, name, clock
        self._lost_at: float | None = None
        self.session = io.open_session(name, keep_outputs_on=keep_outputs_on)
        self._ended: list[SafeStateResult] | None = None

    def _now(self) -> IoController:
        """It has no thread: what is due is done before each call."""
        self._io.run_due()
        return self._io

    def view(self) -> IoView:
        """To connect again can take 10 s, which in simulated time pass for everybody. A real board's thread does that while
        others look. So here whoever looks hears first that contact is lost."""
        known = self._io.view()
        if known.contact != "lost":
            self._lost_at = None
            known = self._now().view()
        elif self._lost_at is not None and self._clock() - self._lost_at >= _LOST_FIRST_S:
            return self._now().view()
        if known.contact == "lost" and self._lost_at is None:
            self._lost_at = self._clock()
        return known

    def refresh(self) -> IoView:
        return self._now().refresh(self.session)

    def read(self, channel: str) -> Reading:
        return self._now().read(self.session, channel)

    def errors(self) -> list[ErrorEntry]:
        return self._io.errors()

    def set(self, output: str, value: object) -> SetResult:
        result = self._now().set(self.session, output, value)
        self._io.acknowledge(self.session, result.serial)
        return result

    def run(self, action: str, params: Mapping[str, object]) -> dict[str, str]:
        return self._now().run(self.session, action, params)

    def check_timer(self, seconds: float) -> dict[str, Reading]:
        return self._now().check_timer(self.session, seconds)

    def all_safe(self) -> list[SafeStateResult]:
        return self._now().all_safe(self.session)

    def safe_state(self) -> IoStop:
        return self._io.safe_state(self._name)

    def rearm(self, revision: int) -> None:
        self._io.rearm(self.session, revision)

    def close(self, *, clean: bool = True) -> list[SafeStateResult]:
        if self._ended is None:
            self._ended = self._io.end_session(self.session, clean=clean)
            self._io.close()
        return self._ended


class IoDriver:
    """A board, by the names in its description file. Used with `with`, an exception in the block makes it safe."""

    def __init__(self, profile: IoProfile, backend: IoClient | LocalBoard, *, sim: SimBoard | None = None,
                 instrument_id: str | None = None, where: str = "simulated") -> None:
        self.profile, self._backend, self.where = profile, backend, where
        self.sim = sim                              # the simulated board, for `fake=True`
        self.instrument_id = instrument_id or profile.id
        self.has_changed = False                    # it has asked for a change, so it was in control
        self.last_stop: IoStop | None = None        # the last Safe State of this program

    @property
    def session(self) -> str:
        return self._backend.session

    @property
    def service_lost(self) -> str | None:
        """Why the connection to the service stopped working, or None while it is there."""
        return getattr(self._backend, "service_lost", None)

    # ---- reading ----------------------------------------------------------------------------------------------
    def read(self, channel: str) -> Reading:
        """What an input, or an output, says now: a value, or a fault and no value. The board is asked."""
        return self._backend.read(channel)

    def status(self, *, refresh: bool = True) -> IoView:
        """Everything about the board. `refresh`: it is asked first; otherwise what is known already."""
        return self._backend.refresh() if refresh else self.view()

    def view(self) -> IoView:
        """What is known already: the board is not asked."""
        return self._backend.view()

    def errors(self) -> list[ErrorEntry]:
        """What went wrong with the board lately, the newest last."""
        return self._backend.errors()

    # ---- changing ---------------------------------------------------------------------------------------------
    def set(self, output: str, value: object) -> Value:
        """Set an output, and return what the board then reads back (or was told, if it cannot say)."""
        with self._a_change():
            out = self._backend.set(output, value).output
        found = out.asked if out.value is None else out.value
        assert found is not None
        return found

    def run(self, action: str, **params: object) -> dict[str, str]:
        """Carry out an action; what the board answered, by the names in its reply. Never sent twice by itself."""
        with self._a_change():
            return self._backend.run(action, params)

    def check_timer(self, seconds: float) -> dict[str, Reading]:
        """Say nothing to the board for so long, and then what every channel reads: has it gone safe by itself?
        Everything is made safe afterwards."""
        with self._a_change():
            return self._backend.check_timer(seconds)

    @contextlib.contextmanager
    def _a_change(self) -> Iterator[None]:
        """Whatever becomes of it, it may have reached the board; but not if it was refused before anything was sent."""
        before, self.has_changed = self.has_changed, True
        try:
            yield
        except (ValueError, ControlDenied, SafeStateLatched):
            self.has_changed = before
            raise

    # ---- making safe ------------------------------------------------------------------------------------------
    def all_safe(self) -> list[SafeStateResult]:
        """Every output to its safe value. `SafeStateError` if one is not there; one that cannot report itself is only
        `unconfirmed`. While another program controls the board this is a `safe_state()`."""
        return self._checked(self._backend.all_safe())

    def safe_state(self) -> list[SafeStateResult]:
        """The same, ahead of everything else, and nobody changes anything until `rearm()`."""
        self.last_stop = self._backend.safe_state()
        return self._checked(list(self.last_stop.results))

    def _checked(self, results: list[SafeStateResult]) -> list[SafeStateResult]:
        failed = [f"{r.channel} {r.detail}" for r in results if r.outcome == "failed"]
        if failed:
            raise SafeStateError(f"{self.profile.display_name}: {'; '.join(failed)}", results)
        return results

    def rearm(self, revision: int | None = None) -> None:
        """Enable the board again after a Safe State: the latest one, or `revision` if that is the latest."""
        self._backend.rearm(self._backend.view().stop_revision if revision is None else revision)

    # ---- the end ----------------------------------------------------------------------------------------------
    def close(self, *, clean: bool = True) -> list[SafeStateResult]:
        """What was set stays, on purpose (`clean`); otherwise everything is made safe, unless `keep_outputs_on`. Returns
        what was made safe, and how that went: `unconfirmed` also if this program's supplies and loads go off first, and the
        board after them (2 s later at most)."""
        return self._backend.close(clean=clean)

    def __enter__(self) -> IoDriver:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            results = self.close(clean=exc_type is None)
        except DsoError as error:
            if exc_type is None:
                raise
            log.error("%s: the connection was not closed properly (%s): the service makes the board safe",
                      self.instrument_id, error)      # and the script gets its own exception
            return
        for r in results:
            if r.outcome == "failed":
                log.error("%s: %s %s", self.instrument_id, r.channel, r.detail)


def open_io_driver(profile: IoProfile, endpoint: str | None = None, *, fake: bool = False, timeout_ms: int = 3000,
                   options: dict[str, Any] | None = None, instrument_id: str | None = None,
                   name: str | None = None, clock: Any = None) -> IoDriver:
    """A real board only through the service, by its registered name. `options`: `keep_outputs_on`, and for a simulated
    board also the settings of its file. (`timeout_ms` is for other instruments: a board's file says how long to wait.)
    `clock`: of a simulated one, if it shares its time with others."""
    options = dict(options or {})
    keep = str(options.get("keep_outputs_on", False)).strip().casefold() in ("1", "true", "yes", "on")
    name = name or program_name()
    if fake:
        profile, clock = profile.with_options(options), VirtualClock() if clock is None else clock
        sim = SimBoard(profile, clock=clock)
        io = IoController(profile, lambda: open_link(profile, sim.connect, clock=clock, sleep=clock.sleep),
                          instrument_id=instrument_id or profile.id, clock=clock, sleep=clock.sleep, start=False)
        return IoDriver(profile, LocalBoard(io, name=name, keep_outputs_on=keep, clock=clock), sim=sim, instrument_id=instrument_id)
    from ..instruments.registry import find_instrument, normal_endpoint

    tcp = profile.connection.endswith("tcp")
    if not instrument_id:
        where = f"--address {endpoint or 'HOST:PORT'}" if tcp else endpoint or "COM7"
        raise DsoError(f"{profile.display_name} is an I/O board, used only through the MetriDeck service: add it first "
                       f"(metrideck instruments add {profile.id} {where} --id NAME), then open it by that name")
    if options.pop("direct", False):
        raise DsoError(f"{profile.display_name} is an I/O board, used only through the MetriDeck service, never directly")
    config = find_instrument(instrument_id)
    known = {} if config is None else config.options_dict
    others = [key for key, value in options.items() if key != "keep_outputs_on" and known.get(key) != value]
    if others:
        raise ValueError(f"{', '.join(others)}: the settings of a board are given when it is added (metrideck instruments "
                         "add ... --option KEY=VALUE), or stand in its description file")
    from ..service import launch

    where = normal_endpoint(endpoint, connection="tcp" if tcp else "serial",
                            default_port=profile.settings.default_port)
    launch.ensure_service()
    found = launch.service_entry(instrument_id, model=profile.id, endpoint=where)
    if found is None:
        raise DsoError(f"the running MetriDeck service does not have {instrument_id!r}: it may have been added after the "
                       "service started (metrideck service --stop, then try again)")
    client = IoClient.connect(found[0], instrument_id, name=name, keep_outputs_on=keep,
                              expect={"model": profile.id, "endpoint": where})
    return IoDriver(client.profile, client, instrument_id=instrument_id, where=str(where))


def open_running_board(instrument_id: str, *, name: str) -> IoDriver | None:
    """The board of that name in the running service, whatever the instrument list and the description file say by now:
    to look at it, and to make it safe. None if no service runs, or it has no such board."""
    from ..service import launch

    found = launch.service_entry(instrument_id, leaving=True)
    if found is None or not found[1].get("io"):
        return None
    client = IoClient.connect(found[0], instrument_id, name=name, only_looks=True)
    return IoDriver(client.profile, client, instrument_id=instrument_id, where=str(found[1].get("port")))
