"""One Safe State for the whole bench: every supply, load and I/O board that the service has, in this order:

1. At once and side by side: supplies and loads off, and the outputs of boards marked `when: now`, such as fans.
2. All other outputs, once every supply and load has given its result, 2 s later at most (see `IoController.safe_state`):
   a relay does not open under load if that can be avoided, and does not wait long for a supply that does not answer.

The same order when the service stops, and when a program fails (`power_off_of`)."""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar

from ..errors import DsoError, SafeStateError, ServiceGone
from ..instruments.registry import load_instruments

if TYPE_CHECKING:
    from ..auxio.controller import IoController
    from ..auxio.types import IoStop
    from ..outputs.engine import EngineStatus, OutputEngine, OutputView, StopResult

K = TypeVar("K")
FEATURE = "bench_safe"
WITHIN_S = 30.0                         # for all of them together, except a slow board (`more_s`)
_THERE_AND_BACK_S = 10.0                # and for a program that asks for it, so much more
_ANSWERS_WITHIN_S = 5.0                 # the service, to whoever asks only how everything is
_LOOK_S = 1.0                           # before the service stops: so long it asks the supplies and loads what is on
_ORDER = ("failed", "unconfirmed", "confirmed")
_GROUPS = {"power_stimulus": "psu", "electronic_load": "load", "aux_io": "io"}     # what it is: its commands


@dataclass(frozen=True)
class BenchResult:
    """What became of one output. `outcome`: `confirmed` (it says itself that it is off, or at its safe value),
    `unconfirmed` (that was sent, and it cannot report itself: look at it), or `failed` (it may still be on)."""

    instrument: str
    channel: str
    outcome: str
    detail: str = ""


@dataclass(frozen=True)
class BenchStop:
    """`results`: what may still be on comes first. `locked`: every instrument that this locked, and the commands it has
    (`psu`, `load` or `io`). `record_errors`: of which a restarted service would not know that."""

    results: tuple[BenchResult, ...] = ()
    locked: dict[str, str] = field(default_factory=dict)
    record_errors: dict[str, str] = field(default_factory=dict)

    def and_failed(self, more: Iterable[BenchResult]) -> BenchStop:
        return replace(self, results=in_order([*more, *self.results]))

    def without(self, instruments: Collection[str]) -> BenchStop:
        """These are asked again, so what they have said no longer counts."""
        return replace(self, results=tuple(r for r in self.results if r.instrument not in instruments))

    def and_also(self, other: BenchStop) -> BenchStop:
        return BenchStop(in_order([*self.results, *other.results]), self.locked | other.locked,
                         self.record_errors | other.record_errors)


def in_order(results: Iterable[BenchResult]) -> tuple[BenchResult, ...]:
    return tuple(sorted(results, key=lambda r: _ORDER.index(r.outcome) if r.outcome in _ORDER else 0))


def what_to_do(left: Mapping[str, object]) -> str:
    """About an instrument that no controller looks after, and that has left something on (`Boards.left`)."""
    if "listed" in left:
        return f"nobody looks after it: it is {left['listed']} in the instrument list, which cannot be used. Correct that, " \
               "and it is made safe"
    return "nobody looks after it: it is not in the instrument list any more, or its description file could not be read. " \
           "Add it again (metrideck instruments add), or correct the file and restart the service (metrideck service --stop). " \
           f"Once you have looked, and it is off: metrideck instruments forget {left['endpoint']} --model {left['model']}"


# ---- in the service ---------------------------------------------------------------------------------------------
def side_by_side(asked: Mapping[K, Callable[[], Any]], patience: Mapping[K, float], answers: dict[K, Any]) -> dict[K, Any]:
    """All of these at once. `answers` fills up meanwhile with what each returns or raises. Returns those there are once
    everything has answered, or its `patience` (s) is over."""
    def ask(key: K, what: Callable[[], Any]) -> None:
        try:
            answers[key] = what()
        except Exception as exc:  # noqa: BLE001 - that is its result
            answers[key] = exc

    threads = {key: threading.Thread(target=ask, args=(key, what), name="scope-service-off", daemon=True)
               for key, what in asked.items()}
    for thread in threads.values():
        thread.start()
    begun = time.monotonic()
    for key, thread in threads.items():
        thread.join(max(0.0, begun + patience[key] - time.monotonic()))
    return dict(answers)


