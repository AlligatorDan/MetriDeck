"""The compiled profile of a power supply or electronic load: what the output engine relies on, checked once.

`compiled(profile)` resolves the limits one bound at a time, refuses a profile that leaves a setting without a
limit or an identity check, and gives the engine strict parsers for the replies it takes as evidence: an output
state or a setpoint is read only from a reply that says exactly that and nothing else. Measurements keep the
permissive parser of `scpi_profile`, which is right for them.

It also says which raw queries may reach a protected instrument: only the profile's own single queries.
"""
from __future__ import annotations

import math
import re
import string
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from ..drivers.protocols import Measurement, SafeStateResult
from ..drivers.scpi_profile import (LOAD_INPUT, CommandSpec, ScpiProfile, _effective_scale_offset,
                                    parse_scpi_measurement)
from ..errors import ProtocolError

_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_HEX = re.compile(r"^(?:0[xX])?[0-9A-Fa-f]+$")
_PLAIN_STATES = {"1": True, "ON": True, "TRUE": True, "0": False, "OFF": False, "FALSE": False}
_DEFAULT_MODES = {"CC": "CURRent", "CV": "VOLTage", "CR": "RESistance", "CP": "POWer"}
_SUPPLY_BOUNDS = ("v_max", "i_max")
_OUTCOMES = ("confirmed", "unconfirmed", "failed")


_ONE_QUERY = re.compile(r"[\x21-\x7e]+\?( [\x21-\x7e]+)?")     # a header ending in ?, and one argument


def _normal(cmd: str) -> str:
    return " ".join(cmd.split()).upper()


def _short_form(word: str) -> str:
    """`CURRent` -> `CURR`: the upper-case letters of a SCPI keyword."""
    return "".join(c for c in word if c.isupper()) or word.upper()


@dataclass(frozen=True)
class ProtectedProfile:
    """A supply or load profile, compiled. Built by `compiled()`, never directly."""

    profile: ScpiProfile
    kind: Literal["supply", "load"]
    outputs: tuple[str, ...]                    # what Safe State switches off
    settable: tuple[str, ...]                   # supply channels with settings; a load's input
    modes: dict[str, str]                       # a load's canonical mode -> its SCPI word
    late_command_window_s: float
    limits: dict[tuple[str, str], float] = field(repr=False)
    queries: dict[str, str] = field(repr=False)    # a query as written, normalised -> the profile's own text

    @property
    def name(self) -> str:
        return self.profile.display_name

    # ---- identity and limits ----------------------------------------------------------------------
    def identity_ok(self, idn: str) -> bool:
        return bool(re.search(self.profile.idn_match, idn or ""))

    def limit(self, scope: str, bound: str) -> float:
        """A supply: `scope` a channel, `bound` v_max or i_max. A load: `scope` a mode, `bound` max."""
        return self.limits[(scope, bound)]

    # ---- outputs ----------------------------------------------------------------------------------
    def reportable(self, channel: str) -> bool:
        return self.profile.state_spec(channel) is not None

    def switch_command(self, channel: str, on: bool) -> str:
        return self.profile.switch_command(channel, on)

    def switch_settle_s(self) -> float:
        return self.spec("set_input" if self.kind == "load" else "set_output").settle_ms / 1000.0

    def state_query(self, channel: str) -> str:
        spec = self.profile.state_spec(channel)
        if spec is None or not spec.query:
            raise ProtocolError(f"{self.name} cannot report {channel}")
        return spec.query.format(ch=channel)

    def parse_state(self, channel: str, reply: str) -> bool:
        """ON or OFF, from a reply that says exactly that. Anything else raises `ProtocolError`."""
        spec = self.profile.state_spec(channel)
        if spec is None:
            raise ProtocolError(f"{self.name} cannot report {channel}")
        text = str(reply or "").strip()
        if spec.bitmask:
            if not _HEX.match(text):
                raise ProtocolError(f"{self.name} {channel}: {text!r} is not a status register")
            return bool((int(text, 16) >> int(spec.bitmask[channel])) & 1)
        state = _PLAIN_STATES.get(text.upper())
        if state is None:
            raise ProtocolError(f"{self.name} {channel}: {text!r} is neither ON nor OFF")
        return state

    # ---- settings ---------------------------------------------------------------------------------
    def spec(self, name: str) -> CommandSpec:
        spec = self.profile.commands.get(name)
        if spec is None:
            raise ProtocolError(f"{self.name} has no command {name!r}")
        return spec

    def setpoint_write(self, name: str, channel: str | None, value: float) -> str:
        spec = self.spec(name)
        assert spec.write is not None
        return spec.write.format(ch=channel, value=value)

    def sent_value(self, name: str, value: float) -> float:
        """The number that the instrument gets for `value`: what is sent has the decimals of the profile's command."""
        for _text, placeholder, spec, _conversion in string.Formatter().parse(self.spec(name).write or ""):
            if placeholder == "value":
                try:
                    return float(format(value, spec or ""))
                except ValueError:
                    break                       # (not a plain number, such as 50%)
        return value

    def setpoint_query(self, name: str, channel: str | None = None) -> str | None:
        spec = self.profile.commands.get(name)
        return None if spec is None or not spec.query else spec.query.format(ch=channel)

    def parse_setpoint(self, name: str, reply: str, *, identity: str | None = None) -> float:
        """The one number in a setpoint readback, with at most its own unit after it."""
        spec = self.spec(name)
        unit = re.escape(spec.unit) if spec.unit else ""
        m = re.match(rf"^\s*({_NUMBER})\s*(?:{unit})?\s*$" if unit else rf"^\s*({_NUMBER})\s*$",
                     str(reply or ""), re.IGNORECASE)
        if m is None:
            raise ProtocolError(f"{self.name}: {reply!r} is not a {name.removeprefix('set_')} setting")
        scale, offset = _effective_scale_offset(spec, identity)
        value = float(m.group(1)) * scale + offset
        if not math.isfinite(value):
            raise ProtocolError(f"{self.name}: {reply!r} is not a finite setting")
        return value

    def tolerance(self, name: str) -> float:
        return self.spec(name).verify_tol

    def settle_s(self, name: str) -> float:
        return self.spec(name).settle_ms / 1000.0

    def measure(self, name: str, channel: str | None, reply: str, *, identity: str | None = None) -> Measurement:
        return parse_scpi_measurement(reply, self.spec(name), identity=identity)

    def measure_query(self, name: str, channel: str | None = None) -> str | None:
        return self.setpoint_query(name, channel)

    # ---- a load's modes ---------------------------------------------------------------------------
    def level_command(self, mode: str) -> str:
        name = f"set_level_{mode.lower()}"
        return name if name in self.profile.commands else "set_level"

    def mode_write(self, mode: str) -> str:
        spec = self.spec("set_mode")
        assert spec.write is not None
        return spec.write.format(mode=self.modes[mode])

    def known_mode(self, mode: str) -> str:
        """A canonical mode (CC, CV, CR, CP) from what a person or script wrote. Raises `ValueError`."""
        token = str(mode or "").strip().upper()
        for canon, word in self.modes.items():
            if token in (canon, word.upper(), _short_form(word)):
                return canon
        raise ValueError(f"unknown load mode {mode!r} for {self.name} (choose from: {', '.join(self.modes)})")

    def parse_mode(self, reply: str) -> str:
        """The canonical mode from the load's own reply, which must be one of its mode words."""
        try:
            return self.known_mode(reply)
        except ValueError:
            raise ProtocolError(f"{self.name}: {reply!r} is not one of its modes") from None

    # ---- raw access -------------------------------------------------------------------------------
    def canonical_query(self, cmd: str) -> str | None:
        """The profile's own text of `cmd` (what is sent), if it is one of its queries written on one line with
        nothing else (the only raw SCPI a protected instrument takes); else None."""
        if not isinstance(cmd, str) or ";" in cmd or not cmd.isascii() or not cmd.isprintable():
            return None
        return self.queries.get(_normal(cmd))


