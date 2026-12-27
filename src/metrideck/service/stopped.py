"""A person stops a script from the MetriDeck window, to use a supply, a load or a board that it has.

The script loses all of its supplies, loads and boards then, also those it wanted to be left on: supplies and loads at once,
boards as in a Safe State (see `bench.py`), but nothing is locked. It stays stopped: from then on it can look, switch off and
use Safe State, and nothing else, until somebody allows it again in the window, or its process ends. Its oscilloscopes and
meters go on working."""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from ..auxio.journal import hms
from ..errors import DsoError
from . import bench
from .bench import BenchResult
from .endpoint import process_alive

if TYPE_CHECKING:
    from ..auxio.controller import IoController
    from ..outputs.engine import OutputEngine

FEATURE = "stop_program"
# What changes a supply, a load or a board. (`out_told` and `io_told`: so that a program whose last ON went well hears it.)
_REFUSED = frozenset({
    "out_apply", "out_apply_load", "out_rearm", "out_override", "out_acknowledge_off", "out_keep", "out_told",
    "io_set", "io_told", "io_run", "io_check_timer", "io_rearm", "io_let_go", "io_line",
    "io_write_register", "port_open", "port_send", "port_registers", "port_write_register"})
_SETTINGS = {"out_apply": ("volts", "amps"), "out_apply_load": ("mode", "level")}       # what an OFF may change besides


@dataclass(frozen=True)
class StoppedProgram:
    """`pid`: its process; below 0 for a program that does not say which one it is: it is known by its connection. `at`: by
    `time.time()`."""

    pid: int
    name: str
    at: float

    @property
    def words(self) -> str:
        return (f"{self.name} was stopped from the MetriDeck window at {hms(self.at)}. Nothing it sends is carried out until "
                "you allow it again there or start it anew.")


class StoppedPrograms:
    def __init__(self, alive: Callable[[int], bool] = process_alive) -> None:
        self._alive, self._lock = alive, threading.Lock()
        self._programs: dict[int, StoppedProgram] = {}

    def stop(self, pid: int, name: str) -> StoppedProgram:
        with self._lock:
            return self._programs.setdefault(pid, StoppedProgram(pid, name, time.time()))

    def allow(self, pid: int) -> None:
        with self._lock:
            self._programs.pop(pid, None)

    def why(self, pid: int) -> str:
        """Why this program gets no more than `still_gets` says. Empty: it has not been stopped."""
        with self._lock:
            program = self._programs.get(pid)
        return "" if program is None else program.words

    def forget_ended(self) -> bool:
        """Those whose process has ended: the number may be given to another one. True if there were any."""
        ended = [pid for pid in list(self._programs) if not self._alive(pid)]
        for pid in ended:
            self.allow(pid)
        return bool(ended)

    def all(self) -> list[StoppedProgram]:
        with self._lock:
            return list(self._programs.values())


def still_gets(op: str, header: dict[str, Any]) -> dict[str, Any] | None:
    """What is carried out of a stopped program's request: None if nothing is; of an OFF, not the settings it brings along."""
    if op in _SETTINGS and header.get("on") is False:
        return {key: value for key, value in header.items() if key not in _SETTINGS[op] or value is None}
    return None if op in _REFUSED else header


# ---- in the service ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Had:
    """What the program had of one instrument: a session with its engine, or with the controller of a board."""

    instrument: str
    of: OutputEngine | IoController
    session: str
    is_board: bool
    terminal: Callable[[str], None] | None = None

    @staticmethod
    def by_its_process(instrument: str, of: OutputEngine | IoController, is_board: bool, pid: int) -> list[Had]:
        """What this process still answers for here, also by sessions that have ended, or are ending just now."""
        those = of.answering(pid) if is_board else dict.fromkeys(
            o.responsible_session for o in of.view().outputs if o.responsible_session and o.responsible_pid == pid)
        return [Had(instrument, of, session, is_board) for session in those]

    def end(self, power_off: Callable[[], bool]) -> list[Any]:
        if self.terminal is not None:
            return self.of.loan.stop(self.terminal, power_off)
        if self.is_board:
            return self.of.end_session(self.session, clean=False, power_off=power_off, even_if_kept=True)
        return self.of.end_session(self.session, clean=False)

    def may_be_on(self) -> list[str]:
        if self.is_board:
            return self.of.what_is_away(None if self.terminal else self.session)
        return [o.channel for o in self.of.view().outputs if o.responsible_session == self.session]


def take_away(had: Iterable[Had], power_off: Callable[[], bool]) -> tuple[BenchResult, ...]:
    """End all of these, and say what became of each output. (Of those that have ended by themselves: what that did.)
    `power_off`: whether the supplies and loads this program has switched on are off. What gives no answer as fast as in a
    Safe State is said to have failed, and goes on being tried."""
    had, answers = list(had), {}
    supplies = {h for h in had if not h.is_board}
    patience = {h: bench.WITHIN_S + (bench.more_s(h.of) if h.is_board else 0.0) for h in had}
    given = bench.side_by_side({h: partial(h.end, lambda: supplies <= answers.keys() and power_off()) for h in had},
                               patience, answers)
    results = []
    for h in had:
        why = bench.no_answer(given.get(h), patience[h])
        results += [BenchResult(h.instrument, channel, "failed", why) for channel in h.may_be_on()] if why else \
            [BenchResult(h.instrument, r.channel, r.outcome, r.detail) for r in given[h]]
    return bench.in_order(results)


# ---- for the window ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Stopping:
    """`results`: what may still be on comes first."""

    program: StoppedProgram
    results: tuple[BenchResult, ...]

    def as_json(self) -> bytes:
        return json.dumps(asdict(self)).encode("utf-8")


def stop_program(instrument: str, controller: str, pid: int) -> Stopping:
    """End what this program has: the one in control of `instrument`, as the window has just shown it (`controller`, `pid`).
    If another one is by now, or none, `StaleDecision`, and nothing is stopped."""
    done = json.loads(_ask({"op": "stop_program", "instrument": instrument, "controller": controller, "pid": pid})[1])
    return Stopping(StoppedProgram(**done["program"]), tuple(BenchResult(**r) for r in done["results"]))


def allow_again(pid: int) -> None:
    """The program may change things again. (What it does not get back is what it had switched on.)"""
    _ask({"op": "allow_program", "pid": pid})


def _ask(request: dict[str, Any]) -> tuple[dict, bytes]:
    from . import launch

    endpoint = launch.find_service()
    if endpoint is None:
        raise DsoError("the MetriDeck service is not running, so no program has a supply, a load or a board through it")
    return bench.request(endpoint, "MetriDeck window", request, "cannot stop a program:", kind="gui", feature=FEATURE)
