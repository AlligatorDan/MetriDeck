"""Declarative YAML/TOML SCPI profile schema, driver engine, and deterministic `--fake` simulator.

Supports firmware quirk hooks:
- Profile-wide `pacing_ms` and per-command `settle_ms` delays (e.g. Siglent SPD ~300 ms relay settle).
- Response parsing via `regex`, numeric `scale` / `offset` transforms, conditional firmware `quirks`
  (e.g. OWON XDM1041 `FREQ` bug gated on firmware IDN), hex `bitmask` status decoding (e.g. Siglent
  SPD3303X `SYSTem:STATus?`), and anchored `overload_pattern` detection (`9.9E37`, `OL`, etc.).
- Per-channel / per-mode setpoint `limits`, strict `readback_verify` checks (rejecting `None` /
  unparseable readbacks), and multi-channel `safe_state()` / setpoint-restoring `preserved()` rollback
  for `PowerStimulus` and `ElectronicLoad` profiles.

An output counts as OFF only once the instrument has said so: switching reads the state back where the
instrument can report it, and a state that could not be read is unknown, never OFF.
"""
from __future__ import annotations

import atexit
import contextlib
import functools
import logging
import math
import re
import string
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml

from ..errors import DsoError, InstrumentMismatch, ProtocolError, SafeStateError
from ..instruments.models import ModelDescription
from ..transport import FakeScpiTransport, SerialScpiTransport, TcpSocketTransport, Transport, VisaTransport
from .protocols import LoadReading, Measurement, OutputState, PowerReading, SafeStateResult

if TYPE_CHECKING:
    from ..service.launch import ServiceWatch

log = logging.getLogger(__name__)

Archetype = Literal["scalar_meter", "power_stimulus", "electronic_load"]
ConnectionKind = Literal["tcp", "serial", "visa"]

_VALID_ARCHETYPES = frozenset({"scalar_meter", "power_stimulus", "electronic_load"})
_VALID_CONNECTIONS = frozenset({"tcp", "serial", "visa"})
_ALLOWED_TEMPLATE_FIELDS = frozenset({"ch", "value", "on_off", "on_10", "mode", "cmd"})
# Prefer standalone numeric tokens (not digits embedded inside headers like "CH1:VOLT 5.0")
_STANDALONE_FLOAT_RE = re.compile(r"(?:^|[\s,=])([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)(?=$|[\s,A-Za-zΩ°%])")
_FLOAT_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
LOAD_INPUT = "input"        # what an electronic load's one switch is called where a supply has a channel name
_LOAD_MODES = ("CC", "CV", "CR", "CP")
_SLOW_RELAY_MS = 300        # an output that still reads OFF after ON is read once more after this


@dataclass(frozen=True)
class _Began:
    """What was true when an operation was asked for. Once either has changed, it may not switch on any more."""

    stops: int      # how often a safe state had been asked for
    links: int      # which connection it was


def _operation(*, changes: bool = False):
    """A method that is one operation: no other thread's commands come between its own. `changes`: through the
    service, only the program in control of the instrument may do it."""
    def wrap(fn):
        @functools.wraps(fn)
        def run(self, *args, **kwargs):
            with self._one_operation(changes=changes, follows=True):
                return fn(self, *args, **kwargs)
        return run
    return wrap


@dataclass(frozen=True)
class CommandSpec:
    """One declarative SCPI command entry with optional quirk hooks."""

    write: str | None = None
    query: str | None = None
    unit: str = ""
    mode: str = ""
    settle_ms: int = 0
    regex: str | None = None
    scale: float = 1.0
    offset: float = 0.0
    overload_pattern: str | None = None
    overload_threshold: float | None = 9.0e36
    readback_verify: bool = False
    verify_tol: float = 1e-2
    bitmask: dict[str, int] = field(default_factory=dict)
    quirks: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ScpiProfile:
    """Validated declarative SCPI profile for a bench DMM, DC power supply, or electronic load."""

    id: str
    display_name: str
    archetype: Archetype
    connection: ConnectionKind
    default_port: int | None = None
    baudrate: int = 115200
    dtr: bool | None = None
    eol: str = "\n"
    idn_match: str = ""
    tested_firmware: str | None = None
    pacing_ms: int = 0
    channels: tuple[str, ...] = ()
    switch_only_channels: tuple[str, ...] = ()      # can be switched, but neither set nor measured
    readings: tuple[str, ...] = ()
    functions: dict[str, str] = field(default_factory=dict)
    modes: dict[str, str] = field(default_factory=dict)
    limits: dict[str, dict[str, float]] = field(default_factory=dict)
    commands: dict[str, CommandSpec] = field(default_factory=dict)
    safe_state: dict[str, Any] = field(default_factory=dict)
    notes: str = ""
    late_command_window_ms: int = 3000      # how long a command on a dropped link may still take effect

    @property
    def switches(self) -> tuple[str, ...]:
        """Everything `safe_state()` switches off: a supply's channels, or a load's one input."""
        if self.archetype == "power_stimulus":
            return (self.channels or ("CH1",)) + self.switch_only_channels
        return (LOAD_INPUT,) if self.archetype == "electronic_load" else ()

    def switch_command(self, channel: str, on: bool) -> str:
        """The command that switches `channel` on or off."""
        spec = self.commands["set_input" if self.archetype == "electronic_load" else "set_output"]
        assert spec.write is not None
        return spec.write.format(ch=channel, on_off="ON" if on else "OFF", on_10="1" if on else "0")

    def switched_by(self, cmd: str) -> tuple[str, bool] | None:
        """`(channel, on)` if `cmd` is one of this profile's own switch commands."""
        wanted = " ".join(cmd.split()).upper()
        for ch in self.switches:
            for on in (True, False):
                if wanted == " ".join(self.switch_command(ch, on).split()).upper():
                    return ch, on
        return None

    def state_spec(self, channel: str) -> CommandSpec | None:
        """The query that reports this output, or None if the instrument has none for it."""
        if self.archetype == "electronic_load":
            spec = self.commands.get("read_input_state") or self.commands.get("set_input")
        else:
            spec = self.commands.get("read_output_state") or self.commands.get("set_output")
        if spec is None or not spec.query or (spec.bitmask and channel not in spec.bitmask):
            return None
        return spec

    def parse_state(self, channel: str, reply: str) -> bool | None:
        """What the reply to `state_spec(channel)`'s query says. None: it was not understood."""
        spec = self.state_spec(channel)
        assert spec is not None
        if spec.bitmask:
            return _parse_bitmask_state(reply, spec.bitmask[channel])
        return {"1": True, "ON": True, "TRUE": True, "0": False, "OFF": False, "FALSE": False}.get(
            reply.strip().upper())

    def states_reported_by(self, cmd: str, reply: str) -> dict[str, bool]:
        """The outputs whose state this exchange reports, if `cmd` is one of this profile's state queries."""
        wanted, states = " ".join(cmd.split()).upper(), {}
        for ch in self.switches:
            spec = self.state_spec(ch)
            if spec is None or wanted != " ".join((spec.query or "").format(ch=ch).split()).upper():
                continue
            with contextlib.suppress(DsoError):
                state = self.parse_state(ch, reply)
                if state is not None:
                    states[ch] = state
        return states

    def to_model_description(self) -> ModelDescription:
        if self.archetype == "scalar_meter":
            fields = self.readings or ("primary",)
            actions = frozenset({"meter", "log"})
            caps = frozenset({"scalar_meter"})
        elif self.archetype == "power_stimulus":
            chs = self.channels or ("CH1",)
            fields = self.readings or tuple(
                f"{ch}.{metric}" for ch in chs for metric in ("voltage", "current")
            )
            actions = frozenset({"psu", "log"})
            caps = frozenset({"power_stimulus", "scalar_meter"})
        else:
            fields = self.readings or ("voltage", "current", "power")
            actions = frozenset({"load", "log"})
            caps = frozenset({"electronic_load", "scalar_meter"})

        return ModelDescription(
            id=self.id,
            display_name=self.display_name,
            connection=self.connection,
            channels=self.channels,
            captures=frozenset(),
            readings=fields,
            actions=actions,
            has_generator=False,
            decodable_setup=False,
            addable=True,
            tested_firmware=self.tested_firmware,
            capabilities=caps,
        )


def _validate_template(template: str, *, source: str, cmd_name: str, attr: str) -> None:
    """Validate format placeholders and format specs at profile load time."""
    formatter = string.Formatter()
    try:
        fields = [fname for _lit, fname, _spec, _conv in formatter.parse(template) if fname is not None]
    except ValueError as e:
        raise ValueError(f"{source}: command {cmd_name!r} {attr} has invalid format template: {e}") from e
    for fname in fields:
        if fname not in _ALLOWED_TEMPLATE_FIELDS:
            raise ValueError(
                f"{source}: command {cmd_name!r} {attr} uses unknown placeholder {fname!r} "
                f"(allowed: {sorted(_ALLOWED_TEMPLATE_FIELDS)})"
            )
    sample = {
        "ch": "CH1",
        "value": 1.0,
        "on_off": "OFF",
        "on_10": "0",
        "mode": "CURRent",
        "cmd": "CONF:VOLT:DC",
    }
    try:
        template.format(**sample)
    except (KeyError, ValueError, TypeError) as e:
        raise ValueError(f"{source}: command {cmd_name!r} {attr} format dry-run failed: {e}") from e


