"""What is on at the bench, from the status that the service publishes: outputs of supplies and loads that are on, and
outputs of I/O boards that are away from their safe value. Only what is known; no reading, and no power."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OnNow:
    """`sure`: the instrument says so itself. Otherwise it may be."""

    instrument: str
    text: str
    sure: bool


def what_is_on(status: Mapping[str, Any] | None) -> list[OnNow]:
    status = status or {}
    found: list[OnNow] = []
    for ident, entry in (status.get("instruments") or {}).items():
        for how, of in ((_supply, entry.get("outputs")), (_board, entry.get("io"))):
            for out in (of or {}).get("outputs") or ():
                found += (OnNow(ident, f"{ident} {out.get('channel', '?')} {text}", sure) for text, sure in how(out))
    for left in status.get("io_left") or ():            # by boards that are no longer in the list
        where = f"{left.get('model')} on {left.get('endpoint')}"
        found += (OnNow(where, f"{where} {name} may not be safe", False) for name in left.get("outputs") or ())
    return found


def _by(out: Mapping[str, Any]) -> str:
    return f" (set by {out['responsible']})" if out.get("responsible") else ""


def _supply(out: Mapping[str, Any]) -> Iterator[tuple[str, bool]]:
    if out.get("state") == "on":
        yield "is on" + _by(out), True
    elif out.get("needs_off") or out.get("state") == "unknown" and (out.get("last_command") or out.get("uncertain")):
        yield "may be on" + _by(out), False


def _board(out: Mapping[str, Any]) -> Iterator[tuple[str, bool]]:
    state, asked, safe = out.get("state"), out.get("asked"), out.get("safe")

    def value(v: object) -> str:
        return f"{v if isinstance(v, str) else format(v, 'g')} {out.get('unit') or ''}".rstrip()
    if state == "away" and out.get("value") is not None:
        yield f"is at {value(out['value'])}, not at {value(safe)}" + _by(out), True
    elif state == "sent" and asked is not None and asked != safe:
        yield f"was told {value(asked)}, and cannot report itself" + _by(out), False
    elif state in ("away", "unknown") and asked is not None and asked != safe:
        yield f"may be at {value(asked)}" + _by(out), False
    elif state == "away" or state == "unknown" and out.get("on_record"):
        yield "may not be at its safe value" + _by(out), False
