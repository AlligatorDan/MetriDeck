"""Declarative YAML/TOML SCPI profile schema, driver engine, and deterministic `--fake` simulator.

Supports firmware quirk hooks:
- Profile-wide `pacing_ms` and per-command `settle_ms` delays (e.g. Siglent SPD ~300 ms relay settle).
- Response parsing via `regex`, numeric `scale` / `offset` transforms, conditional firmware `quirks`
  (e.g. OWON XDM1041 `FREQ` bug gated on firmware IDN), hex `bitmask` status decoding (e.g. Siglent
  SPD3303X `SYSTem:STATus?`), and anchored `overload_pattern` detection (`9.9E37`, `OL`, etc.).
- Per-channel / per-mode setpoint `limits`, strict `readback_verify` checks (rejecting `None` /
  unparseable readbacks).

`ScpiProfileDriver` runs meter profiles. Supply and load profiles are parsed and checked here, and run only by
`metrideck.outputs` (an output engine in the service), where an output counts as OFF only once the instrument
itself has said so.
"""
from __future__ import annotations

import contextlib
import functools
import logging
import math
import re
import string
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml

from ..errors import DsoError, ProtocolError
from ..instruments.models import ModelDescription
from ..transport import FakeScpiTransport, SerialScpiTransport, TcpSocketTransport, Transport, VisaTransport
from ..units import NOT_A_NUMBER, parse_reply, parse_unit, plain_unit, split_unit
from ..yamlio import UniqueKeyLoader
from .protocols import Measurement, SafeStateResult

if TYPE_CHECKING:
    from ..service.launch import ServiceWatch

log = logging.getLogger(__name__)

Archetype = Literal["scalar_meter", "power_stimulus", "electronic_load"]
ConnectionKind = Literal["tcp", "serial", "visa"]