def _normalize_safe_state(raw: object) -> dict[str, Any]:
    """Normalize YAML 1.1 booleans (`on`/`off` parsed as True/False) into canonical lowercase strings."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if isinstance(v, bool):
            out[str(k)] = "on" if v else "off"
        else:
            out[str(k)] = str(v).strip().lower()
    return out


def _check_supply_or_load(profile: ScpiProfile, *, source: str) -> None:
    """Refuse a supply or load that could not be switched off, or whose limits would silently not apply."""
    supply = profile.archetype == "power_stimulus"
    name = "set_output" if supply else "set_input"
    spec = profile.commands.get(name)
    if spec is None or not spec.write:
        raise ValueError(f"{source}: a {profile.archetype} profile must define {name!r} with a 'write' command, "
                         "or its outputs could not be switched off")
    if len(set(profile.switches)) != len(profile.switches):
        raise ValueError(f"{source}: a channel is named twice: {', '.join(profile.switches)}")
    on_commands = [profile.switch_command(ch, True) for ch in profile.switches]
    off_commands = [profile.switch_command(ch, False) for ch in profile.switches]
    if set(on_commands) & set(off_commands):
        raise ValueError(f"{source}: command {name!r} write must contain {{on_off}} or {{on_10}}")
    if len(set(off_commands)) != len(profile.switches):
        raise ValueError(f"{source}: command {name!r} write must contain {{ch}} when there are several channels")
    told = {ch: spec for ch in profile.switches if (spec := profile.state_spec(ch)) is not None}
    if len({(spec.bitmask.get(ch), " ".join(spec.query.format(ch=ch).split()).upper())
            for ch, spec in told.items()}) != len(told):
        raise ValueError(f"{source}: several channels have the same state query and answer, so one could be taken "
                         "for another: the query must contain {ch}, or have a bitmask with a bit for each")

    key = "outputs" if supply else "input"
    for k, v in profile.safe_state.items():
        if k != key:
            raise ValueError(f"{source}: safe_state has unknown key {k!r} (expected {key!r})")
        if v != "off":
            raise ValueError(f"{source}: safe_state {k!r} must be off, not {v!r}")

    scopes = (*(profile.channels or ("CH1",)), "default") if supply else tuple({*_LOAD_MODES, *profile.modes})
    bounds = ("v_max", "i_max") if supply else ("max",)
    for scope, limits in profile.limits.items():
        if scope not in scopes:
            raise ValueError(f"{source}: limits are for {scope!r}, which is not one of {', '.join(sorted(scopes))}")
        for bound in limits:
            if bound not in bounds:
                raise ValueError(f"{source}: limits[{scope!r}] has unknown key {bound!r} "
                                 f"(expected {' or '.join(bounds)})")


def parse_profile_dict(data: object, *, source: str = "<dict>") -> ScpiProfile:
    """Validate and parse a raw YAML/TOML mapping into a `ScpiProfile`."""
    if not isinstance(data, dict):
        raise ValueError(f"{source}: profile must be a mapping")
    fmt = data.get("format", 1)
    if fmt != 1:
        raise ValueError(f"{source}: unsupported profile format {fmt!r} (expected 1)")
    ident = str(data.get("id") or "").strip()
    if not _ID_RE.match(ident):
        raise ValueError(f"{source}: invalid profile id {ident!r}")
    display_name = str(data.get("display_name") or "").strip()
    if not display_name:
        raise ValueError(f"{source}: missing display_name")
    archetype = str(data.get("archetype") or "").strip()
    if archetype not in _VALID_ARCHETYPES:
        raise ValueError(f"{source}: invalid archetype {archetype!r} (choose from {sorted(_VALID_ARCHETYPES)})")
    connection = str(data.get("connection") or "").strip()
    if connection not in _VALID_CONNECTIONS:
        raise ValueError(f"{source}: invalid connection {connection!r} (choose from {sorted(_VALID_CONNECTIONS)})")

    idn_match = str(data.get("idn_match") or "")
    if idn_match:
        try:
            re.compile(idn_match)
        except re.error as e:
            raise ValueError(f"{source}: invalid idn_match regex {idn_match!r}: {e}") from e

    raw_cmds = data.get("commands") or {}
    if not isinstance(raw_cmds, dict) or not raw_cmds:
        raise ValueError(f"{source}: profile must define at least one entry in 'commands'")
    commands: dict[str, CommandSpec] = {}
    for cmd_name, raw_spec in raw_cmds.items():
        if not isinstance(raw_spec, dict):
            raise ValueError(f"{source}: command {cmd_name!r} must be a mapping")
        w = raw_spec.get("write")
        q = raw_spec.get("query")
        if w is None and q is None:
            raise ValueError(f"{source}: command {cmd_name!r} must define 'write' and/or 'query'")
        if w is not None:
            _validate_template(str(w), source=source, cmd_name=str(cmd_name), attr="write")
        if q is not None:
            _validate_template(str(q), source=source, cmd_name=str(cmd_name), attr="query")
        regex = raw_spec.get("regex")
        if regex is not None:
            re.compile(str(regex))
        ov_pat = raw_spec.get("overload_pattern")
        if ov_pat is not None:
            re.compile(str(ov_pat))
        ov_thresh = raw_spec.get("overload_threshold", 9.0e36)
        raw_bm = raw_spec.get("bitmask") or {}
        if not isinstance(raw_bm, dict):
            raise ValueError(f"{source}: command {cmd_name!r} bitmask must be a mapping")
        bitmask = {str(k): int(v) for k, v in raw_bm.items()}
        raw_quirks = raw_spec.get("quirks") or ()
        if not isinstance(raw_quirks, (list, tuple)):
            raise ValueError(f"{source}: command {cmd_name!r} quirks must be a list")
        quirks: list[dict[str, Any]] = []
        for q_entry in raw_quirks:
            if not isinstance(q_entry, dict):
                raise ValueError(f"{source}: command {cmd_name!r} quirk must be a mapping")
            if "idn_match" in q_entry and q_entry["idn_match"]:
                re.compile(str(q_entry["idn_match"]))
            quirks.append(dict(q_entry))
        commands[str(cmd_name)] = CommandSpec(
            write=None if w is None else str(w),
            query=None if q is None else str(q),
            unit=str(raw_spec.get("unit") or ""),
            mode=str(raw_spec.get("mode") or ""),
            settle_ms=max(0, int(raw_spec.get("settle_ms", 0))),
            regex=None if regex is None else str(regex),
            scale=float(raw_spec.get("scale", 1.0)),
            offset=float(raw_spec.get("offset", 0.0)),
            overload_pattern=None if ov_pat is None else str(ov_pat),
            overload_threshold=None if ov_thresh is None else float(ov_thresh),
            readback_verify=bool(raw_spec.get("readback_verify", False)),
            verify_tol=float(raw_spec.get("verify_tol", 1e-2)),
            bitmask=bitmask,
            quirks=tuple(quirks),
        )

    raw_limits = data.get("limits") or {}
    if not isinstance(raw_limits, dict):
        raise ValueError(f"{source}: limits must be a mapping")
    limits: dict[str, dict[str, float]] = {}
    for scope_key, bounds in raw_limits.items():
        if not isinstance(bounds, dict):
            raise ValueError(f"{source}: limits[{scope_key!r}] must be a mapping")
        parsed_bounds: dict[str, float] = {}
        for bk, bv in bounds.items():
            fval = float(bv)
            if not math.isfinite(fval) or fval < 0:
                raise ValueError(f"{source}: limits[{scope_key!r}][{bk!r}] must be finite >= 0")
            parsed_bounds[str(bk)] = fval
        limits[str(scope_key).upper() if archetype == "electronic_load" else str(scope_key)] = parsed_bounds

    for name in ("channels", "switch_only_channels", "readings"):
        if not isinstance(data.get(name) or [], (list, tuple)):
            raise ValueError(f"{source}: {name} must be a list, e.g. [CH1], not {data[name]!r}")
    # one output without a name is CH1: its limits and checks apply to exactly that name
    raw_channels = data.get("channels") or (("CH1",) if archetype == "power_stimulus" else ())
    raw_readings = data.get("readings") or ()
    raw_functions = data.get("functions") or {}
    raw_modes = data.get("modes") or {}
    default_port = data.get("default_port")
    tested_fw = data.get("tested_firmware")
    dtr_raw = data.get("dtr")
    profile = ScpiProfile(
        id=ident,
        display_name=display_name,
        archetype=archetype,  # type: ignore[arg-type]
        connection=connection,  # type: ignore[arg-type]
        default_port=None if default_port is None else int(default_port),
        baudrate=int(data.get("baudrate", 115200)),
        dtr=None if dtr_raw is None else bool(dtr_raw),
        eol=str(data.get("eol", "\n")),
        idn_match=idn_match,
        tested_firmware=None if tested_fw in (None, "") else str(tested_fw),
        pacing_ms=max(0, int(data.get("pacing_ms", 0))),
        channels=tuple(str(c) for c in raw_channels),
        switch_only_channels=tuple(str(c) for c in data.get("switch_only_channels") or ()),
        readings=tuple(str(r) for r in raw_readings),
        functions={str(k): str(v) for k, v in raw_functions.items()},
        modes={str(k).upper(): str(v) for k, v in raw_modes.items()},
        limits=limits,
        commands=commands,
        safe_state=_normalize_safe_state(data.get("safe_state")),
        notes=str(data.get("notes") or ""),
        late_command_window_ms=int(data.get("late_command_window_ms", 3000)),
    )
    if archetype != "scalar_meter":
        _check_supply_or_load(profile, source=source)
        from ..outputs.profile import compiled   # the output engine's stricter checks, also at load time

        try:
            compiled(profile)
        except ValueError as e:
            raise ValueError(f"{source}: {e}") from e
    return profile


def load_profile_file(path: Path) -> ScpiProfile:
    """Load and validate a YAML SCPI profile from disk."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return parse_profile_dict(raw, source=str(path))


def _effective_scale_offset(spec: CommandSpec, identity: str | None) -> tuple[float, float]:
    scale = spec.scale
    offset = spec.offset
    if spec.quirks and identity:
        for quirk in spec.quirks:
            pat = quirk.get("idn_match")
            if pat and re.search(str(pat), identity):
                if "scale" in quirk:
                    scale = float(quirk["scale"])
                if "offset" in quirk:
                    offset = float(quirk["offset"])
                break
    return scale, offset


