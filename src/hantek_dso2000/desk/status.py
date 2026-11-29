"""Turn a scope-service status dict into what Scope Desk's status bar shows and what it may do (no Qt)."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Literal

SERVICE_DOWN = "scope service not running"
SCOPE_DOWN = "scope not connected"


@dataclass
class StatusView:
    color: Literal["green", "amber", "red"]
    text: str
    holder: dict | None
    can_use_scope: bool
    reason: str | None                 # why scope controls are disabled (tooltip), None when usable
    settings_locked_by: str | None     # "<name> (PID <pid>)" of a share client other than Scope Desk


def is_me(holder: dict | None, me_pid: int) -> bool:
    """The holder is this Scope Desk (its gui client)."""
    return holder is not None and holder.get("pid") == me_pid and holder.get("kind") == "gui"


def _locked_by(clients: list[dict], me_pid: int) -> str | None:
    for c in clients:
        if c.get("share") and not is_me(c, me_pid):
            return f"{c.get('name', '?')} (PID {c.get('pid', '?')})"
    return None


def view(status: dict | None, me_pid: int) -> StatusView:
    """`status` as returned by the service (None = the service is not running)."""
    if status is None:
        return StatusView("red", "Scope service not running", None, False, SERVICE_DOWN, None)
    holder = status.get("holder")
    locked = _locked_by(status.get("clients") or [], me_pid)
    if status.get("usb") == "error":
        return StatusView("red", "Scope not connected", holder, False, SCOPE_DOWN, locked)
    if holder is None:
        return StatusView("green", "Scope free", None, True, None, locked)
    name = holder.get("name", "?")
    text = f"In use by {name} (PID {holder.get('pid', '?')})"
    if holder.get("since") is not None:
        text += " since " + time.strftime("%H:%M", time.localtime(holder["since"]))
    if holder.get("activity"):
        text += f" · {holder['activity']}"
    # Scope Desk itself, or another gui holding for a single action: we just queue briefly behind it
    usable = is_me(holder, me_pid) or holder.get("kind") == "gui"
    return StatusView("amber", text, holder, usable, None if usable else f"waiting for {name}", locked)
