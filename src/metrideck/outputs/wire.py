"""The engine's results as they cross the service's wire, and back. Plain JSON both ways; the client rebuilds the
same frozen types the engine returns, so code above it cannot tell a remote engine from a local one."""
from __future__ import annotations

import dataclasses
import math
import time
from typing import Any

from ..drivers.protocols import SafeStateResult
from .engine import ApplyResult, Auth, EngineStatus, OutputView, OverrideResult, PreserveReport, StopResult

PROTECTED_VERSION = 5       # 2: decisions carry their age, incarnation and OFF generation (review of 2026-12-20);
                            # 3: every change says when it was decided and until when it is waited for, and its
                            # result comes with the view it was taken in (review of 2026-12-21); 4: an ON can carry
                            # the settings it was decided on (`expect_volts`, `expect_amps`, `expect_level`);
                            # 5: a program says that it has received that something is ON (`out_told`), and only
                            # such an ON is left on when it ends
CAPABILITY = f"protected_outputs/{PROTECTED_VERSION}"


def to_wire(obj: Any) -> Any:
    """A result of the engine as JSON-ready data."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_wire(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, (list, tuple)):
        return [to_wire(x) for x in obj]
    return obj


def auth_from(d: dict | None) -> Auth | None:
    return None if d is None else Auth(str(d["session"]), int(d["epoch"]))


def results_from(items: list | None) -> tuple[SafeStateResult, ...]:
    return tuple(SafeStateResult(str(r["channel"]), r["outcome"], str(r.get("detail", ""))) for r in items or ())


def stop_from(d: dict | None) -> StopResult | None:
    if d is None:
        return None
    return StopResult(int(d["revision"]), results_from(d["results"]), str(d["by"]), float(d["at"]),
                      d.get("request_id"), bool(d.get("duplicate", False)), str(d.get("record_error") or ""))


def output_from(d: dict) -> OutputView:
    names = {f.name for f in dataclasses.fields(OutputView)}
    return OutputView(**{k: v for k, v in d.items() if k in names})


def status_from(d: dict) -> EngineStatus:
    names = {f.name for f in dataclasses.fields(EngineStatus)}
    kw = {k: v for k, v in d.items() if k in names}
    kw["outputs"] = tuple(output_from(o) for o in d["outputs"])
    kw["last_stop"] = stop_from(d.get("last_stop"))
    return EngineStatus(**kw)


def _on_from(d: dict) -> tuple[tuple[str, int], ...]:
    return tuple((str(ch), int(gen)) for ch, gen in d.get("on") or ())


def apply_from(d: dict) -> ApplyResult:
    moved = d.get("moved")
    return ApplyResult(str(d["channel"]), auth_from(d["auth"]), output_from(d["output"]),
                       bool(d.get("duplicate", False)), None if not moved else (int(moved[0]), int(moved[1])),
                       status_from(d["view"]), _on_from(d))


def preserve_from(d: dict) -> PreserveReport:
    return PreserveReport(tuple(d.get("errors", ())), tuple(d.get("notes", ())), _on_from(d))


def override_from(d: dict) -> OverrideResult:
    return OverrideResult(str(d["revoked"]), results_from(d["results"]), auth_from(d["auth"]),
                          d.get("granted") is True, tuple(str(c) for c in d.get("open") or ()),
                          str(d.get("why") or ""))


def _finite_time(at: int | float) -> bool:
    try:
        return math.isfinite(float(at))
    except OverflowError:
        return False


def checked_stop_from(d: Any, expected: list[str], request_id: str | None = None) -> StopResult:
    """A Safe State's result, strictly, and never an exception: exactly one well-formed result per expected
    output, in a well-formed answer, about this request (`request_id`), or every output is `failed` (an
    answer that is incomplete, malformed or about another request confirms nothing)."""
    from .profile import decode_results

    why = None
    if not isinstance(d, dict):
        why = f"the answer is a {type(d).__name__}"
    else:
        revision, by, at, rid = d.get("revision"), d.get("by"), d.get("at"), d.get("request_id")
        if isinstance(revision, bool) or not isinstance(revision, int):
            why = f"its revision is {revision!r}"
        elif not isinstance(by, str) or isinstance(at, bool) or not isinstance(at, (int, float)):
            why = "it does not say who asked for it, or when"
        elif not _finite_time(at):
            why = "its time is not a usable number"
        elif not isinstance(d.get("duplicate", False), bool) or not isinstance(d.get("record_error", ""), str):
            why = "it is malformed"
        elif request_id is not None and rid != request_id:
            why = f"it is about another request ({rid!r}, not {request_id!r})"
    if why is not None:
        failed = tuple(SafeStateResult(ch, "failed", f"the answer about the outputs was not usable: {why}")
                       for ch in expected)
        return StopResult(-1, failed, "unknown", time.time(), request_id)
    return StopResult(revision, tuple(decode_results(d.get("results"), expected)), by, float(at), rid,
                      d.get("duplicate", False), d.get("record_error", ""))
