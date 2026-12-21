"""The engine's results as they cross the service's wire, and back. Plain JSON both ways; the client rebuilds the
same frozen types the engine returns, so code above it cannot tell a remote engine from a local one."""
from __future__ import annotations

import dataclasses
from typing import Any

from ..drivers.protocols import SafeStateResult
from .engine import ApplyResult, Auth, EngineStatus, OutputView, OverrideResult, PreserveReport, StopResult

PROTECTED_VERSION = 2       # 2: decisions carry their age, incarnation and OFF generation (review of 2026-12-20)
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


def apply_from(d: dict) -> ApplyResult:
    moved = d.get("moved")
    return ApplyResult(str(d["channel"]), auth_from(d["auth"]), output_from(d["output"]),
                       bool(d.get("duplicate", False)), None if not moved else (int(moved[0]), int(moved[1])))


def preserve_from(d: dict) -> PreserveReport:
    return PreserveReport(tuple(d.get("errors", ())), tuple(d.get("notes", ())))


def override_from(d: dict) -> OverrideResult:
    return OverrideResult(str(d["revoked"]), results_from(d["results"]), auth_from(d["auth"]),
                          d.get("granted") is True, tuple(str(c) for c in d.get("open") or ()),
                          str(d.get("why") or ""))


def checked_stop_from(d: dict | None, expected: list[str]) -> StopResult | None:
    """A Safe State's result, strictly: exactly one well-formed result per expected output, or every output is
    `failed` (an answer that is incomplete confirms nothing)."""
    from .profile import decode_results

    stop = stop_from(d)
    if stop is None:
        return None
    return dataclasses.replace(stop, results=tuple(decode_results((d or {}).get("results"), expected)))