_VALID_ARCHETYPES = frozenset({"scalar_meter", "power_stimulus", "electronic_load"})
_VALID_CONNECTIONS = frozenset({"tcp", "serial", "visa"})
_ALLOWED_TEMPLATE_FIELDS = frozenset({"ch", "value", "on_off", "on_10", "mode", "cmd"})
_NUMBER_START_RE = re.compile(r"[+-]?\d+(?:\.\d*)?(?:[eE][+-]?\d+)?")
_UNIT_END_RE = re.compile(r"[^\d.]+$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
LOAD_INPUT = "input"        # what an electronic load's one switch is called where a supply has a channel name
_LOAD_MODES = ("CC", "CV", "CR", "CP")


def _operation():
    """A method that is one operation: no other thread's commands come between its own."""
    def wrap(fn):
        @functools.wraps(fn)
        def run(self, *args, **kwargs):
            with self._one_operation():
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

    def reading_unit(self, name: str) -> str | None:
        """What a reading is in, if that is known without asking the instrument."""
        metric = name.rpartition(".")[2]
        own = self.commands.get(f"read_{name}") or self.commands.get(name) or self.commands.get(f"read_{metric}")
        if own is not None and own.unit:
            return own.unit                             # what its file says the numbers are in
        return {"voltage": "V", "current": "A"}.get(metric) or ("W" if name == "power" else None)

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
            if isinstance(bv, bool):                        # YAML reads "on" and "yes" as true, and that would be 1
                raise ValueError(f"{source}: limits[{scope_key!r}][{bk!r}] must be a number, not {bv}")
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
    raw = yaml.load(path.read_text(encoding="utf-8"), UniqueKeyLoader)  # noqa: S506 (it is a SafeLoader)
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


def _plain_reading(text: str, spec: CommandSpec, *, scaled: bool) -> float:
    """The number of a reply without a `regex`, in the unit of the profile. `scaled`: the profile converts it itself."""
    if (number := _NUMBER_START_RE.match(text)) and abs(float(number[0])) >= NOT_A_NUMBER:
        return float(number[0])                             # SCPI's "no reading" and overload: no unit turns them into one
    own = plain_unit(spec.unit)
    body = plain_unit(text)
    if own and body.lower().endswith(own.lower()) and parse_unit(own) is None:
        body = body[:-len(own)]                             # a unit only the profile knows, such as "rpm"
    try:
        value, unit = parse_reply(body)
        want, want_scale = split_unit(own) if parse_unit(own) else ("", 1.0)
    except ValueError as e:
        raise ProtocolError(f"SCPI reply {text!r}: {e}; a profile can pick the number with a regex") from e
    if unit and want and unit.lower() != want.lower():
        raise ProtocolError(f"SCPI reply {text!r} is in {unit}, not in {spec.unit}")
    if not unit:
        return value
    if scaled:
        return parse_reply(_UNIT_END_RE.sub("", body))[0]
    return value / want_scale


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
        raise ProtocolError("empty SCPI reply instead of a reading")
    if spec.overload_pattern and re.search(spec.overload_pattern, text, re.IGNORECASE):
        return Measurement(None, unit=spec.unit, mode=mode, overload=True, raw=text)

    if spec.regex:
        m = re.search(spec.regex, text)
        if m is None:
            raise ProtocolError(f"SCPI reply {text!r} did not match regex {spec.regex!r}")
        token = m.group(1) if m.lastindex else m.group(0)
        try:
            raw_val = float(token)
        except ValueError as e:
            raise ProtocolError(f"invalid numeric token {token!r} in SCPI reply {text!r}") from e
    else:
        raw_val = _plain_reading(text, spec, scaled=_effective_scale_offset(spec, identity)[0] != 1.0)

    if abs(raw_val) == 9.91e37:                             # SCPI's "not a number": there is no reading
        return Measurement(None, unit=spec.unit, mode=mode, overload=False, raw=text)
    if not math.isfinite(raw_val) or abs(raw_val) >= NOT_A_NUMBER:
        return Measurement(None, unit=spec.unit, mode=mode, overload=True, raw=text)
    if spec.overload_threshold is not None and abs(raw_val) >= spec.overload_threshold:
        return Measurement(None, unit=spec.unit, mode=mode, overload=True, raw=text)

    scale, offset = _effective_scale_offset(spec, identity)
    scaled = raw_val * scale + offset
    unit = spec.unit
    if not unit and not spec.regex:
        with contextlib.suppress(ValueError):
            unit = parse_reply(plain_unit(text))[1]         # the profile does not know it, but the instrument says it
    return Measurement(scaled, unit=unit, mode=mode, overload=False, raw=text)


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


class ScpiProfileDriver:
    """Runtime driver executing a declarative `ScpiProfile` over any `Transport`: a `ScalarMeter`.

    Enforces `pacing_ms`, per-command `settle_ms`, quirk transforms and `idn_match` verification. A power supply
    or electronic load profile is never run by this class: `open()` and `make_fake_profile_driver()` hand it to
    `metrideck.outputs` (`SupplyDriver`, `LoadDriver`), which switches it only through its output engine.
    """

    def __init__(
        self,
        profile: ScpiProfile,
        transport: Transport,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        verify_idn: bool = False,
    ) -> None:
        if profile.archetype in ("power_stimulus", "electronic_load"):
            raise DsoError(f"{profile.display_name} is a power supply or load: open it with metrideck.open_instrument "
                           "(it is switched only through its output engine)")
        self.profile = profile
        self.transport = transport
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._last_io_at: float | None = None
        self.identity: str = getattr(transport, "identity", None) or ""
        self._model_desc = profile.to_model_description()
        self.channels: tuple[str, ...] = profile.channels
        self.reading_fields: tuple[str, ...] = self._model_desc.readings
        self._reopen: Callable[[], Transport] | None = None     # opens the same link again
        self._watch: ServiceWatch | None = None                 # of a direct connection: for a service that has it
        self._op_lock = threading.RLock()           # one operation at a time
        self._in_operation = False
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
        clock: Any = None,
    ) -> "ScpiProfileDriver":
        """`clock`: of a simulated supply or load, if it shares its time with others."""
        if profile.archetype in ("power_stimulus", "electronic_load"):
            from ..outputs.driver import open_output_driver       # a supply or load: only through its engine

            return open_output_driver(profile, endpoint, fake=fake, timeout_ms=timeout_ms, options=options,
                                      instrument_id=instrument_id, clock=clock)
        opts = dict(options or {})
        if fake:
            return make_fake_profile_driver(profile)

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
        return drv

    @staticmethod
    def _service_link(instrument_id: str | None, *, model: str | None, endpoint: str | None, timeout_ms: int,
                      opts: dict[str, Any]) -> Any:
        """A connection through the running service, or None if none runs or it does not have the instrument."""
        if not instrument_id or opts.get("direct", False):
            return None
        from ..service import launch
        from ..service.client import RemoteScpiTransport

        if opening := opts.get("_log_connection"):
            return opening.scpi(instrument_id, {"model": model, "endpoint": endpoint}, int(opts.get("timeout_ms", timeout_ms)))
        found = launch.service_entry(instrument_id, model=model, endpoint=endpoint)
        if found is None:
            return None
        return RemoteScpiTransport.connect(
            found[0],
            instrument_id,
            share=True,
            timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
            expect={"model": model, "endpoint": endpoint},      # it may change between the question and the hello
        )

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
        """Open the same connection again."""
        if self._reopen is None:
            raise DsoError(f"{self.profile.display_name}: this connection cannot be opened again")
        with self._op_lock:
            with contextlib.suppress(Exception):
                self.transport.close()
            self._last_io_at = None
            self.transport = self._reopen()

    @contextlib.contextmanager
    def _one_operation(self) -> Iterator[None]:
        """No other thread's commands come between this operation's own. A service started since that has this
        instrument too is gone through from now on: two programs must not be on it without either knowing."""
        with self._op_lock:
            if self._in_operation:
                yield
                return
            self._in_operation = True
            try:
                self._go_through_service()
                yield
            finally:
                self._in_operation = False

    def _go_through_service(self) -> None:
        if self._watch is None or self._reopen is None or not self._watch.appeared():
            return
        with contextlib.suppress(Exception):
            self.transport.close()                  # first: the service may want the same port
            self.transport.lost = True              # if that is all that comes of it: `reconnect()` opens it again
        self.transport = self._reopen()
        log.info("%s goes through %s from now on", self.profile.display_name, self.transport.resource_name)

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

    def _write(self, cmd: str, *, settle_ms: int = 0) -> None:
        self._pace()
        self.transport.write(cmd)
        self._last_io_at = self._clock()
        self._settle(settle_ms)

    def _query(self, cmd: str, *, settle_ms: int = 0) -> str:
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
    @_operation()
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
        return {name: self.read_measurement(name) for name in wanted}

    def snapshot(self) -> dict[str, str]:
        """Settings snapshot for logging & library metadata."""
        return {"Model": self.profile.display_name}

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "ScpiProfileDriver":
        return self

    def __exit__(self, exc_type, _exc, _tb) -> None:
        self.close()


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
    if "dc310s" in pid:
        return "KIPRIM,DC310S,SIM-001,FV:V0.0.0-fake"
    if "oel3015" in pid:
        return "OWON,OEL3015,SIM-001,FV:V0.0.0-fake"
    return f"MetriDeckFake,{profile.display_name},SIM-001,0.0-fake"


def make_fake_profile_driver(
    profile: ScpiProfile,
    *,
    virtual_clock: bool = True,
) -> Any:
    """Create a deterministic `--fake` `ScpiProfileDriver` matching `profile`'s SCPI dialect & quirks. A supply or
    load gets a `SupplyDriver` or `LoadDriver` on a simulator instead."""
    if profile.archetype in ("power_stimulus", "electronic_load"):
        from ..outputs.driver import open_output_driver

        return open_output_driver(profile, fake=True)
    fake_idn = _fake_idn_for_profile(profile)
    state: dict[str, Any] = {
        "mode": "VDC",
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
        tr.unknown.append(cmd.strip())          # as at the bench, a query that it does not know gets no answer
        return None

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
    )
    drv._fake_clock = vclk  # type: ignore[attr-defined]
    drv._fake_state = state  # type: ignore[attr-defined]
    return drv