_CACHE: dict[int, tuple[ScpiProfile, ProtectedProfile]] = {}
_CACHE_LOCK = threading.Lock()


def compiled(profile: ScpiProfile) -> ProtectedProfile:
    """The compiled form of a supply or load profile. Raises `ValueError` for one the engine cannot trust."""
    with _CACHE_LOCK:
        hit = _CACHE.get(id(profile))
        if hit is not None and hit[0] is profile:
            return hit[1]
    result = _compile(profile)
    with _CACHE_LOCK:
        _CACHE[id(profile)] = (profile, result)
    return result


def _compile(p: ScpiProfile) -> ProtectedProfile:
    source = p.id
    if p.archetype not in ("power_stimulus", "electronic_load"):
        raise ValueError(f"{source}: not a power supply or electronic load")
    supply = p.archetype == "power_stimulus"
    if not p.idn_match:
        raise ValueError(f"{source}: a supply or load needs idn_match, so that the wrong instrument at its address "
                         "is never switched")
    folded = [ch.casefold() for ch in p.switches]
    if len(set(folded)) != len(folded):
        raise ValueError(f"{source}: a channel is named twice: {', '.join(p.switches)}")
    if p.late_command_window_ms < 0:
        raise ValueError(f"{source}: late_command_window_ms must be >= 0")

    for name, spec in p.commands.items():
        if spec.query or spec.readback_verify:
            if not (math.isfinite(spec.verify_tol) and spec.verify_tol > 0):
                raise ValueError(f"{source}: command {name!r} verify_tol must be a positive finite number, "
                                 f"not {spec.verify_tol!r}")
        if not (math.isfinite(spec.scale) and spec.scale != 0 and math.isfinite(spec.offset)):
            raise ValueError(f"{source}: command {name!r} has an invalid scale or offset")
        if spec.write and (spec.scale, spec.offset) != (1.0, 0.0):
            raise ValueError(f"{source}: command {name!r} has a scale or offset, which only readings can have: a setting is "
                             "sent as it is, and its readback would not match")

    limits: dict[tuple[str, str], float] = {}
    if supply:
        settable = p.channels or ("CH1",)
        for name in ("set_voltage", "set_current"):
            if name not in p.commands or not p.commands[name].write:
                raise ValueError(f"{source}: a supply needs {name!r} with a 'write' command")
        default = p.limits.get("default", {})
        for ch in settable:
            own = p.limits.get(ch, {})
            for bound in _SUPPLY_BOUNDS:
                value = own.get(bound, default.get(bound))
                if value is None:
                    raise ValueError(f"{source}: {ch} has no {bound} limit (limits.{ch} or limits.default)")
                limits[(ch, bound)] = value
        modes: dict[str, str] = {}
    else:
        settable = (LOAD_INPUT,)
        modes = {k.upper(): v for k, v in (p.modes or _DEFAULT_MODES).items()}
        if "set_mode" not in p.commands or not p.commands["set_mode"].write:
            raise ValueError(f"{source}: a load needs 'set_mode' with a 'write' command")
        for mode in modes:
            level = f"set_level_{mode.lower()}"
            spec = p.commands.get(level) or p.commands.get("set_level")
            if spec is None or not spec.write:
                raise ValueError(f"{source}: no command sets the {mode} level ({level!r} or 'set_level')")
            value = p.limits.get(mode, {}).get("max")
            if value is None:
                raise ValueError(f"{source}: the {mode} level has no limit (limits.{mode}.max)")
            limits[(mode, "max")] = value

    queries = {"*IDN?": "*IDN?"}
    for name, spec in p.commands.items():
        if not spec.query:
            continue
        for ch in (p.switches if "{ch}" in spec.query else (None,)):
            text = spec.query.format(ch=ch)
            if ";" in text or not _ONE_QUERY.fullmatch(text):
                raise ValueError(f"{source}: {name}.query {text!r} is not a single query on one line (a header "
                                 "ending in ?, and at most one argument)")
            queries[_normal(text)] = text
    if supply and len(settable) > 1:
        for name in ("set_voltage", "set_current", "read_voltage", "read_current"):
            spec = p.commands.get(name) or CommandSpec()
            for attr, template in (("write", spec.write), ("query", spec.query)):
                if template and "ch" not in {field_name for _text, field_name, *_ in string.Formatter().parse(template)}:
                    raise ValueError(f"{source}: command {name!r} {attr} must contain {{ch}} when there are several "
                                     "channels, or it is about whichever one is selected")
    return ProtectedProfile(profile=p, kind="supply" if supply else "load", outputs=p.switches,
                            settable=tuple(settable), modes=modes,
                            late_command_window_s=p.late_command_window_ms / 1000.0, limits=limits,
                            queries=queries)