def parse_scpi_measurement(
    reply: str,
    spec: CommandSpec,
    *,
    mode_override: str = "",
    identity: str | None = None,
) -> Measurement:
    """Parse a raw SCPI text reply using `spec`'s regex, overload rules, conditional quirks, scale, and offset."""
    text = str(reply or "").strip()
    mode = mode_override or spec.mode
    if not text:
        return Measurement(None, unit=spec.unit, mode=mode, overload=False, raw=text)
    if spec.overload_pattern and re.search(spec.overload_pattern, text, re.IGNORECASE):
        return Measurement(None, unit=spec.unit, mode=mode, overload=True, raw=text)

    if spec.regex:
        m = re.search(spec.regex, text)
        if m is None:
            raise ProtocolError(f"SCPI reply {text!r} did not match regex {spec.regex!r}")
        token = m.group(1) if m.lastindex else m.group(0)
    else:
        m = _STANDALONE_FLOAT_RE.search(text)
        if m is not None:
            token = m.group(1)
        else:
            m2 = _FLOAT_RE.search(text)
            if m2 is None:
                raise ProtocolError(f"SCPI reply {text!r} contained no numeric value")
            token = m2.group(0)

    try:
        raw_val = float(token)
    except ValueError as e:
        raise ProtocolError(f"invalid numeric token {token!r} in SCPI reply {text!r}") from e

    if not math.isfinite(raw_val):
        return Measurement(None, unit=spec.unit, mode=mode, overload=True, raw=text)
    if spec.overload_threshold is not None and abs(raw_val) >= spec.overload_threshold:
        return Measurement(None, unit=spec.unit, mode=mode, overload=True, raw=text)

    scale, offset = _effective_scale_offset(spec, identity)
    scaled = raw_val * scale + offset
    return Measurement(scaled, unit=spec.unit, mode=mode, overload=False, raw=text)


def _parse_bitmask_state(reply: str, bit: int, *, base: int = 16) -> bool:
    """Decode a hex (default) or decimal status register string (e.g. `0x0010` or `0010`) and test `bit`."""
    token = str(reply or "").strip()
    if not token:
        raise ProtocolError("empty status register reply")
    try:
        val = int(token, base)
    except ValueError as e:
        raise ProtocolError(f"cannot parse status bitmask {reply!r}") from e
    return bool((val >> int(bit)) & 1)


def _validate_finite_setpoint(name: str, value: float, *, maximum: float | None = None, unit: str = "") -> float:
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, not {value!r}")
    if fval < 0.0:
        raise ValueError(f"{name} must be >= 0{(' ' + unit) if unit else ''}, got {fval:g}")
    if maximum is not None and fval > maximum:
        raise ValueError(f"{name} {fval:g}{(' ' + unit) if unit else ''} exceeds profile limit {maximum:g}{(' ' + unit) if unit else ''}")
    return fval


def checked_safe_state_results(results: Iterable[SafeStateResult] | None,
                               channels: Iterable[str]) -> list[SafeStateResult]:
    """One result for each of `channels`. An output that nothing (or nothing sensible) was reported about may
    still be on: it is `failed`. A driver that returns None, as older ones do, has reported nothing. Of several
    results for one output the worst counts."""
    known = ("confirmed", "unconfirmed")        # from good to bad; anything else is worse
    by_channel: dict[str, SafeStateResult] = {}
    for r in results or ():
        worst = by_channel.get(r.channel)
        if worst is None or (worst.outcome in known and (
                r.outcome not in known or known.index(r.outcome) > known.index(worst.outcome))):
            by_channel[r.channel] = r
    channels = list(dict.fromkeys([*channels, *by_channel])) or ["output"]
    checked = []
    for ch in channels:
        r = by_channel.get(ch)
        if r is None:
            r = SafeStateResult(ch, "failed", "OFF was asked for, but the driver did not say what became of it")
        elif r.outcome not in ("confirmed", "unconfirmed", "failed"):
            r = SafeStateResult(ch, "failed", f"the driver reported {r.outcome!r}")
        checked.append(r)
    return checked


def _safe_state_results(raw: list[dict], channels: Iterable[str] = ()) -> list[SafeStateResult]:
    return checked_safe_state_results(
        [SafeStateResult(str(r["channel"]), r["outcome"], str(r.get("detail") or "")) for r in raw], channels)


def _truthy(value: object) -> bool:
    """An option's value: `--option name=false` may arrive as text."""
    return value.strip().lower() in ("1", "true", "yes", "on") if isinstance(value, str) else bool(value)


def _check_supply_readback(what: str, asked: float, got: float | None, step: float, unit: str) -> None:
    """`step` is the instrument's resolution. It may keep the next setting below the request, but rounding
    never puts it more than half a step above."""
    if got is None or asked - got > step or got - asked > step / 2 + 1e-9:
        raise DsoError(f"{what} readback mismatch: asked {asked} {unit}, got {got!r} {unit}")


