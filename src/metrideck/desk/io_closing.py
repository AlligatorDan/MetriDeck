"""Before the window closes: which outputs of the boards are left away from their safe values, and making them safe.

Left by this window, or by a program that has ended: what a running program controls is its own business. The service says
how the boards are, so none is connected for it. All of it happens off the window's thread, which asks now and then whether
that is through (`busy`)."""
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence

from ..auxio.controller import BOARDS_FILE
from ..auxio.types import IoView, OutputView
from ..errors import DsoError
from ..instruments.registry import InstrumentConfig
from ..outputs.records import ObligationStore, record_key
from ..service import launch
from ..service.bench import BenchResult
from ..service.endpoint import service_dir
from .busy_popup import result_text
from .io_rows import is_at_its_safe_value, with_unit
from .io_worker import BoardWorker
from .status import board_of

_ANSWERS_WITHIN_S = 5.0


class LeftOn:
    def __init__(self) -> None:
        self._threads: list[threading.Thread] = []
        self._left: dict[str, dict[str, str]] = {}          # by board: each output that is away, or may be, in words
        self._not_safe: dict[str, list[str]] = {}           # ... and what could not be made safe
        self._to_look_at: dict[str, list[str]] = {}         # ... and what was told so, and cannot report itself

    def busy(self) -> bool:
        return any(thread.is_alive() for thread in self._threads)

    def look(self, boards: Mapping[str, BoardWorker], me_pid: int, first: Sequence[Callable[[], None]] = ()) -> None:
        """Once what is under way at each of them has ended. `first`: what else has to be waited for."""
        self._left, self._not_safe, self._to_look_at = {}, {}, {}
        self._begin([threading.Thread(target=self._look, args=(boards, me_pid, first), daemon=True)] if boards else [])

    def make_safe(self, boards: Mapping[str, BoardWorker], me_pid: int) -> None:
        """Those that have something left on, side by side. (Not daemons: MetriDeck does not end before they are through.)"""
        self._begin([threading.Thread(target=self._make_safe, args=(ident, boards[ident], me_pid))
                     for ident in self._left if ident in boards])

    def _begin(self, threads: list[threading.Thread]) -> None:
        self._threads = threads
        for thread in threads:
            thread.start()

    # ---- what the window asks ----------------------------------------------------------------------------------
    def left_on(self) -> list[str]:
        """After `look`: "fixture: dut_power is on, fan is 60 %", for each board."""
        return [f"{ident}: {', '.join(outputs.values())}" for ident, outputs in self._left.items()]

    def not_safe(self) -> list[str]:
        """After `make_safe`: a line for each output that may still be on."""
        return [line for lines in self._not_safe.values() for line in lines]

    def to_look_at(self) -> list[str]:
        """... and for each that only a person can say it of."""
        return [line for lines in self._to_look_at.values() for line in lines]

    def looked_at(self) -> None:
        self._to_look_at = {}

    # ---- on their threads --------------------------------------------------------------------------------------
    def _look(self, boards: Mapping[str, BoardWorker], me_pid: int, first: Sequence[Callable[[], None]]) -> None:
        for wait in (*first, *(worker.wait_until_idle for worker in boards.values())):
            wait()
        configs = {ident: worker.config for ident, worker in boards.items()}
        endpoint = launch.find_service()
        status = None if endpoint is None else launch.fetch_status(endpoint, _ANSWERS_WITHIN_S, protocol=2)
        try:
            left = by_the_record(configs) if status is None else by_the_status(status, configs, me_pid)
        except OSError as exc:
            left = {ident: {"": f"something may be on: neither the MetriDeck service nor its notes can be read ({exc})"}
                    for ident in configs}
        self._left = {ident: outputs for ident, outputs in left.items() if outputs}

    def _make_safe(self, ident: str, worker: BoardWorker, me_pid: int) -> None:
        left = self._left[ident]
        try:
            results = [BenchResult(ident, r.channel, r.outcome, r.detail) for r in worker.everything_safe(me_pid)]
        except (DsoError, OSError) as exc:
            results = [BenchResult(ident, name, "failed", str(exc)) for name in left]
        self._not_safe[ident] = [result_text(r, board=True) for r in results if r.outcome == "failed"]
        self._to_look_at[ident] = [result_text(r, board=True) for r in results
                                   if r.outcome == "unconfirmed" and r.channel in left]


# ---- what is left on ---------------------------------------------------------------------------------------------
def by_the_status(status: dict, boards: Mapping[str, InstrumentConfig], me_pid: int) -> dict[str, dict[str, str]]:
    published = status.get("instruments") or {}
    views = {ident: board_of(published.get(ident)) for ident in boards}
    return {ident: left_on(view, me_pid) for ident, view in views.items() if view is not None}


def left_on(view: IoView, me_pid: int) -> dict[str, str]:
    """Each output that is, or may be, away from its safe value, in words. None, as long as a running program controls the
    board: it answers for them."""
    if view.controller is not None and view.controller_pid != me_pid:
        return {}
    return {out.channel: _in_words(out, me_pid) for out in view.outputs if _may_be_away(out)}


def _may_be_away(out: OutputView) -> bool:
    if out.state == "unknown":                      # (if nobody has moved it, it has only not been read yet)
        return out.on_record or out.asked is not None and out.asked != out.safe
    return not is_at_its_safe_value(out)


def _in_words(out: OutputView, me_pid: int) -> str:
    if out.state == "away" and out.value != out.safe:
        how = f"is {with_unit(out.value, out.unit)}"
    elif out.asked is not None and out.asked != out.safe:
        how = f"was set to {with_unit(out.asked, out.unit)}" + (
            ", and nobody can say whether it still is" if out.state == "unknown" else "")
    else:
        how = f"may not be at its safe value ({with_unit(out.safe, out.unit)})"
    by = f" ({out.responsible}, PID {out.responsible_pid})" if out.responsible and out.responsible_pid != me_pid else ""
    return f"{out.channel} {how}{by}"


def by_the_record(boards: Mapping[str, InstrumentConfig]) -> dict[str, dict[str, str]]:
    """The service cannot be reached: what it has noted down before it switched something on."""
    noted = ObligationStore(service_dir(), BOARDS_FILE).entries()
    left = {}
    for ident, config in boards.items():
        records = noted.get(record_key(config.model, config.endpoint), {}).get("records") or ()
        left[ident] = {name: f"{name} may be on: the MetriDeck service cannot be reached"
                       for record in records for name in record.get("outputs", ())}
    return left