# ---- Safe State results ----------------------------------------------------------------------------------
def validate_results(results: Iterable[SafeStateResult], expected: Iterable[str]) -> list[SafeStateResult]:
    """Exactly one well-formed result for each expected output, in the expected order. Raises `ProtocolError`."""
    wanted = list(expected)
    by_channel: dict[str, SafeStateResult] = {}
    for r in results:
        if not isinstance(r, SafeStateResult) or r.channel not in wanted or r.channel in by_channel:
            raise ProtocolError(f"unexpected or repeated result {r!r}")
        if r.outcome not in _OUTCOMES or not isinstance(r.detail, str):
            raise ProtocolError(f"malformed result {r!r}")
        by_channel[r.channel] = r
    missing = [ch for ch in wanted if ch not in by_channel]
    if missing:
        raise ProtocolError(f"no result for {', '.join(missing)}")
    return [by_channel[ch] for ch in wanted]


def decode_results(raw: Any, expected: Iterable[str]) -> list[SafeStateResult]:
    """Results as they came over the wire. Never raises: an answer that is not complete and well formed
    confirms nothing, and every expected output is `failed`."""
    wanted = list(expected)
    try:
        if not isinstance(raw, list):
            raise ProtocolError(f"results are a {type(raw).__name__}")
        results = []
        for item in raw:
            if (not isinstance(item, dict) or set(item) - {"channel", "outcome", "detail"}
                    or not isinstance(item.get("channel"), str) or not isinstance(item.get("outcome"), str)
                    or not isinstance(item.get("detail", ""), str)):
                raise ProtocolError(f"malformed result {item!r}")
            results.append(SafeStateResult(item["channel"], item["outcome"], item.get("detail", "")))
        return validate_results(results, wanted)
    except ProtocolError as exc:
        return [SafeStateResult(ch, "failed", f"the answer about the outputs was incomplete or malformed: {exc}")
                for ch in wanted]


__all__ = ["ProtectedProfile", "compiled", "decode_results", "validate_results"]