def no_answer(answer: Any, patience: float) -> str:
    """Why this answer of `side_by_side` is none. Empty: it is one."""
    if answer is None:
        return f"no answer within {patience:g} s; it is still being tried"
    return (str(answer) or type(answer).__name__) if isinstance(answer, Exception) else ""


def safe_bench(engines: Mapping[str, OutputEngine], boards: Mapping[str, IoController], *, by: str, pid: int,
               timeout: float = WITHIN_S) -> BenchStop:
    """Safe State for all of these, whoever controls them. None waits for another one, except as said above."""
    answers: dict[str, StopResult | IoStop | Exception] = {}
    asked = {ident: partial(_switch_off, engine, by, pid) for ident, engine in engines.items()}
    asked |= {ident: partial(io.safe_state, by, power_off=lambda: engines.keys() <= answers.keys())
              for ident, io in boards.items()}
    patience = {ident: timeout + (more_s(boards[ident]) if ident in boards else 0.0) for ident in asked}
    given, results = side_by_side(asked, patience, answers), []
    for ident, instrument in {**engines, **boards}.items():
        why = no_answer(given.get(ident), patience[ident])
        results += [BenchResult(ident, channel, "failed", why) for channel in instrument.profile.outputs] if why else \
            [BenchResult(ident, r.channel, r.outcome, r.detail) for r in given[ident].results]
    kinds = {ident: "psu" if engine.profile.kind == "supply" else "load" for ident, engine in engines.items()}
    return BenchStop(in_order(results), {**kinds, **dict.fromkeys(boards, "io")},
                     {ident: error for ident, answer in given.items() if (error := getattr(answer, "record_error", ""))})


def more_s(io: IoController) -> float:
    """For a slow board: setting everything, and reading it twice, takes its file's time."""
    return 3 * io.profile.takes_its_time_s


def takes_at_most(boards: Iterable[IoController]) -> float:
    """The answer to a Safe State of the bench is there within so many seconds."""
    return WITHIN_S + max(map(more_s, boards), default=0.0) + _THERE_AND_BACK_S


def _switch_off(engine: OutputEngine, by: str, pid: int) -> StopResult:
    session = engine.open_session(by, pid=pid)
    try:
        return engine.safe_state(session)
    finally:
        with contextlib.suppress(DsoError):         # (it was closed meanwhile)
            engine.end_session(session, clean=True)


def power_off_of(pid: int, engines: Iterable[OutputEngine]) -> Callable[[], bool]:
    """For a program that fails, with a supply or load and a board: is everything off that it has switched on? What cannot
    report itself is, once it was told so."""
    engines = list(engines)

    def is_off(o: OutputView) -> bool:
        return o.state == "off" and not o.needs_off if o.reportable else o.last_command is not True and not o.uncertain
    return lambda: all(is_off(o) for engine in engines for o in engine.view().outputs if o.responsible_pid == pid)