class ScpiProfileDriver:
    """Runtime driver executing a declarative `ScpiProfile` over any `Transport`.

    Implements `ScalarMeter`, `PowerStimulus`, or `ElectronicLoad` depending on the profile's
    archetype while enforcing `pacing_ms`, per-command `settle_ms`, quirk transforms, setpoint
    limits, `idn_match` verification, and `safe_state()` / setpoint-restoring `preserved()`.
    """

    def __init__(
        self,
        profile: ScpiProfile,
        transport: Transport,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        verify_idn: bool = False,
        switch_off_at_exit: bool = True,
    ) -> None:
        """`switch_off_at_exit`: what this driver switched on goes off if the program ends without closing it
        (not if `keep_outputs_on` is set)."""
        self.profile = profile
        self.transport = transport
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._last_io_at: float | None = None
        self.identity: str = getattr(transport, "identity", None) or ""
        self._model_desc = profile.to_model_description()
        self.channels: tuple[str, ...] = profile.channels
        self.reading_fields: tuple[str, ...] = self._model_desc.readings
        self._active_load_mode: str = "CC"
        self._states: dict[str, OutputState] = {ch: OutputState() for ch in profile.switches}
        self._commanded: dict[str, bool] = {}       # the last switch command sent to each output
        self._switched_on: list[str] = []           # outputs this driver switched on and not off again
        self._on_refused = threading.Event()
        self._reopen: Callable[[], Transport] | None = None     # opens the same link again
        self._watch: ServiceWatch | None = None                 # of a direct connection: for a service that has it
        self._op_lock = threading.RLock()           # one operation at a time
        self._began: _Began | None = None           # the one in progress
        self._stops = 0                             # safe states asked for, counted before and after each
        self._stops_waiting = 0                     # those that wait for the operation in progress; `_count_lock`
        self._count_lock = threading.Lock()
        self._switching_off = False                 # which must not be cut short
        self._links = 0                             # connections opened after the first
        self._off_at_exit = switch_off_at_exit      # see `_UNCLOSED`
        self.keep_outputs_on = False                # do not switch them off after an exception or at exit
        if verify_idn:
            self._verify_identity()

    def _verify_identity(self) -> None:
        idn = self.identify()
        if self.profile.idn_match and not re.search(self.profile.idn_match, idn):
            raise DsoError(
                f"instrument identity {idn!r} does not match {self.profile.display_name} "
                f"(expected /{self.profile.idn_match}/); pass options.skip_idn_check=true to override"
            )

    @classmethod
    def open(
        cls,
        profile: ScpiProfile,
        endpoint: str | None = None,
        *,
        fake: bool = False,
        timeout_ms: int = 3000,
        options: dict[str, Any] | None = None,
        instrument_id: str | None = None,
    ) -> "ScpiProfileDriver":
        opts = dict(options or {})
        if fake:
            drv = make_fake_profile_driver(profile)
            drv.keep_outputs_on = _truthy(opts.get("keep_outputs_on", False))
            return drv

        def open_link() -> Transport:
            return cls._open_link(profile, endpoint, timeout_ms=timeout_ms, opts=opts, instrument_id=instrument_id)

        tr = open_link()
        try:
            drv = cls(profile, tr, verify_idn=not bool(opts.get("skip_idn_check", False)))
        except BaseException:
            tr.close()
            raise
        drv._reopen = open_link
        if instrument_id and not opts.get("direct", False):
            from ..service.launch import ServiceWatch

            drv._watch = ServiceWatch(instrument_id, model=profile.id, endpoint=cls._registered_endpoint(profile, endpoint))
        drv.keep_outputs_on = _truthy(opts.get("keep_outputs_on", False))
        return drv

    @staticmethod
    def _service_link(instrument_id: str | None, *, model: str | None, endpoint: str | None, timeout_ms: int,
                      opts: dict[str, Any]) -> Any:
        """A connection through the running service, or None if none runs or it does not have the instrument."""
        if not instrument_id or opts.get("direct", False):
            return None
        from ..service import launch
        from ..service.client import RemoteScpiTransport

        found = launch.service_entry(instrument_id, model=model, endpoint=endpoint)
        if found is None:
            return None
        return RemoteScpiTransport.connect(
            found[0],
            instrument_id,
            share=True,
            timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
            keep_outputs_on=_truthy(opts.get("keep_outputs_on", False)),
            expect={"model": model, "endpoint": endpoint},      # it may change between the question and the hello
        )

    @classmethod
    def emergency_off_through_service(cls, instrument_id: str | None, *, model: str | None = None,
                                      endpoint: str | None = None, own: int | None = None, timeout_ms: int = 3000,
                                      options: dict[str, Any] | None = None) -> list[SafeStateResult] | None:
        """Switch every output off through the running service, ahead of every other client, without a driver.

        It needs none, so it works while a driver of this instrument is busy or still waits to connect. None:
        this instrument is not behind a service that can do it, so its own connection has to. `model` and
        `endpoint`: what the caller takes the instrument for; the service may know another one by that name.
        `own`: the caller's other client of the service, which goes on afterwards (see `emergency_off`)."""
        try:
            link = cls._service_link(instrument_id, model=model, endpoint=endpoint, timeout_ms=timeout_ms,
                                     opts=dict(options or {}))
        except InstrumentMismatch as exc:
            log.warning("%s", exc)
            return None
        if link is None:
            return None
        try:
            raw = link.emergency_off(own=own)
        finally:
            link.close()
        return None if raw is None else _safe_state_results(raw)

    @staticmethod
    def _registered_endpoint(profile: ScpiProfile, endpoint: str | None) -> str | None:
        from ..instruments.registry import normal_endpoint      # which imports the models, and they the drivers

        return normal_endpoint(endpoint, connection=profile.connection, default_port=profile.default_port)

    @staticmethod
    def _open_link(profile: ScpiProfile, endpoint: str | None, *, timeout_ms: int, opts: dict[str, Any],
                   instrument_id: str | None) -> Transport:
        remote = ScpiProfileDriver._service_link(
            instrument_id, model=profile.id, endpoint=ScpiProfileDriver._registered_endpoint(profile, endpoint),
            timeout_ms=timeout_ms, opts=opts)
        if remote is not None:
            return remote
        if not endpoint:
            raise ValueError(f"{profile.display_name} requires a connection port or address")
        if profile.connection == "tcp":
            return TcpSocketTransport.open(
                endpoint,
                timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
                default_port=profile.default_port or 5025,
            )
        if profile.connection == "serial":
            return SerialScpiTransport.open(
                endpoint,
                baudrate=int(opts.get("baudrate", profile.baudrate)),
                timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
                eol=profile.eol.encode("ascii"),
                dtr=opts.get("dtr", profile.dtr),
            )
        return VisaTransport.open(
            endpoint,
            timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
            backend=opts.get("backend", "auto"),
            eol=profile.eol,
        )

    @property
    def link_lost(self) -> bool:
        """The connection can no longer be used: `reconnect()` opens it again."""
        return bool(getattr(self.transport, "lost", False))

    def reconnect(self) -> None:
        """Open the same connection again. What the outputs are doing is unknown until they are read.

        What this driver switched on through the service goes off, unless it was told to keep it on: the service
        takes it for the end of the program that answers for it, which the new connection does not."""
        if self._reopen is None:
            raise DsoError(f"{self.profile.display_name}: this connection cannot be opened again")
        with self._op_lock:
            self._links += 1
            with contextlib.suppress(Exception):
                if self._switched_on and not self.keep_outputs_on and hasattr(self.transport, "abandon"):
                    self.transport.abandon()
                else:
                    self.transport.close()
            for ch in self._states:
                self._note_unknown(ch)
            self._last_io_at = None
            self.transport = self._reopen()

    @contextlib.contextmanager
    def _one_operation(self, *, changes: bool = False, follows: bool = False,
                       began: _Began | None = None) -> Iterator[_Began]:
        """Everything in this block was decided at once: when it was asked for, not when its turn came. An ON in
        it is refused if a safe state was asked for since, or if the connection is another one. `began`: it goes
        on with what was decided then. `follows`: it may go through a service that was started since; switching off
        does not wait for that."""
        began = began or _Began(self._stops, self._links)
        with self._op_lock:
            if self._began is not None:
                yield self._began               # part of a longer one
                return
            self._began = began
            try:
                if changes or follows:
                    self._go_through_service()
                if changes:
                    self._take_control()
                yield began
            finally:
                self._began = None

    def _go_through_service(self) -> None:
        """A service that was started since has this instrument too, and two programs would be on it without either
        knowing. Not while something is on that this driver switched on: nobody else would answer for it."""
        if (self._watch is None or self._reopen is None or self._switched_on
                or hasattr(self.transport, "take_control") or not self._watch.appeared()):
            return
        with contextlib.suppress(Exception):
            self.transport.close()                  # first: the service may want the same port
            self.transport.lost = True              # if that is all that comes of it: `reconnect()` opens it again
        self.transport = self._reopen()
        log.info("%s goes through %s from now on", self.profile.display_name, self.transport.resource_name)

    def _take_control(self) -> None:
        if hasattr(self.transport, "take_control"):
            self.transport.take_control()

    def regain_control(self) -> None:
        """Go on although somebody else has switched the outputs off since. Only for something a person has asked
        for anew: a script opens the instrument again."""
        if hasattr(self.transport, "take_control"):
            self.transport.take_control(again=True)

    def release_control(self) -> bool:
        """Let other programs change the instrument while this connection stays open. False: something that this
        driver switched on is still on, so it stays in control. Without a service there is nothing to release."""
        return bool(self.transport.release_control()) if hasattr(self.transport, "release_control") else True

    def _pace(self) -> None:
        if self.profile.pacing_ms <= 0 or self._last_io_at is None:
            return
        elapsed_ms = (self._clock() - self._last_io_at) * 1000.0
        remain_ms = self.profile.pacing_ms - elapsed_ms
        if remain_ms > 0:
            self._sleep(remain_ms / 1000.0)

    def _settle(self, settle_ms: int) -> None:
        if settle_ms > 0:
            self._sleep(settle_ms / 1000.0)

    def _make_way(self) -> None:
        """A safe state waits for this operation to end: end it."""
        if self._stops_waiting and not self._switching_off:
            raise DsoError(f"{self.profile.display_name}: cut short, a safe state was asked for")

    def _write(self, cmd: str, *, settle_ms: int = 0) -> None:
        self._make_way()
        self._pace()
        self.transport.write(cmd)
        self._last_io_at = self._clock()
        self._settle(settle_ms)

    def _query(self, cmd: str, *, settle_ms: int = 0) -> str:
        self._make_way()
        self._pace()
        reply = self.transport.query(cmd)
        self._last_io_at = self._clock()
        self._settle(settle_ms)
        return reply

    def _spec(self, name: str) -> CommandSpec:
        spec = self.profile.commands.get(name)
        if spec is None:
            raise DsoError(f"{self.profile.display_name} profile does not define command {name!r}")
        return spec

    def identify(self) -> str:
        if not self.identity:
            spec = self.profile.commands.get("identify")
            cmd = spec.query if (spec is not None and spec.query) else "*IDN?"
            self.identity = self._query(cmd)
        return self.identity

    # ---- ScalarMeter -----------------------------------------------------------------------------
    @_operation(changes=True)
    def set_function(self, function: str) -> None:
        cmd = self.profile.functions.get(function)
        if cmd is None:
            allowed = ", ".join(sorted(self.profile.functions))
            raise ValueError(f"unknown function {function!r} for {self.profile.display_name} (choose from: {allowed})")
        spec = self.profile.commands.get("set_function")
        settle = spec.settle_ms if spec is not None else 0
        wire = spec.write.format(cmd=cmd) if (spec is not None and spec.write) else cmd
        self._write(wire, settle_ms=settle)

    @_operation()
    def read_measurement(self, field_name: str = "primary") -> Measurement:
        cmd_key = f"read_{field_name}" if f"read_{field_name}" in self.profile.commands else field_name
        spec = self._spec(cmd_key)
        if not spec.query:
            raise DsoError(f"command {cmd_key!r} on {self.profile.display_name} has no query template")
        if spec.quirks and not self.identity:
            self.identify()
        reply = self._query(spec.query, settle_ms=spec.settle_ms)
        return parse_scpi_measurement(reply, spec, identity=self.identity or None)

    @_operation()
    def read_measurements(self, fields: tuple[str, ...] | list[str] | None = None) -> dict[str, Measurement]:
        wanted = tuple(fields) if fields is not None else self.reading_fields
        if self.profile.archetype == "power_stimulus":
            # Query each requested channel at most once.
            out: dict[str, Measurement] = {}
            wanted_chs: list[str] = []
            for name in wanted:
                ch = name.split(".", 1)[0] if "." in name else (self.channels[0] if self.channels else "CH1")
                if ch not in wanted_chs:
                    wanted_chs.append(ch)
            for ch in wanted_chs:
                r = self.read_output(ch)
                if f"{ch}.voltage" in wanted or fields is None:
                    out[f"{ch}.voltage"] = Measurement(r.voltage_v, unit="V", mode="DC V")
                if f"{ch}.current" in wanted or fields is None:
                    out[f"{ch}.current"] = Measurement(r.current_a, unit="A", mode="DC A")
            return out
        if self.profile.archetype == "electronic_load":
            lr = self.read_input()
            all_vals = {
                "voltage": Measurement(lr.voltage_v, unit="V", mode=lr.mode),
                "current": Measurement(lr.current_a, unit="A", mode=lr.mode),
                "power": Measurement(lr.power_w, unit="W", mode=lr.mode),
            }
            return {k: all_vals[k] for k in wanted if k in all_vals}
        out = {}
        for name in wanted:
            out[name] = self.read_measurement(name)
        return out

    # ---- PowerStimulus ---------------------------------------------------------------------------
    def _check_channel(self, channel: str) -> str:
        ch = str(channel).strip()
        if self.channels and ch not in self.channels:
            raise ValueError(f"unknown channel {ch!r} for {self.profile.display_name} (valid: {', '.join(self.channels)})")
        return ch

    def _channel_limit(self, ch: str, key: str) -> float | None:
        ch_lim = self.profile.limits.get(ch) or self.profile.limits.get("default") or {}
        return ch_lim.get(key)

    def _valid_voltage(self, ch: str, volts: float) -> float:
        return _validate_finite_setpoint(f"{ch} voltage", volts, maximum=self._channel_limit(ch, "v_max"), unit="V")

    def _valid_current(self, ch: str, amps: float) -> float:
        return _validate_finite_setpoint(f"{ch} current", amps, maximum=self._channel_limit(ch, "i_max"), unit="A")

    @_operation(changes=True)
    def set_voltage(self, channel: str, volts: float) -> None:
        """Send the voltage, as it is. `apply_output` also takes care of the order on a live output."""
        ch = self._check_channel(channel)
        v = self._valid_voltage(ch, volts)
        spec = self._spec("set_voltage")
        assert spec.write is not None
        self._write(spec.write.format(ch=ch, value=v), settle_ms=spec.settle_ms)
        if spec.readback_verify and spec.query:
            rb = parse_scpi_measurement(self._query(spec.query.format(ch=ch)), spec, identity=self.identity or None)
            _check_supply_readback(f"{self.profile.display_name} {ch} voltage", v, rb.value, spec.verify_tol, "V")

    @_operation(changes=True)
    def set_current(self, channel: str, amps: float) -> None:
        ch = self._check_channel(channel)
        a = self._valid_current(ch, amps)
        spec = self._spec("set_current")
        assert spec.write is not None
        self._write(spec.write.format(ch=ch, value=a), settle_ms=spec.settle_ms)
        if spec.readback_verify and spec.query:
            rb = parse_scpi_measurement(self._query(spec.query.format(ch=ch)), spec, identity=self.identity or None)
            _check_supply_readback(f"{self.profile.display_name} {ch} current", a, rb.value, spec.verify_tol, "A")

    def set_output(self, channel: str, on: bool) -> None:
        """Switch one output, and check that it did where the instrument can report it."""
        ch = str(channel).strip()
        if ch not in self.profile.switch_only_channels:
            ch = self._check_channel(channel)
        with self._one_operation(changes=on):
            self._switch(ch, on)

    def apply_output(self, channel: str, *, volts: float | None = None, amps: float | None = None,
                     on: bool | None = None) -> None:
        """Change an output's settings and switch it, in an order that is safe while it is live.

        OFF is sent first, before the new settings are even checked. On a live output whatever goes down is
        sent before whatever goes up, so it never has the old voltage with the new current limit or the other
        way round. ON is sent last, and not at all if a setting failed."""
        with self._one_operation(changes=on is not False):
            self._apply_output(self._check_channel(channel), volts, amps, on)

    def _apply_output(self, ch: str, volts: float | None, amps: float | None, on: bool | None) -> None:
        if on is False:                 # anybody may do this much
            self._switch(ch, False)
            if volts is None and amps is None:
                return
            self._take_control()
        v = None if volts is None else self._valid_voltage(ch, volts)
        a = None if amps is None else self._valid_current(ch, amps)
        steps = [(self.set_voltage, v), (self.set_current, a)]
        if v is not None and a is not None and on is not False and self._is_live(ch):
            v_now, i_now = self._read_setpoint("set_voltage", ch), self._read_setpoint("set_current", ch)
            if v_now is None or i_now is None:
                raise DsoError(f"{self.profile.display_name} {ch} may be on and its present settings cannot be "
                               "read, so there is no safe order to change them in: switch it off first")
            if v >= v_now:          # the current limit first; if it rises too, the order does not matter
                steps.reverse()
        for setter, value in steps:
            if value is not None:
                setter(ch, value)
        if on:
            self._switch(ch, True)

    def _read_setpoint(self, command: str, ch: str) -> float | None:
        spec = self.profile.commands.get(command)
        if spec is None or not spec.query:
            return None
        return parse_scpi_measurement(self._query(spec.query.format(ch=ch)), spec,
                                      identity=self.identity or None).value

    # ---- output / input switch -------------------------------------------------------------------
    def output_state(self, channel: str = LOAD_INPUT) -> OutputState:
        """What the instrument last said about this output, without asking it again."""
        return self._states.get(channel, OutputState())

    def last_command(self, channel: str = LOAD_INPUT) -> bool | None:
        """The last switch command this driver got through to this output: all there is to go by where
        `output_state` cannot be known."""
        return self._commanded.get(channel)

    def can_report(self, channel: str = LOAD_INPUT) -> bool:
        """Whether the instrument has a way to say what this output is doing."""
        return self._state_spec(channel) is not None

    def refuse_to_switch_on(self, refuse: bool) -> None:
        """While refused, ON is not sent any more, not even by an operation that is already running in another
        thread. For a Safe State that waits for that operation to end."""
        if refuse:
            self._on_refused.set()
        else:
            self._on_refused.clear()

    def _note_unknown(self, ch: str) -> None:
        self._states[ch] = replace(self._states.get(ch, OutputState()), on=None)

    def _note_may_be_on(self, ch: str, may_be_on: bool = True) -> None:
        self._states[ch] = replace(self._states.get(ch, OutputState()), may_be_on=may_be_on)

    def _state_spec(self, ch: str) -> CommandSpec | None:
        return self.profile.state_spec(ch)

    def _query_output_state(self, ch: str) -> bool | None:
        """Ask the instrument. None: it cannot say, or its answer was not understood."""
        self._note_unknown(ch)
        spec = self._state_spec(ch)
        if spec is None:
            return None
        assert spec.query is not None
        state = self.profile.parse_state(ch, self._query(spec.query.format(ch=ch)))
        if state is not None:
            self._states[ch] = OutputState(state, time.time(), state)
        return state

    def _is_live(self, ch: str) -> bool:
        """May it be on? Only the instrument's own OFF, or our own where it cannot report one, says no."""
        if self._state_spec(ch) is None:
            return self._commanded.get(ch) is not False
        return self._query_output_state(ch) is not False

    def _send_switch(self, ch: str, on: bool) -> None:
        if on:
            assert self._began is not None
            if self._on_refused.is_set() or self._began.stops != self._stops:
                raise DsoError(f"{self.profile.display_name} {ch}: not switched on, a safe state was asked for")
            if self._began.links != self._links:
                raise DsoError(f"{self.profile.display_name} {ch}: not switched on, the connection was opened again "
                               "in the middle of this")
        spec = self._spec("set_input" if self.profile.archetype == "electronic_load" else "set_output")
        self._note_unknown(ch)
        self._commanded.pop(ch, None)
        if on:                                      # before it is sent: a failed write may have arrived
            self._note_may_be_on(ch)
            if ch not in self._switched_on:
                self._switched_on.append(ch)
            if self._off_at_exit and not self.keep_outputs_on:
                _UNCLOSED.add(self)
        self._write(self.profile.switch_command(ch, on), settle_ms=spec.settle_ms)
        self._commanded[ch] = on

    def _switch(self, ch: str, on: bool) -> bool:
        """Switch, and read it back. False if the instrument cannot report this output.

        One that reads the old state is read again, in case of a slow relay. Only OFF is also sent again, in
        case it was lost: a second ON could undo what somebody else switched off in between."""
        if not on:
            self._note_may_be_on(ch)            # or nobody would ask; until it is known to be off
        self._send_switch(ch, on)
        confirmed = self._state_spec(ch) is not None
        if confirmed:
            state = self._query_output_state(ch)
            if state is not on:
                if on:
                    self._settle(_SLOW_RELAY_MS)
                else:
                    self._send_switch(ch, False)
                state = self._query_output_state(ch)
            if state is not on:
                said = {None: "its state could not be read", True: "it still reads ON", False: "it reads OFF"}
                raise DsoError(f"{self.profile.display_name} {ch}: {'ON' if on else 'OFF'} was sent, "
                               f"but {said[state]}")
        if not on:
            self._note_may_be_on(ch, False)
            self._forget_switched_on(ch)
        return confirmed

    def _forget_switched_on(self, ch: str) -> None:
        if ch in self._switched_on:
            self._switched_on.remove(ch)
        if not self._switched_on:
            _UNCLOSED.discard(self)

    @_operation()
    def read_output(self, channel: str) -> PowerReading:
        ch = self._check_channel(channel)
        out_on = self._query_output_state(ch)       # first: a failed measurement must not hide a live output
        v_spec = self._spec("read_voltage")
        i_spec = self._spec("read_current")
        assert v_spec.query and i_spec.query
        v_meas = parse_scpi_measurement(self._query(v_spec.query.format(ch=ch), settle_ms=v_spec.settle_ms), v_spec)
        i_meas = parse_scpi_measurement(self._query(i_spec.query.format(ch=ch), settle_ms=i_spec.settle_ms), i_spec)
        power = (
            v_meas.value * i_meas.value
            if (v_meas.value is not None and i_meas.value is not None)
            else None
        )
        v_set: float | None = None
        i_set: float | None = None
        sv = self.profile.commands.get("set_voltage")
        if sv and sv.query:
            v_set = parse_scpi_measurement(self._query(sv.query.format(ch=ch)), sv).value
        si = self.profile.commands.get("set_current")
        if si and si.query:
            i_set = parse_scpi_measurement(self._query(si.query.format(ch=ch)), si).value
        return PowerReading(
            channel=ch,
            voltage_v=v_meas.value,
            current_a=i_meas.value,
            power_w=power,
            output_on=out_on,
            voltage_set_v=v_set,
            current_set_a=i_set,
        )

    # ---- ElectronicLoad --------------------------------------------------------------------------
    def _canonical_load_mode(self, raw: str) -> str:
        token = str(raw or "").strip().upper()
        if not token:
            return ""
        if token in ("CC", "CV", "CR", "CP"):
            return token
        for canon, scpi_word in self.profile.modes.items():
            if token == scpi_word.upper() or scpi_word.upper().startswith(token):
                return canon.upper()
        # Standard SCPI short/long mode names
        prefix_map = {"CURR": "CC", "VOLT": "CV", "RES": "CR", "POW": "CP"}
        for pref, canon in prefix_map.items():
            if token.startswith(pref):
                return canon
        return token

    def _level_spec_for_mode(self, mode: str) -> CommandSpec:
        key = f"set_level_{mode.lower()}"
        if key in self.profile.commands:
            return self.profile.commands[key]
        return self._spec("set_level")

    def _known_mode(self, mode: str) -> str:
        canon = self._canonical_load_mode(mode)
        if self.profile.modes and canon not in self.profile.modes:
            allowed = ", ".join(sorted(self.profile.modes))
            raise ValueError(f"unknown load mode {mode!r} for {self.profile.display_name} (choose from: {allowed})")
        return canon

    def _valid_level(self, mode: str, value: float) -> float:
        maximum = (self.profile.limits.get(mode) or {}).get("max")
        return _validate_finite_setpoint(f"{mode} level", value, maximum=maximum,
                                         unit=self._level_spec_for_mode(mode).unit)

    @_operation(changes=True)
    def set_mode(self, mode: str) -> None:
        """Send the mode, as it is. `apply_input` also keeps a live load's input off meanwhile."""
        canon = self._known_mode(mode)
        scpi_word = self.profile.modes.get(canon, canon)
        spec = self._spec("set_mode")
        assert spec.write is not None
        self._write(spec.write.format(mode=scpi_word), settle_ms=spec.settle_ms)
        if spec.readback_verify and spec.query:
            rb_raw = self._query(spec.query).strip()
            rb_canon = self._canonical_load_mode(rb_raw)
            if rb_canon != canon:
                raise DsoError(
                    f"{self.profile.display_name} mode readback mismatch: asked {canon} ({scpi_word}), got {rb_raw!r}"
                )
        self._active_load_mode = canon

    @_operation(changes=True)
    def set_level(self, value: float, *, mode: str | None = None) -> None:
        active = self._canonical_load_mode(mode) if mode is not None else self._active_load_mode
        spec = self._level_spec_for_mode(active)
        val = self._valid_level(active, value)
        assert spec.write is not None
        self._write(spec.write.format(value=val), settle_ms=spec.settle_ms)
        if spec.readback_verify and spec.query:
            rb = parse_scpi_measurement(self._query(spec.query), spec, identity=self.identity or None)
            if rb.value is None or abs(rb.value - val) > spec.verify_tol:
                raise DsoError(
                    f"{self.profile.display_name} {active} level readback mismatch: asked {val}, got {rb.value!r}"
                )

    def set_input(self, on: bool) -> None:
        """Switch the load's input, and check that it did where the load can report it."""
        with self._one_operation(changes=on):
            self._switch(LOAD_INPUT, on)

    def apply_input(self, *, mode: str | None = None, level: float | None = None, on: bool | None = None) -> None:
        """Change the load's mode and level and switch its input, in an order that is safe while it is live.

        A live load changes mode with its input off: between the mode and the level it would otherwise sink
        whatever the new mode was last set to. It is switched on again only once both are set."""
        with self._one_operation(changes=on is not False):
            self._apply_input(mode, level, on)

    def _apply_input(self, mode: str | None, level: float | None, on: bool | None) -> None:
        if on is False:
            self._switch(LOAD_INPUT, False)
            if mode is None and level is None:
                return
            self._take_control()
        now = self._read_mode()
        canon = now if mode is None else self._known_mode(mode)
        if level is not None:
            self._valid_level(canon, level)
        live = on is not False and self._is_live(LOAD_INPUT)
        was_on = live and self.output_state().on is True
        changing = mode is not None and canon != now
        if changing and level is None and (live or on):
            raise ValueError(f"changing to {canon} on a live load needs the new level too")
        if changing and live:
            self._switch(LOAD_INPUT, False)
        try:
            if changing:
                self.set_mode(canon)
            if level is not None:
                self.set_level(level, mode=canon)
        except Exception as exc:
            if changing and live:
                raise DsoError(f"{exc} (the input was left OFF)") from exc
            raise
        if on or (changing and was_on):
            self._switch(LOAD_INPUT, True)

    def _read_mode(self) -> str:
        spec = self.profile.commands.get("set_mode")
        if spec is not None and spec.query:
            self._active_load_mode = self._canonical_load_mode(self._query(spec.query)) or self._active_load_mode
        return self._active_load_mode

    @_operation()
    def read_input(self) -> LoadReading:
        in_on = self._query_output_state(LOAD_INPUT)    # first: a failed measurement must not hide a live input
        v_spec = self._spec("read_voltage")
        i_spec = self._spec("read_current")
        assert v_spec.query and i_spec.query
        v_m = parse_scpi_measurement(self._query(v_spec.query, settle_ms=v_spec.settle_ms), v_spec)
        i_m = parse_scpi_measurement(self._query(i_spec.query, settle_ms=i_spec.settle_ms), i_spec)
        p_val: float | None = None
        if "read_power" in self.profile.commands and self.profile.commands["read_power"].query:
            p_spec = self.profile.commands["read_power"]
            p_val = parse_scpi_measurement(self._query(p_spec.query or ""), p_spec).value
        elif v_m.value is not None and i_m.value is not None:
            p_val = v_m.value * i_m.value
        mode = self._read_mode()
        return LoadReading(voltage_v=v_m.value, current_a=i_m.value, power_w=p_val, input_on=in_on, mode=mode,
                           level_set=self._read_level(mode))

    def _read_level(self, mode: str) -> float | None:
        spec = self.profile.commands.get(f"set_level_{mode.lower()}") or self.profile.commands.get("set_level")
        if spec is None or not spec.query:
            return None
        return parse_scpi_measurement(self._query(spec.query), spec, identity=self.identity or None).value

    # ---- Safe-state & rollback -------------------------------------------------------------------
    def safe_state(self) -> list[SafeStateResult]:
        """Switch every output off and have the instrument confirm it. One result for each output.

        Each is tried twice, on a new connection if the link was lost, and none is skipped because another
        failed or because of a Ctrl+C, which is raised again at the end. Raises `SafeStateError`, with the
        results, if an output may still be on. An output that this instrument has no way to report is
        `unconfirmed`, which is not an error."""
        with self._stopping():
            results, interrupt = self.switch_off_channels(self.profile.switches)
        if interrupt is None:
            return self._raise_if_failed(results)
        try:
            self._raise_if_failed(results)
        except SafeStateError as exc:
            log.error("%s", exc)
        raise interrupt

    @contextlib.contextmanager
    def _stopping(self, *, wait: bool = True) -> Iterator[None]:
        """No ON that was decided before this is over is sent. `wait`: the operation in progress is cut short,
        and nothing else is done meanwhile."""
        self._stops += 1
        try:
            if not wait:
                yield
                return
            interrupt = self._wait_to_stop()
            try:
                yield
            finally:
                self._op_lock.release()
            if interrupt is not None:
                raise interrupt
        finally:
            self._stops += 1

    def _wait_to_stop(self) -> BaseException | None:
        """Take `_op_lock`, whatever happens. Returns the Ctrl+C that arrived meanwhile."""
        interrupt = None
        with self._count_lock:
            self._stops_waiting += 1
        while True:
            try:
                self._op_lock.acquire()
                break
            except KeyboardInterrupt as exc:
                interrupt = exc
        with self._count_lock:
            self._stops_waiting -= 1
        return interrupt

    def emergency_off(self) -> list[SafeStateResult]:
        """`safe_state()` that does not wait its turn.

        Through the service it goes ahead of everybody, ending the job of a client that holds the instrument,
        and may be called from another thread while this driver is busy. A direct connection has nobody else on
        it, and there it is `safe_state()`."""
        urgent = getattr(self.transport, "emergency_off", None)
        raw = None
        if urgent is not None:
            try:
                with self._stopping(wait=False):
                    raw = urgent()
            except DsoError as exc:             # the service may be gone: the ordinary way connects again
                log.warning("%s: %s", self.profile.display_name, exc)
        if raw is None:
            return self.safe_state()
        results = _safe_state_results(raw, self.profile.switches)
        self.note_switched_off(results)
        return self._raise_if_failed(results)

    def note_switched_off(self, results: list[SafeStateResult]) -> None:
        """Take over what became of a Safe State that did not go through this driver."""
        for r in results:
            self._note_unknown(r.channel)
            if r.outcome == "confirmed":
                self._states[r.channel] = OutputState(False, time.time(), False)
            self._note_may_be_on(r.channel, r.outcome == "failed")
            if r.outcome != "failed":
                self._commanded[r.channel] = False
                self._forget_switched_on(r.channel)

    def _raise_if_failed(self, results: list[SafeStateResult]) -> list[SafeStateResult]:
        failed = [r for r in results if r.outcome == "failed"]
        if failed:
            raise SafeStateError(f"{self.profile.display_name}: outputs may still be ON: "
                                 + "; ".join(f"{r.channel}: {r.detail}" for r in failed), results)
        return results

    def switch_off_channels(self, channels: Iterable[str]) -> tuple[list[SafeStateResult], BaseException | None]:
        """Switch these off, whatever goes wrong: a result for each, and the Ctrl+C that arrived meanwhile."""
        results, interrupt = [], None
        with self._one_operation():
            outer, self._switching_off = self._switching_off, True
            try:
                for ch in channels:
                    result, caught = self._switch_off(ch)
                    results.append(result)
                    interrupt = interrupt or caught
            finally:
                self._switching_off = outer
        return results, interrupt

    def _switch_off(self, ch: str) -> tuple[SafeStateResult, BaseException | None]:
        """Never raises: what happened, and the Ctrl+C that arrived meanwhile, if one did."""
        why, interrupt, resync = "", None, False
        for _attempt in range(2):
            try:
                if (resync or self.link_lost) and self._reopen is not None:
                    taken_over = getattr(self.transport, "taken_over", None)
                    if taken_over:                  # its outputs are the new holder's now
                        return SafeStateResult(ch, "failed", str(taken_over)), interrupt
                    self.reconnect()
                return SafeStateResult(ch, "confirmed" if self._switch(ch, False) else "unconfirmed"), interrupt
            except Exception as exc:  # noqa: BLE001 - whatever it was, the other outputs are still switched off
                why = str(exc) or type(exc).__name__
            except BaseException as exc:  # noqa: BLE001 - raised by the caller once every output has been tried
                # an interrupted query leaves its answer on the way, and the next one would get it
                interrupt, resync, why = interrupt or exc, True, "interrupted"
        self._note_may_be_on(ch)
        return SafeStateResult(ch, "failed", why), interrupt

    def _switch_own_outputs_off(self, why: str) -> None:
        """Switch off what this driver switched on, unless it was told to keep it on. Never raises."""
        if self.keep_outputs_on or not self._switched_on:
            return
        results = self._own_outputs_off_by_service(why)
        if results is None:
            results, _interrupt = self.switch_off_channels(list(self._switched_on))
        for r in results:
            if r.outcome == "failed":
                log.error("%s %s may still be ON (%s): %s", self.profile.display_name, r.channel, why, r.detail)
            else:
                log.warning("%s %s was switched OFF (%s)", self.profile.display_name, r.channel, why)

    def _own_outputs_off_by_service(self, why: str) -> list[SafeStateResult] | None:
        """Through the service: it knows which of them somebody else has switched on since, and leaves those. None:
        there is none, or an older one, or a new one that knows nothing of them, so this driver has to do it."""
        link, name = self.transport, self.profile.display_name
        if not getattr(link, "switches_off_own", False):
            return None
        if link.taken_over:
            log.warning("%s: %s; what this program had left on was switched off then", name, link.taken_over)
            return []
        if not self.link_lost:
            try:
                results = _safe_state_results(link.switch_off_own())
                self.note_switched_off(results)
                if any(r.outcome == "failed" for r in results):
                    link.abandon()              # not a proper end, so the service tries once more
                return results
            except BaseException as exc:  # noqa: BLE001 - this is on the way out already
                log.warning("%s: leaving it to the service to switch off what was left on (%s): %s", name, why,
                            str(exc) or type(exc).__name__)
                link.abandon()
        # The service does it because this connection ended, if it is still there.
        try:
            self.reconnect()
            now = getattr(self.transport, "service", None)
            if now is None:
                return None                     # it is gone, and this is the instrument itself
            if now == link.service:
                log.warning("%s: the service switches off what was left on (%s)", name, why)
                return []
            self._take_control()                # a new service, where nobody else has taken it yet
            return None
        except BaseException as exc:  # noqa: BLE001 - never an OFF that might be for somebody else's output
            return [SafeStateResult(ch, "failed", f"could not ask the service: {str(exc) or type(exc).__name__}")
                    for ch in self._switched_on]

    def _snapshot_preserved_state(self) -> dict[str, Any]:
        saved: dict[str, Any] = {}
        if self.profile.archetype == "power_stimulus":
            ch_saved: dict[str, dict[str, Any]] = {}
            for ch in (self.channels or ("CH1",)):
                r = self.read_output(ch)
                ch_saved[ch] = {
                    "v_set": r.voltage_set_v,
                    "i_set": r.current_set_a,
                    "on": r.output_on,
                }
            saved["channels"] = ch_saved
        elif self.profile.archetype == "electronic_load":
            lr = self.read_input()
            saved["load"] = {"mode": lr.mode, "level": lr.level_set, "on": lr.input_on}
        return saved

    def _restore_preserved_state(self, saved: dict[str, Any], *, keep_outputs_off: bool) -> list[str]:
        errors: list[str] = []

        def attempt(what: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
            try:
                fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - the rest is still restored
                errors.append(f"{what}: {exc}")
                return False
            return True

        # Step 1: everything OFF before a setting changes. After a normal end, an output that cannot be reported
        # is switched off only if it was switched on meanwhile: nothing would switch it on again.
        results, interrupt = self.switch_off_channels(
            [ch for ch in self.profile.switches
             if keep_outputs_off or self._state_spec(ch) is not None or ch in self._switched_on])
        still_on = {r.channel for r in results if r.outcome == "failed"}
        errors.extend(f"{r.channel}: {r.detail}" + ("; its settings were left as they are"
                                                    if r.channel not in self.profile.switch_only_channels else "")
                      for r in results if r.outcome == "failed")
        if interrupt is not None:
            if errors:
                log.error("%s: %s", self.profile.display_name, "; ".join(errors))
            raise interrupt

        # Step 2: the saved settings, and ON again only where every one of them is back.
        def switch_back(ch: str, was_on: bool | None, restored: bool) -> None:
            if keep_outputs_off or was_on is False:
                return
            if was_on is None:
                if self._state_spec(ch) is not None:
                    log.warning("%s %s: its state could not be read before, so it was left OFF",
                                self.profile.display_name, ch)
            elif restored and not still_on:
                attempt(f"restore {ch} output", self._switch, ch, True)
            else:
                errors.append(f"{ch}: its settings were not all restored, so it was left OFF")

        def may_be_live(ch: str, changed: Callable[[], bool]) -> bool:
            """It cannot say whether it is on, and was not switched off here: its settings are left alone."""
            if self._state_spec(ch) is not None or self._commanded.get(ch) is False:
                return False
            with contextlib.suppress(DsoError):
                if not changed():
                    return True
            errors.append(f"{ch}: it may be on, and cannot say so, so its settings were left as they are")
            return True

        for ch, st in reversed(list(saved.get("channels", {}).items())):
            if ch in still_on or may_be_live(ch, lambda ch=ch, st=st: (st["v_set"], st["i_set"]) != (
                    self._read_setpoint("set_voltage", ch), self._read_setpoint("set_current", ch))):
                continue                        # changing the settings of a live output is not restoring it
            v_ok = st["v_set"] is not None and attempt(f"restore {ch} V", self.set_voltage, ch, st["v_set"])
            i_ok = st["i_set"] is not None and attempt(f"restore {ch} I", self.set_current, ch, st["i_set"])
            switch_back(ch, st["on"], v_ok and i_ok)
        if "load" in saved and LOAD_INPUT not in still_on and not may_be_live(LOAD_INPUT, lambda: (
                saved["load"]["mode"], saved["load"]["level"]) != (self._read_mode(), self._read_level(
                    self._active_load_mode))):
            st = saved["load"]
            mode_ok = attempt("restore mode", self.set_mode, st["mode"])
            level_ok = st["level"] is not None and attempt(
                "restore level", self.set_level, st["level"], mode=st["mode"])
            switch_back(LOAD_INPUT, st["on"], mode_ok and level_ok)
        return errors

    @contextlib.contextmanager
    def preserved(self):
        """Snapshot setpoints & output state on entry; restore setpoints and safe state on exit.

        To avoid glitching the DUT with stale setpoints, teardown always forces outputs OFF via
        `safe_state()`, restores saved setpoints, and (on normal exit only) re-enables outputs that
        were ON at entry, if all of their settings were restored, no safe state came in between and the connection
        is still the same one. The settings of an output that does not go off, or that may be on and cannot say so,
        are left alone. Note that an output that was ON before entering `preserved()` will briefly power-cycle OFF
        during restoration. If another program has switched the instrument off or taken it over meanwhile, only what
        this driver switched on goes off. Never masks an exception raised by the body: if teardown also fails, the
        original body exception is re-raised with teardown errors logged / attached.
        """
        with self._one_operation(changes=True) as began:
            saved = self._snapshot_preserved_state()
        body_exc: BaseException | None = None
        try:
            yield self
        except BaseException as exc:
            body_exc = exc
            raise
        finally:
            with self._one_operation(began=began):
                blocked = self._restoring_blocked()
                if blocked is None:
                    teardown_errors = self._restore_preserved_state(saved, keep_outputs_off=body_exc is not None)
                else:
                    self._switch_own_outputs_off("preserved() could not restore the settings")
                    teardown_errors = [f"the settings were not restored: {blocked}"]
            if teardown_errors:
                summary = "; ".join(teardown_errors)
                if body_exc is not None:
                    log.error("%s preserved() teardown also failed after %r: %s", self.profile.display_name, body_exc, summary)
                    if hasattr(body_exc, "add_note"):
                        body_exc.add_note(f"{self.profile.display_name} teardown errors: {summary}")
                else:
                    raise DsoError(f"{self.profile.display_name} preserved() restore failed: {summary}")

    def _restoring_blocked(self) -> str | None:
        """Why `preserved()` must leave the instrument alone: it is somebody else's now, or cannot be reached."""
        taken_over = getattr(self.transport, "taken_over", None)
        if taken_over:
            return str(taken_over)
        try:
            if self.link_lost and self._reopen is not None:
                self.reconnect()
            self._take_control()
        except Exception as exc:  # noqa: BLE001 - said in the error that `preserved()` raises
            return str(exc) or type(exc).__name__
        return None

    @_operation()
    def snapshot(self) -> dict[str, str]:
        """Settings snapshot for logging & library metadata."""
        out: dict[str, str] = {"Model": self.profile.display_name}
        if self.profile.archetype == "power_stimulus":
            for ch in (self.channels or ("CH1",)):
                try:
                    r = self.read_output(ch)
                    if r.voltage_set_v is not None:
                        out[f"{ch} V set"] = f"{r.voltage_set_v:g} V"
                    if r.current_set_a is not None:
                        out[f"{ch} I limit"] = f"{r.current_set_a:g} A"
                    if r.output_on is not None:
                        out[f"{ch} output"] = "on" if r.output_on else "off"
                except Exception:  # noqa: BLE001
                    pass
        elif self.profile.archetype == "electronic_load":
            try:
                lr = self.read_input()
                if lr.mode:
                    out["Mode"] = lr.mode
                if lr.input_on is not None:
                    out["Input"] = "on" if lr.input_on else "off"
            except Exception:  # noqa: BLE001
                pass
        return out

    def close(self) -> None:
        """Close the connection. Outputs stay as they are."""
        _UNCLOSED.discard(self)
        self.transport.close()

    def __enter__(self) -> "ScpiProfileDriver":
        return self

    def __exit__(self, exc_type, _exc, _tb) -> None:
        """After an exception, the outputs switched on through this driver go off (see `keep_outputs_on`).
        After a normal end they stay as they are."""
        try:
            if exc_type is not None:
                self._switch_own_outputs_off(f"the block using it ended with {exc_type.__name__}")
        finally:
            self.close()


# Drivers of real connections that have switched an output on. They are kept alive here: a script may have let go
# of one, and its output must still be switched off.
_UNCLOSED: set[ScpiProfileDriver] = set()


def _switch_off_unclosed(drivers: Iterable[ScpiProfileDriver]) -> None:
    for drv in drivers:
        drv._switch_own_outputs_off("the program ended without closing it")


@atexit.register
def _at_exit() -> None:
    _switch_off_unclosed(list(_UNCLOSED))


class _FakeClock:
    """Deterministic virtual clock for testing `pacing_ms` and `settle_ms` without real sleeps."""

    def __init__(self) -> None:
        self.now_s = 0.0
        self.sleeps_s: list[float] = []

    def clock(self) -> float:
        return self.now_s

    def sleep(self, seconds: float) -> None:
        self.sleeps_s.append(float(seconds))
        self.now_s += float(seconds)


def _fake_idn_for_profile(profile: ScpiProfile) -> str:
    """Build a deterministic fake `*IDN?` string consistent with `profile`."""
    pid = profile.id
    if "xdm1041" in pid:
        return "OWON,XDM1041,SIM-001,V3.8.0-fake"
    if "sdm3045x" in pid:
        return "Siglent Technologies,SDM3045X,SIM-001,1.01.01-fake"
    if "spd3303x" in pid:
        return "Siglent Technologies,SPD3303X-E,SIM-001,1.01.01-fake"
    if "spe6103" in pid:
        return "OWON,SPE6103,SIM-001,V1.0.0-fake"
    if "sdl1020x" in pid:
        return "Siglent Technologies,SDL1020X-E,SIM-001,1.1.1-fake"
    return f"MetriDeckFake,{profile.display_name},SIM-001,0.0-fake"


def make_fake_profile_driver(
    profile: ScpiProfile,
    *,
    virtual_clock: bool = True,
) -> ScpiProfileDriver:
    """Create a deterministic `--fake` `ScpiProfileDriver` matching `profile`'s SCPI dialect & quirks."""
    fake_idn = _fake_idn_for_profile(profile)
    state: dict[str, Any] = {
        "mode": "VDC",
        "load_mode": "CC",
        "load_levels": {"CC": 0.5, "CV": 12.0, "CR": 100.0, "CP": 6.0},
        "load_on": False,
        "channels": {
            ch: {"v_set": 5.0, "i_set": 1.0, "on": False}
            for ch in (profile.switches if profile.archetype == "power_stimulus" else ())
        },
        "dmm_values": {
            "primary": 3.301,
            "vdc": 3.301,
            "vac": 1.167,
            "idc": 0.125,
            "res": 1000.0,
            "freq": 1000.0,
        },
    }

    def _raw_for_cmd(spec: CommandSpec, physical_value: float) -> str:
        scale, offset = _effective_scale_offset(spec, fake_idn)
        raw = (physical_value - offset) / (scale if scale != 0 else 1.0)
        return f"{raw:.6g}"

    def handler(cmd: str) -> str | None:
        upper = cmd.strip().upper()
        if upper == "*IDN?":
            return fake_idn

        # Power stimulus commands
        if profile.archetype == "power_stimulus":
            ros = profile.commands.get("read_output_state")
            if ros and ros.query and ros.bitmask and upper == ros.query.strip().upper():
                reg = 0
                for ch, bit in ros.bitmask.items():
                    if state["channels"].get(ch, {}).get("on"):
                        reg |= 1 << int(bit)
                return f"0x{reg:04x}"

            for ch, ch_state in state["channels"].items():
                sv = profile.commands.get("set_voltage")
                si = profile.commands.get("set_current")
                so = profile.commands.get("set_output")
                rv = profile.commands.get("read_voltage")
                ri = profile.commands.get("read_current")
                if sv and sv.query and upper == sv.query.format(ch=ch).upper():
                    return f"{ch_state['v_set']:.4f}"
                if si and si.query and upper == si.query.format(ch=ch).upper():
                    return f"{ch_state['i_set']:.4f}"
                if rv and rv.query and upper == rv.query.format(ch=ch).upper():
                    v_out = ch_state["v_set"] if ch_state["on"] else 0.0
                    return _raw_for_cmd(rv, v_out)
                if ri and ri.query and upper == ri.query.format(ch=ch).upper():
                    i_out = min(ch_state["i_set"], ch_state["v_set"] / 10.0) if ch_state["on"] else 0.0
                    return _raw_for_cmd(ri, i_out)
                if (ros and ros.query and not ros.bitmask and upper == ros.query.format(ch=ch).upper()) or (
                    so and so.query and upper == so.query.format(ch=ch).upper()
                ):
                    return "ON" if ch_state["on"] else "OFF"
                # Writes: match voltage / current / output
                if sv and sv.write:
                    prefix = sv.write.split("{value")[0].format(ch=ch).upper()
                    if upper.startswith(prefix):
                        m = _FLOAT_RE.search(cmd[len(prefix):])
                        if m:
                            ch_state["v_set"] = float(m.group(0))
                        return None
                if si and si.write:
                    prefix = si.write.split("{value")[0].format(ch=ch).upper()
                    if upper.startswith(prefix):
                        m = _FLOAT_RE.search(cmd[len(prefix):])
                        if m:
                            ch_state["i_set"] = float(m.group(0))
                        return None
                if so and so.write:
                    for val, flag in (("ON", True), ("OFF", False), ("1", True), ("0", False)):
                        if upper == so.write.format(ch=ch, on_off=val, on_10=val).upper():
                            ch_state["on"] = flag
                            return None

        # Electronic load commands
        if profile.archetype == "electronic_load":
            rv = profile.commands.get("read_voltage")
            ri = profile.commands.get("read_current")
            rp = profile.commands.get("read_power")
            sm = profile.commands.get("set_mode")
            si = profile.commands.get("set_input")
            cur_mode = state["load_mode"]
            cur_level = state["load_levels"].get(cur_mode, 0.5)
            v_sim = cur_level if (cur_mode == "CV" and state["load_on"]) else (12.0 if state["load_on"] else 12.05)
            i_sim = (
                cur_level if cur_mode == "CC"
                else (v_sim / max(cur_level, 0.1) if cur_mode == "CR" else (cur_level / max(v_sim, 0.1) if cur_mode == "CP" else 0.5))
            ) if state["load_on"] else 0.0

            if rv and rv.query and upper == rv.query.upper():
                return _raw_for_cmd(rv, v_sim)
            if ri and ri.query and upper == ri.query.upper():
                return _raw_for_cmd(ri, i_sim)
            if rp and rp.query and upper == rp.query.upper():
                return _raw_for_cmd(rp, v_sim * i_sim)
            if sm and sm.query and upper == sm.query.upper():
                return profile.modes.get(cur_mode, cur_mode)
            if si and si.query and upper == si.query.upper():
                return "1" if state["load_on"] else "0"

            # Per-mode and generic level queries/writes
            for m_key in ("CC", "CV", "CR", "CP"):
                lspec = profile.commands.get(f"set_level_{m_key.lower()}") or (
                    profile.commands.get("set_level") if m_key == cur_mode else None
                )
                if lspec is None:
                    continue
                if lspec.query and upper == lspec.query.upper():
                    return f"{state['load_levels'][m_key]:.4f}"
                if lspec.write:
                    prefix = lspec.write.split("{value")[0].upper()
                    if upper.startswith(prefix):
                        m = _FLOAT_RE.search(cmd[len(prefix):])
                        if m:
                            state["load_levels"][m_key] = float(m.group(0))
                        return None

            if sm and sm.write:
                prefix = sm.write.split("{mode")[0].upper()
                if upper.startswith(prefix):
                    raw_mode = cmd[len(prefix):].strip().upper()
                    for canon, word in profile.modes.items():
                        if raw_mode == word.upper() or raw_mode == canon.upper():
                            state["load_mode"] = canon.upper()
                            return None
                    state["load_mode"] = raw_mode
                    return None
            if si and si.write:
                for val, flag in (("ON", True), ("OFF", False), ("1", True), ("0", False)):
                    if upper == si.write.format(on_off=val, on_10=val).upper():
                        state["load_on"] = flag
                        return None

        # Scalar meter commands
        for fn_name, fn_cmd in profile.functions.items():
            if upper == fn_cmd.strip().upper():
                state["mode"] = fn_name
                return None
        for cmd_name, spec in profile.commands.items():
            if spec.query and upper == spec.query.strip().upper():
                key = cmd_name.removeprefix("read_")
                val = state["dmm_values"].get(key, state["dmm_values"]["primary"])
                return _raw_for_cmd(spec, val)
        # Never enqueue a bogus reply for an unrecognized write command (L7).
        return "0" if upper.endswith("?") else None

    vclk = _FakeClock() if virtual_clock else None
    tr = FakeScpiTransport(
        handler,
        resource_name=f"fake://{profile.id}",
        clock=vclk.clock if vclk is not None else None,
    )
    drv = ScpiProfileDriver(
        profile,
        tr,
        clock=vclk.clock if vclk is not None else None,
        sleep=vclk.sleep if vclk is not None else None,
        switch_off_at_exit=False,
    )
    drv._fake_clock = vclk  # type: ignore[attr-defined]
    drv._fake_state = state  # type: ignore[attr-defined]
    return drv
