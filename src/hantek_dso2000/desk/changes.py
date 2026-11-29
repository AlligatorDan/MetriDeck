"""Grouped setting changes from Scope Desk's controls, mapped onto the Scope API (no Qt)."""
from __future__ import annotations

from ..scope import Scope

TRIGGER_MODES = ("pulse", "slope_time", "timeout", "interval", "runt", "video")
SETTING_GROUPS = ("ch1", "ch2", "timebase", "trigger", "trigger_mode", "gen")


def validate(changes: dict) -> None:
    """Raise ValueError (before anything is sent) for an unknown group, a non-dict value or trigger mode."""
    if not isinstance(changes, dict):
        raise ValueError(f"setting changes must be a dict, got {changes!r}")
    for key, val in changes.items():
        if key not in SETTING_GROUPS:
            raise ValueError(f"unknown setting group {key!r}; choose from {', '.join(SETTING_GROUPS)}")
        if not isinstance(val, dict):
            raise ValueError(f"setting group {key!r} needs a dict of values, got {val!r}")
        if key == "trigger_mode" and val.get("mode") not in TRIGGER_MODES + ("edge",):
            raise ValueError(f"trigger mode must be one of edge, {', '.join(TRIGGER_MODES)}, got {val.get('mode')!r}")


def apply_group(scope: Scope, key: str, values: dict) -> None:
    val = dict(values)
    if key in ("ch1", "ch2"):
        scope.channel(int(key[2])).set(**val)
    elif key == "timebase":
        scope.timebase.set(**val)
    elif key == "trigger":
        sweep = val.pop("sweep", None)
        if val:
            scope.trigger.edge(**val)
        if sweep is not None:
            scope.trigger.sweep = sweep
    elif key == "trigger_mode":
        mode = val.pop("mode")
        getattr(scope.trigger, mode)(**val)
    elif key == "gen":
        gen = scope.gen
        enabled = val.pop("enabled", None)
        if val:                             # Generator.set needs the whole carrier: keep what isn't given
            args = {"shape": gen.shape, "freq": gen.freq, "amplitude": gen.amplitude, "offset": gen.offset}
            args.update(val)
            gen.set(**args)
        if enabled is not None:
            gen.enabled = bool(enabled)