class LastSeen:
    """Which outputs of a supply or load were on when they were seen last: its engine knows only what the connection that is
    open now has shown. One that was told to go off counts as on no longer: from then on the engine says what became of that."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: dict[str, tuple[int, bool]] = {}        # by channel: in which view, and whether it was on

    def note(self, view: EngineStatus) -> None:
        """Each view of the engine, in any order."""
        with self._lock:
            for o in view.outputs:
                if o.state != "unknown" or o.needs_off:
                    self._last[o.channel] = max(self._last.get(o.channel, (-1, False)),
                                                (view.seq, o.state == "on" and not o.needs_off))

    def on(self, channel: str) -> bool:
        with self._lock:
            return self._last.get(channel, (-1, False))[1]


@dataclass(frozen=True)
class Connected:
    """What the service has just now. `ends`: the sessions of programs whose outputs go off when it stops."""

    engines: Mapping[str, OutputEngine]
    boards: Mapping[str, IoController]
    ends: Collection[str] = ()
    seen: Mapping[str, LastSeen] = field(default_factory=dict)      # of each engine

    def boards_in_use(self) -> dict[str, IoController]:
        return {ident: io for ident, io in self.boards.items() if io.away() or io.view().contact != "closed"}


def before_a_stop(connected: Callable[[], Connected]) -> str:
    """What whoever stops the service should know: its boards go safe, and supplies and loads that were left on on purpose
    stay on (K46). Empty: nothing stays on, or no board is connected.

    First everything is asked how it is, and only then is it decided. Only what says that it is off, is off; and only what
    answers can still be switched off by the end of its program."""
    now = connected()
    if not now.boards_in_use():
        return ""
    answer, now = _look_again(now.engines), connected()
    on = []
    for ident, engine in now.engines.items():
        for o in engine.view().outputs:
            was_on = o.state == "unknown" and ident in now.seen and now.seen[ident].on(o.channel)
            how = _may_be_on(o) or ("may be on" if was_on else "")
            if how and (o.needs_off or o.responsible_session not in now.ends or ident not in answer):
                on.append(f"{ident} {o.channel} {how}")
    if not on:
        return ""
    boards = now.boards_in_use()
    moved = [f"{ident}: {', '.join(names)}" for ident, io in boards.items() if (names := io.what_is_away())]
    return f"When the service stops, this stays as it is: {', '.join(on)}. " + (
        f"Its I/O boards go safe all the same ({'; '.join(moved)}), and a relay may open under load" if moved else
        f"Its I/O boards are at their safe values already ({', '.join(boards)})") + "."


def _may_be_on(o: OutputView) -> str:
    """Empty: it is off, or nothing says otherwise. (That a person still has to confirm an OFF is no reason.)"""
    if o.state == "on":
        return "is on"
    maybe = o.last_command is True or o.uncertain or o.needs_off and not o.needs_word()
    return "may be on" if maybe and o.state == "unknown" else ""


def _look_again(engines: Mapping[str, OutputEngine]) -> set[str]:
    """Somebody may have pressed a button at the instrument since. Only over a connection that is there; what does not
    answer in time counts as it was seen last. Returns those that have said how they are."""
    said: dict[str, bool] = {}

    def look(ident: str, engine: OutputEngine) -> None:
        with contextlib.suppress(Exception):
            session = engine.open_session("the service, before it stops", pid=os.getpid())
            try:
                said[ident] = engine.status(session, measure=False, timeout=_LOOK_S).error is None
            finally:
                engine.end_session(session, clean=True, timeout=0)
    threads = [threading.Thread(target=look, args=each, daemon=True) for each in engines.items() if each[1].view().link_open]
    for thread in threads:
        thread.start()
    until = time.monotonic() + _LOOK_S
    for thread in threads:
        thread.join(max(0.0, until - time.monotonic()))
    return {ident for ident, well in said.copy().items() if well and engines[ident].view().link_open}


# ---- for programs -----------------------------------------------------------------------------------------------
def ask_the_service(name: str) -> BenchStop:
    """A Safe State for everything the running service has. If none runs, one is started: it knows what the last one left
    on. What is in the instrument list and not in the service counts as `failed`, because nobody has switched it off."""
    from . import launch

    for again in (True, False):
        try:
            stop = _ask(launch.ensure_service(), name)
            break
        except ServiceGone:                 # it stopped just now
            if not again:
                raise
    return with_what_is_not_there(stop)


def with_what_is_not_there(stop: BenchStop) -> BenchStop:
    """What is in the instrument list and not in the service counts as `failed`."""
    return stop.and_failed(_not_reached({*stop.locked, *(r.instrument for r in stop.results)}))


def _ask(endpoint, name: str) -> BenchStop:
    stop = json.loads(request(endpoint, name, {"op": "bench_safe"}, "has no Safe State for the whole bench. Use metrideck psu "
                               "safe NAME and metrideck load safe NAME now, then")[1])
    return BenchStop(tuple(BenchResult(**r) for r in stop["results"]), stop["locked"], stop["record_errors"])


def request(endpoint, name: str, header: dict, older: str, *, kind: str = "client", feature: str = FEATURE) -> tuple[dict, bytes]:
    """One request, on a connection of its own. `older`: what to say if the running service does not know this (`feature`)."""
    from .client import RemoteTransport

    remote = RemoteTransport.connect(endpoint, name=name, kind=kind, share=True, protocol=2, hello_deadline_s=WITHIN_S)
    try:
        if feature not in remote.features:
            raise DsoError(f"the running MetriDeck service is older than this program, and {older} restart it (metrideck "
                           "service --stop)")
        return remote._request(header, waits=True, total_s=remote.hello_reply.get(
            "bench_safe_within_s", WITHIN_S + _THERE_AND_BACK_S))
    finally:
        remote.close(total_s=1.0)


def forget(at: str, name: str, model: str | None = None) -> list[dict]:
    """A person has looked at what was left on there, by an instrument that is no longer in the list: it is off."""
    from . import launch

    return request(launch.ensure_service(), name, {"op": "forget_left", "endpoint": at, "model": model},
                    "cannot do this:")[0]["forgotten"]


def out_of_reach(ident: str) -> list[str]:
    """Before an I/O board is taken out of the instrument list: its outputs that may be away from their safe values, if it
    cannot be reached now. Once it is removed, nobody makes them safe when it answers again. Empty: it is safe, or can be
    reached, and its removal makes it safe; or it is no board. It is not connected for this."""
    from ..auxio.controller import BOARDS_FILE
    from ..auxio.types import may_be_away
    from ..auxio.wire import view_from
    from ..drivers.loader import REGISTRY
    from ..outputs.records import ObligationStore, record_key
    from . import launch
    from .endpoint import service_dir

    endpoint = launch.find_service()
    status = None if endpoint is None else launch.fetch_status(endpoint, _ANSWERS_WITHIN_S, protocol=2)
    if status is None:
        config = next((c for c in load_instruments() if c.id == ident), None)
        known = None if config is None else REGISTRY.get(config.model)
        if config is None or known is not None and known.io is None:
            return []
        try:
            entry = ObligationStore(service_dir(), BOARDS_FILE).look().get(record_key(config.model, config.endpoint), {})
        except OSError as exc:
            return [f"something ({exc})"]
        return sorted({name for record in entry.get("records") or () for name in record.get("outputs", ())})
    board = (status.get("instruments", {}).get(ident) or {}).get("io")
    if board is None:                       # (one that cannot be used has no controller, only its notes)
        return [name for left in status.get("io_left", ()) if left.get("listed") == ident for name in left["outputs"]]
    view = view_from(board)
    return [] if view.contact == "open" else [out.channel for out in view.outputs if may_be_away(out)]


def _not_reached(known: Collection[str]) -> list[BenchResult]:
    """The supplies, loads and boards in the instrument list that are not among these."""
    from ..drivers.loader import REGISTRY

    results = []
    for config in load_instruments():
        found = REGISTRY.get(config.model)
        groups = [group for what, group in _GROUPS.items() if found is not None and what in found.model.capabilities]
        if not groups or config.id in known:
            continue
        why = ("the running service does not have it: restart the service (metrideck service --stop), then try again"
               if found.io or found.profile else
               f"its driver is a plugin, which the service does not switch: metrideck {groups[0]} safe {config.id}")
        results.append(BenchResult(config.id, "all outputs", "failed", why))
    return results


def failure(results: Iterable[BenchResult]) -> SafeStateError | None:
    """The error that says what may still be on."""
    results = list(results)
    failed = [f"{r.instrument} {r.channel} ({r.detail})" for r in results if r.outcome == "failed"]
    return SafeStateError(f"may still be on, or not at the safe value: {'; '.join(failed)}", results) if failed else None
