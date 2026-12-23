"""Declarative YAML/TOML SCPI profile schema, driver engine, and deterministic `--fake` simulator.

Supports firmware quirk hooks:
- Profile-wide `pacing_ms` and per-command `settle_ms` delays (e.g. Siglent SPD ~300 ms relay settle).
- Response parsing via `regex`, numeric `scale` / `offset` transforms, conditional firmware `quirks`
  (e.g. OWON XDM1041 `FREQ` bug gated on firmware IDN), hex `bitmask` status decoding (e.g. Siglent
  SPD3303X `SYSTem:STATus?`), and anchored `overload_pattern` detection (`9.9E37`, `OL`, etc.).
- Per-channel / per-mode setpoint `limits`, strict `readback_verify` checks (rejecting `None` /
  unparseable readbacks).

`metrideck.outputs` (an output engine) runs the same supply and load profiles, more strictly: there an output counts as
OFF only once the instrument itself has said so. Nothing uses it yet.
"""
from __future__ import annotations

import contextlib
import logging
import math
import re
import string
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from ..errors import DsoError, ProtocolError
from ..instruments.models import ModelDescription
from ..transport import FakeScpiTransport, SerialScpiTransport, TcpSocketTransport, Transport, VisaTransport
from .protocols import LoadReading, Measurement, PowerReading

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
    ) -> None:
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
        if fake:
            return make_fake_profile_driver(profile)
        opts = dict(options or {})
        skip_idn = bool(opts.get("skip_idn_check", False))

        # Route through a running ScopeService slot when configured & available (H6).
        # Fall back to direct I/O ONLY if service discovery fails or the service has no slot for this
        # instrument; never swallow post-connect slot/IDN failures or leak the remote connection.
        if instrument_id and not opts.get("direct", False):
            service_ep = None
            try:
                from ..service import launch

                ep = launch.find_service()
                if ep is not None:
                    st = launch.fetch_status(ep, protocol=2)
                    slots = (st or {}).get("instruments") or {}
                    if instrument_id in slots and not (slots[instrument_id] or {}).get("retiring"):
                        service_ep = ep
            except Exception as exc:  # noqa: BLE001 - service discovery unavailable -> direct fallback
                log.debug("service discovery unavailable for %s: %s", instrument_id, exc)

            if service_ep is not None:
                from ..service.client import RemoteScpiTransport

                tr: Transport = RemoteScpiTransport.connect(
                    service_ep,
                    instrument_id,
                    share=True,
                    timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
                )
                try:
                    return cls(profile, tr, verify_idn=not skip_idn)
                except BaseException:
                    tr.close()
                    raise

        if not endpoint:
            raise ValueError(f"{profile.display_name} requires a connection port or address")
        if profile.connection == "tcp":
            tr = TcpSocketTransport.open(
                endpoint,
                timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
                default_port=profile.default_port or 5025,
            )
        elif profile.connection == "serial":
            tr = SerialScpiTransport.open(
                endpoint,
                baudrate=int(opts.get("baudrate", profile.baudrate)),
                timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
                eol=profile.eol.encode("ascii"),
                dtr=opts.get("dtr", profile.dtr),
            )
        else:
            backend = opts.get("backend", "auto")
            tr = VisaTransport.open(
                endpoint,
                timeout_ms=int(opts.get("timeout_ms", timeout_ms)),
                backend=backend,
                eol=profile.eol,
            )
        try:
            return cls(profile, tr, verify_idn=not skip_idn)
        except BaseException:
            tr.close()
            raise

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
    def set_function(self, function: str) -> None:
        cmd = self.profile.functions.get(function)
        if cmd is None:
            allowed = ", ".join(sorted(self.profile.functions))
            raise ValueError(f"unknown function {function!r} for {self.profile.display_name} (choose from: {allowed})")
        spec = self.profile.commands.get("set_function")
        settle = spec.settle_ms if spec is not None else 0
        wire = spec.write.format(cmd=cmd) if (spec is not None and spec.write) else cmd
        self._write(wire, settle_ms=settle)

    def read_measurement(self, field_name: str = "primary") -> Measurement:
        cmd_key = f"read_{field_name}" if f"read_{field_name}" in self.profile.commands else field_name
        spec = self._spec(cmd_key)
        if not spec.query:
            raise DsoError(f"command {cmd_key!r} on {self.profile.display_name} has no query template")
        if spec.quirks and not self.identity:
            self.identify()
        reply = self._query(spec.query, settle_ms=spec.settle_ms)
        return parse_scpi_measurement(reply, spec, identity=self.identity or None)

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

    def set_voltage(self, channel: str, volts: float) -> None:
        ch = self._check_channel(channel)
        v = _validate_finite_setpoint(f"{ch} voltage", volts, maximum=self._channel_limit(ch, "v_max"), unit="V")
        spec = self._spec("set_voltage")
        assert spec.write is not None
        self._write(spec.write.format(ch=ch, value=v), settle_ms=spec.settle_ms)
        if spec.readback_verify and spec.query:
            rb = parse_scpi_measurement(self._query(spec.query.format(ch=ch)), spec, identity=self.identity or None)
            if rb.value is None or abs(rb.value - v) > spec.verify_tol:
                raise DsoError(
                    f"{self.profile.display_name} {ch} voltage readback mismatch: asked {v} V, got {rb.value!r} V"
                )

    def set_current(self, channel: str, amps: float) -> None:
        ch = self._check_channel(channel)
        a = _validate_finite_setpoint(f"{ch} current", amps, maximum=self._channel_limit(ch, "i_max"), unit="A")
        spec = self._spec("set_current")
        assert spec.write is not None
        self._write(spec.write.format(ch=ch, value=a), settle_ms=spec.settle_ms)
        if spec.readback_verify and spec.query:
            rb = parse_scpi_measurement(self._query(spec.query.format(ch=ch)), spec, identity=self.identity or None)
            if rb.value is None or abs(rb.value - a) > spec.verify_tol:
                raise DsoError(
                    f"{self.profile.display_name} {ch} current readback mismatch: asked {a} A, got {rb.value!r} A"
                )

    def set_output(self, channel: str, on: bool) -> None:
        ch = self._check_channel(channel)
        spec = self._spec("set_output")
        assert spec.write is not None
        on_off = "ON" if on else "OFF"
        on_10 = "1" if on else "0"
        self._write(spec.write.format(ch=ch, on_off=on_off, on_10=on_10), settle_ms=spec.settle_ms)

    def _query_output_state(self, ch: str) -> bool | None:
        so = self.profile.commands.get("read_output_state") or self.profile.commands.get("set_output")
        if so is None or not so.query:
            return None
        raw_state = self._query(so.query.format(ch=ch)).strip()
        if so.bitmask:
            bit = so.bitmask.get(ch)
            if bit is None:
                return None
            return _parse_bitmask_state(raw_state, bit)
        upper = raw_state.upper()
        if upper in ("1", "ON", "TRUE"):
            return True
        if upper in ("0", "OFF", "FALSE"):
            return False
        return None

    def read_output(self, channel: str) -> PowerReading:
        ch = self._check_channel(channel)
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
        out_on = self._query_output_state(ch)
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

    def set_mode(self, mode: str) -> None:
        canon = self._canonical_load_mode(mode)
        if self.profile.modes and canon not in self.profile.modes:
            allowed = ", ".join(sorted(self.profile.modes))
            raise ValueError(f"unknown load mode {mode!r} for {self.profile.display_name} (choose from: {allowed})")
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

    def set_level(self, value: float, *, mode: str | None = None) -> None:
        active = self._canonical_load_mode(mode) if mode is not None else self._active_load_mode
        lim = (self.profile.limits.get(active) or {}).get("max")
        spec = self._level_spec_for_mode(active)
        val = _validate_finite_setpoint(f"{active} level", value, maximum=lim, unit=spec.unit)
        assert spec.write is not None
        self._write(spec.write.format(value=val), settle_ms=spec.settle_ms)
        if spec.readback_verify and spec.query:
            rb = parse_scpi_measurement(self._query(spec.query), spec, identity=self.identity or None)
            if rb.value is None or abs(rb.value - val) > spec.verify_tol:
                raise DsoError(
                    f"{self.profile.display_name} {active} level readback mismatch: asked {val}, got {rb.value!r}"
                )

    def set_input(self, on: bool) -> None:
        spec = self._spec("set_input")
        assert spec.write is not None
        on_off = "ON" if on else "OFF"
        on_10 = "1" if on else "0"
        self._write(spec.write.format(on_off=on_off, on_10=on_10), settle_ms=spec.settle_ms)

    def read_input(self) -> LoadReading:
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
        in_on: bool | None = None
        si = self.profile.commands.get("set_input")
        if si and si.query:
            raw_s = self._query(si.query).strip().upper()
            if raw_s in ("1", "ON"):
                in_on = True
            elif raw_s in ("0", "OFF"):
                in_on = False
        mode = self._active_load_mode
        sm = self.profile.commands.get("set_mode")
        if sm and sm.query:
            mode = self._canonical_load_mode(self._query(sm.query).strip()) or mode
            self._active_load_mode = mode
        return LoadReading(voltage_v=v_m.value, current_a=i_m.value, power_w=p_val, input_on=in_on, mode=mode)

    # ---- Safe-state & rollback -------------------------------------------------------------------
    def safe_state(self) -> None:
        """Put ALL controllable outputs/inputs into their declared fail-safe state.

        Always attempts every channel even if an earlier channel raises, then raises a combined
        `DsoError` if any channel failed (C2).
        """
        errors: list[str] = []
        if self.profile.archetype == "power_stimulus":
            want_on = str(self.profile.safe_state.get("outputs", "off")).strip().lower() == "on"
            for ch in (self.channels or ("CH1",)):
                try:
                    self.set_output(ch, want_on)
                except Exception as exc:  # noqa: BLE001 - continue turning remaining channels off!
                    errors.append(f"{ch}: {exc}")
        elif self.profile.archetype == "electronic_load":
            want_on = str(self.profile.safe_state.get("input", "off")).strip().lower() == "on"
            try:
                self.set_input(want_on)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"input: {exc}")
        if errors:
            raise DsoError(f"{self.profile.display_name} safe_state failed on: {'; '.join(errors)}")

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
            level_val: float | None = None
            lspec = self._level_spec_for_mode(lr.mode or self._active_load_mode)
            if lspec.query:
                level_val = parse_scpi_measurement(self._query(lspec.query), lspec).value
            saved["load"] = {"mode": lr.mode or self._active_load_mode, "level": level_val, "on": lr.input_on}
        return saved

    def _restore_preserved_state(self, saved: dict[str, Any], *, keep_outputs_off: bool) -> list[str]:
        errors: list[str] = []
        # Step 1: always force outputs/inputs OFF first before changing setpoints.
        try:
            self.safe_state()
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))

        # Step 2: restore saved setpoints (and original output state if normal exit).
        if "channels" in saved:
            for ch, st in reversed(list(saved["channels"].items())):
                if st.get("v_set") is not None:
                    try:
                        self.set_voltage(ch, float(st["v_set"]))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"restore {ch} V: {exc}")
                if st.get("i_set") is not None:
                    try:
                        self.set_current(ch, float(st["i_set"]))
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"restore {ch} I: {exc}")
                if not keep_outputs_off and st.get("on") is True:
                    try:
                        self.set_output(ch, True)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"restore {ch} output: {exc}")
        elif "load" in saved:
            st = saved["load"]
            if st.get("mode"):
                try:
                    self.set_mode(str(st["mode"]))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"restore mode: {exc}")
            if st.get("level") is not None:
                try:
                    self.set_level(float(st["level"]), mode=st.get("mode"))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"restore level: {exc}")
            if not keep_outputs_off and st.get("on") is True:
                try:
                    self.set_input(True)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"restore input: {exc}")
        return errors

    @contextlib.contextmanager
    def preserved(self):
        """Snapshot setpoints & output state on entry; restore setpoints and safe state on exit.

        To avoid glitching the DUT with stale setpoints, teardown always forces outputs OFF via
        `safe_state()`, restores saved setpoints, and (on normal exit only) re-enables outputs that
        were ON at entry. Note that an output that was ON before entering `preserved()` will briefly
        power-cycle OFF during restoration. Never masks an exception raised by the body: if teardown
        also fails, the original body exception is re-raised with teardown errors logged / attached.
        """
        saved = self._snapshot_preserved_state()
        body_exc: BaseException | None = None
        try:
            yield self
        except BaseException as exc:
            body_exc = exc
            raise
        finally:
            teardown_errors = self._restore_preserved_state(saved, keep_outputs_off=body_exc is not None)
            if teardown_errors:
                summary = "; ".join(teardown_errors)
                if body_exc is not None:
                    log.error("%s preserved() teardown also failed after %r: %s", self.profile.display_name, body_exc, summary)
                    if hasattr(body_exc, "add_note"):
                        body_exc.add_note(f"{self.profile.display_name} teardown errors: {summary}")
                else:
                    raise DsoError(f"{self.profile.display_name} preserved() restore failed: {summary}")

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
        self.transport.close()

    def __enter__(self) -> "ScpiProfileDriver":
        return self

    def __exit__(self, *_exc) -> None:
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
            for ch in (profile.channels or ("CH1",))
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
    )
    drv._fake_clock = vclk  # type: ignore[attr-defined]
    drv._fake_state = state  # type: ignore[attr-defined]
    return drv
