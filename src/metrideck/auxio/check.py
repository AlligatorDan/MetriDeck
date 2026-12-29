"""Testing a finished board: set outputs, read them back, and see whether the board goes safe by itself. It is what
`metrideck io check` does, and **Check board…** in the window."""
from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ..errors import ControlDenied, DsoError, SafeStateLatched
from .driver import IoDriver
from .types import Value, with_unit


@dataclass(frozen=True)
class CheckResult:
    read_back: dict[str, Value | None]      # what the board said after each was set; what it was told, if it cannot say
    goes_safe_by_itself: bool | None        # None: that was not looked at
    to_confirm: list[str]                   # these were told their safe value and cannot report themselves
    problems: list[str]


def check_board(drv: IoDriver, wanted: Mapping[str, Value], say: Callable[[str], None]) -> CheckResult:
    """IT SWITCHES what is in `wanted`, and says each step as it happens. Whatever becomes of it, everything that this has
    switched is made safe at the end. `say` may raise something, to go no further."""
    try:
        read_back = {}
        for name, value in wanted.items():
            spec = drv.profile.outputs[name]
            read_back[name] = drv.set(name, value)
            reads = f"reads {with_unit(read_back[name], spec.unit)}" if spec.readback else \
                "it cannot report itself: look at it"
            say(f"{name}: set to {with_unit(value, spec.unit)}, {reads}")
        timer, problems = _look_for_its_timer(drv, say)
    except (ControlDenied, SafeStateLatched):       # (then somebody else has seen to it)
        raise
    except BaseException:
        if drv.has_changed:
            with contextlib.suppress(DsoError):
                drv.all_safe()
        raise
    to_confirm = [r.channel for r in drv.all_safe() if r.outcome == "unconfirmed"]
    try:
        say(f"{', '.join(to_confirm)} was told its safe value and cannot report itself: look at it" if to_confirm
            else "everything is at its safe value again")
    except BaseException:
        if not problems:                            # (stopped just now, but what was found counts all the same)
            raise
    return CheckResult(read_back, timer, to_confirm, problems)


def silence_s(timeout_s: float) -> float:
    """So long nothing is said to a board that should go safe by itself after `timeout_s`."""
    return 1.5 * timeout_s + 1


def _look_for_its_timer(drv: IoDriver, say: Callable[[str], None]) -> tuple[bool | None, list[str]]:
    """Say nothing to the board for longer than its file allows, and see what its outputs then do. None: not seen."""
    view = drv.status(refresh=False)
    outs = {name: out for name, out in drv.profile.outputs.items() if out.readback}
    before = {o.channel: o.value for o in view.outputs}
    away = [name for name, out in outs.items() if before[name] is not None and not out.same(before[name], out.safe)]
    if not view.goes_safe_by_itself:
        say("no `keepalive` in its file: what is on stays on if this PC fails")
        return None, []
    if not away:
        say("whether it goes safe by itself was not looked at: name an output that can be read back, with a value that is "
            "not its safe one")
        return None, []
    seconds = silence_s(view.timeout_s)
    say(f"no word to the board for {seconds:g} s ...")
    after, problems = drv.check_timer(seconds), []
    for name, out in outs.items():
        now, safe_value = after[name], with_unit(out.safe, out.unit)
        if now.value is None:
            problems.append(f"{name}: no value after the silence ({now})")
        elif out.same(now.value, out.safe):
            continue
        elif name in away and out.same(now.value, before[name]):
            problems.append(f"{name} did NOT go safe by itself: after {seconds:g} s without contact it still reads "
                            f"{with_unit(now.value, out.unit)}")
        else:
            problems.append(f"{name}: the board set it to {with_unit(now.value, out.unit)}, the file says {safe_value}")
    if not problems:
        say(f"went safe by itself: {', '.join(away)}, within {seconds:g} s without contact (by its file: after "
            f"{view.timeout_s:g} s)")
    return not problems, problems
