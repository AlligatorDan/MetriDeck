"""Turn a scope-service status dict into what MetriDeck's status bar shows and what it may do (no Qt)."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Literal

from ..auxio.journal import hms
from ..auxio.types import IoView
from ..auxio.wire import view_from

SERVICE_DOWN = "scope service not running"
SCOPE_DOWN = "scope not connected"
NOT_AVAILABLE = "Not available"
REMOVING = "Being removed"
FREE = "Free"
LOCKED = "Locked by a Safe State"
NOT_CONNECTED = "not connected"
_RECENT_S = 60.0                    # an error of a board counts as one for so long; after that it is only in its list


@dataclass
class StatusView:
    color: Literal["grey", "green", "amber", "red"]
    text: str
    holder: dict | None
    can_use_scope: bool
    reason: str | None                 # why scope controls are disabled (tooltip), None when usable
    settings_locked_by: str | None     # "<name> (PID <pid>)" of a share client other than MetriDeck


def is_me(holder: dict | None, me_pid: int) -> bool:
    """The holder is this MetriDeck (its gui client)."""
    return holder is not None and holder.get("pid") == me_pid and holder.get("kind") == "gui"


def _for_instrument(client: dict, instrument: str) -> bool:
    """A client of this instrument. A protocol-1 status names no instrument, so its clients are the Hantek's."""
    return client.get("instrument") in (None, instrument)


def _locked_by(clients: list[dict], me_pid: int, instrument: str = "hantek") -> str | None:
    for c in clients:
        if c.get("share") and not is_me(c, me_pid) and _for_instrument(c, instrument):
            return f"{c.get('name', '?')} (PID {c.get('pid', '?')})"
    return None


def view(status: dict | None, me_pid: int) -> StatusView:
    """The Hantek's place in `status` as returned by the service (None = the service is not running)."""
    if status is None:
        return StatusView("red", "Scope service not running", None, False, SERVICE_DOWN, None)
    holder = status.get("holder")
    locked = _locked_by(status.get("clients") or [], me_pid)
    if status.get("usb") == "error":
        return StatusView("red", "Scope not connected", holder, False, SCOPE_DOWN, locked)
    if holder is None:
        return StatusView("green", FREE, None, True, None, locked)
    name = holder.get("name", "?")
    text = f"In use by {name} (PID {holder.get('pid', '?')})"
    if holder.get("since") is not None:
        text += " since " + time.strftime("%H:%M", time.localtime(holder["since"]))
    if holder.get("activity"):
        text += f" · {holder['activity']}"
    # MetriDeck itself, or another gui holding for a single action: we just queue briefly behind it
    usable = is_me(holder, me_pid) or holder.get("kind") == "gui"
    return StatusView("amber", text, holder, usable, None if usable else f"waiting for {name}", locked)


def board_of(public: dict | None) -> IoView | None:
    """What the service publishes about an I/O board. None: nothing, or nothing that this version understands."""
    try:
        return view_from((public or {})["io"])
    except (KeyError, TypeError, ValueError):
        return None


def board_view(board: IoView | None, me_pid: int, unusable: str = "") -> tuple[str, str]:
    """The dot of an I/O board, and the same in words. `unusable`: what is wrong with its description file."""
    if unusable:
        return "red", f"its description file cannot be used: {unusable}"
    if board is None:
        return "grey", NOT_CONNECTED
    if board.contact == "lost":
        return "red", "no contact" + (f" since {hms(board.lost_since)}" if board.lost_since else "")
    if board.lock is not None:
        return "amber", f"locked by the Safe State of {board.lock.by} at {hms(board.lock.at)}"
    if board.contact == "closed":
        return "grey", NOT_CONNECTED
    if board.last_error is not None and abs(time.time() - board.last_error.last_at) < _RECENT_S:
        return "amber", "has an error"
    if board.controller is None or board.controller_pid == me_pid:
        return "green", "connected"
    name = "another MetriDeck window" if board.controller_name == "MetriDeck" else board.controller_name
    return "green", f"connected, controlled by {name}"


def instrument_view(public: dict | None, me_pid: int) -> StatusView:
    """One entry of a protocol-2 status's `instruments` dict, as the instrument list and a meter panel show
    it (None: no service, a service too old to publish it, or an instrument it does not have).

    `can_use_scope` is what a panel may do here: every meter operation opens the port again, so a slot in
    `error` is retryable; `reason` is what a disabled control's tooltip says.
    """
    if public is None:
        return StatusView("red", NOT_AVAILABLE, None, False, NOT_AVAILABLE, None)
    if public.get("retiring"):
        return StatusView("amber", REMOVING, None, False, REMOVING, None)
    if "io" in public:                              # (it can be read, whoever controls it)
        return StatusView(*board_view(board_of(public), me_pid), None, True, None, None)
    if public.get("state") == "error":
        error = public.get("error") or "not connected"
        return StatusView("red", error, None, True, None, None)
    holder = public.get("holder")
    if holder is not None and not is_me(holder, me_pid):
        name = holder.get("name", "?")
        text = f"In use by {name} (PID {holder.get('pid', '?')})"
        if public.get("since") is not None:      # the slot says when it took the meter, as `view` reads it
            text += " since " + time.strftime("%H:%M", time.localtime(public["since"]))
        # another gui holds it between two of its own actions: our next one only queues behind it
        usable = holder.get("kind") == "gui"
        return StatusView("amber", text, holder, usable, None if usable else f"waiting for {name}", None)
    outputs = public.get("outputs") if isinstance(public.get("outputs"), dict) else {}
    if outputs.get("controller") is not None and outputs.get("controller_pid") != me_pid:
        # a supply or load that another program controls: reading it goes on
        return StatusView("amber", f"Controlled by {outputs.get('controller_name') or '?'} "
                                   f"(PID {outputs.get('controller_pid') or '?'})", None, True, None, None)
    if outputs.get("latched"):
        return StatusView("amber", LOCKED, None, True, None, None)
    return StatusView("green", FREE, None, True, None, None)
