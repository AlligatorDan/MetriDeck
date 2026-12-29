"""Wire protocol constants, parsing, and framing helpers for the FNIRSI LC1020E (OpenLCR)."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...errors import ProtocolError

BAUD = 115200

SUPPORTED_FREQUENCIES = (100, 120, 1000, 10000, 100000)
SUPPORTED_LEVELS = (0.1, 0.3, 0.6)
SUPPORTED_SPEEDS = ("AUTO", "PRECISE", "SLOW", "MED", "FAST")
SUPPORTED_FUNCS = ("AUTO", "R", "C", "L", "Z")
SUPPORTED_SECS = ("AUTO", "ESR", "D", "Q", "THETA", "X")
SUPPORTED_CIRCUITS = ("AUTO", "SER", "PAR")
SUPPORTED_RANGES = ("AUTO", "100", "1K", "10K", "100K")
SUPPORTED_BIAS_THRESHOLDS = ("1e-6", "1e-5", "1e-4", "1e-3")
SUPPORTED_HIST_SPANS = ("1MIN", "10MIN", "1H", "6H", "24H", "7D")
SUPPORTED_KEYS = (
    "POWER", "UP", "DOWN", "LEFT", "RIGHT", "OK",
    "MODE", "FREQ", "LEVEL", "SPEED", "SEC", "RANGE", "OFFSET", "HOLD",
)

MEAS_HEADER = "t_s,freq_hz,state,param,value,unit,sec_param,sec_value,sec_unit,z_ohm,theta_deg"
MATCH_HEADER = "part,value,unit,set"
HIST_HEADER = "ago_s,kind,freq_hz,mean,min,max,unit,after_off"

INVALID_SENTINEL = 9.9e36

BMP_BEGIN_PREFIX = "##OLCR-BMP "
BMP_END = "##OLCR-BMP-END##"
LOG_BEGIN = "##OLCR-LOG-BEGIN##"
LOG_END = "##OLCR-LOG-END##"
MATCH_BEGIN = "##OLCR-MATCH-BEGIN##"
MATCH_END = "##OLCR-MATCH-END##"
HIST_BEGIN = "##OLCR-HIST-BEGIN##"
HIST_END = "##OLCR-HIST-END##"
SWEEP_BEGIN = "##OLCR-SWEEP-BEGIN##"
SWEEP_END = "##OLCR-SWEEP-END##"

_FREQ_TOKENS = {
    100: "100",
    120: "120",
    1000: "1K",
    10000: "10K",
    100000: "100K",
}
_FREQ_STR_TOKENS = {
    "AUTO": "AUTO",
    "100": "100",
    "120": "120",
    "1000": "1K",
    "1K": "1K",
    "10000": "10K",
    "10K": "10K",
    "100000": "100K",
    "100K": "100K",
}
_BMP_HEADER_RE = re.compile(r"^##OLCR-BMP\s+(\d+)##$")
_MAX_BMP_BYTES = 16 * 1024 * 1024  # guard against corrupt length headers


class OpenLcrError(ProtocolError):
    """An OpenLCR command failed or the device reported a non-zero SCPI/system error."""

    def __init__(self, code: int | None, message: str):
        self.code = code
        self.device_message = message
        text = f"OpenLCR error {code}: {message}" if code is not None else message
        super().__init__(text)


@dataclass(frozen=True)
class LcrIdentity:
    """Parsed `*IDN?` response from an OpenLCR device."""

    vendor: str
    model: str
    serial: str
    firmware: str
    raw: str

    def to_dict(self) -> dict[str, str]:
        return {
            "vendor": self.vendor,
            "model": self.model,
            "serial": self.serial,
            "firmware": self.firmware,
            "raw": self.raw,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LcrIdentity:
        return cls(
            vendor=str(data["vendor"]),
            model=str(data["model"]),
            serial=str(data["serial"]),
            firmware=str(data["firmware"]),
            raw=str(data.get("raw", "")),
        )


@dataclass(frozen=True)
class LcrReading:
    """One 11-field OpenLCR measurement row."""

    t_s: float
    freq_hz: int
    state: str
    param: str
    value: float | None
    unit: str
    sec_param: str
    sec_value: float | None
    sec_unit: str
    z_ohm: float | None
    theta_deg: float | None

    @property
    def is_stable(self) -> bool:
        return self.state.lower() == "stable"

    @property
    def is_open(self) -> bool:
        return self.state.lower() == "open"

    def to_dict(self) -> dict[str, Any]:
        return {
            "t_s": self.t_s,
            "freq_hz": self.freq_hz,
            "state": self.state,
            "param": self.param,
            "value": self.value,
            "unit": self.unit,
            "sec_param": self.sec_param,
            "sec_value": self.sec_value,
            "sec_unit": self.sec_unit,
            "z_ohm": self.z_ohm,
            "theta_deg": self.theta_deg,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LcrReading:
        return cls(
            t_s=float(data["t_s"]),
            freq_hz=int(data["freq_hz"]),
            state=str(data["state"]),
            param=str(data["param"]),
            value=None if data.get("value") is None else float(data["value"]),
            unit=str(data["unit"]),
            sec_param=str(data["sec_param"]),
            sec_value=None if data.get("sec_value") is None else float(data["sec_value"]),
            sec_unit=str(data["sec_unit"]),
            z_ohm=None if data.get("z_ohm") is None else float(data["z_ohm"]),
            theta_deg=None if data.get("theta_deg") is None else float(data["theta_deg"]),
        )


@dataclass(frozen=True)
class LcrConfig:
    """Full configuration snapshot read from or restored to an OpenLCR meter."""

    freq_hz: int
    freq_auto: bool
    level_v: float
    level_auto: bool
    speed: str
    func: str
    sec: str
    circuit: str
    range_mode: str
    bias: bool
    bias_auto: bool
    bias_from: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "freq_hz": self.freq_hz,
            "freq_auto": self.freq_auto,
            "level_v": self.level_v,
            "level_auto": self.level_auto,
            "speed": self.speed,
            "func": self.func,
            "sec": self.sec,
            "circuit": self.circuit,
            "range_mode": self.range_mode,
            "bias": self.bias,
            "bias_auto": self.bias_auto,
            "bias_from": self.bias_from,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LcrConfig:
        return cls(
            freq_hz=int(data["freq_hz"]),
            freq_auto=bool(data["freq_auto"]),
            level_v=float(data["level_v"]),
            level_auto=bool(data["level_auto"]),
            speed=str(data["speed"]),
            func=str(data["func"]),
            sec=str(data["sec"]),
            circuit=str(data["circuit"]),
            range_mode=str(data["range_mode"]),
            bias=bool(data["bias"]),
            bias_auto=bool(data["bias_auto"]),
            bias_from=str(data["bias_from"]),
        )


def parse_syst_err(line: str) -> tuple[int, str]:
    """Parse a `SYST:ERR?` reply such as `'0,No error'` into `(code, message)`."""
    text = line.strip()
    if "," not in text:
        raise ProtocolError(f"malformed SYST:ERR? reply: {line!r}")
    code_str, msg = text.split(",", 1)
    try:
        code = int(code_str.strip())
    except ValueError as exc:
        raise ProtocolError(f"malformed SYST:ERR? error code: {line!r}") from exc
    return code, msg.strip()


def parse_err_response(line: str) -> tuple[int, str] | None:
    """Parse an inline `ERR <code>,<msg>` reply, or return `None` if not an ERR line."""
    text = line.strip()
    if not text.upper().startswith("ERR "):
        return None
    return parse_syst_err(text[4:])


def raise_if_err_reply(line: str) -> None:
    """Raise `OpenLcrError` if `line` is an inline `ERR <code>,<msg>` reply."""
    parsed = parse_err_response(line)
    if parsed is not None:
        code, msg = parsed
        raise OpenLcrError(code, msg)


def parse_idn(line: str) -> LcrIdentity:
    """Parse and validate an OpenLCR `*IDN?` response."""
    raw = line.strip()
    raise_if_err_reply(raw)
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ProtocolError(f"unexpected *IDN? format: {line!r}")
    vendor, model, serial, firmware = parts
    if vendor.upper() != "FNIRSI" or model.upper() != "LC1020E":
        raise ProtocolError(f"unrecognized LCR *IDN? device: {line!r}")
    if not firmware.lower().startswith("openlcr v"):
        raise ProtocolError(f"unrecognized OpenLCR firmware string in *IDN?: {line!r}")
    return LcrIdentity(
        vendor=vendor,
        model=model,
        serial=serial,
        firmware=firmware,
        raw=raw,
    )


def _parse_finite_float(token: str, field_name: str, raw_line: str) -> float:
    try:
        val = float(token.strip())
    except ValueError as exc:
        raise ProtocolError(f"invalid {field_name} in measurement row: {raw_line!r}") from exc
    if not math.isfinite(val):
        raise ProtocolError(f"non-finite {field_name} in measurement row: {raw_line!r}")
    return val


def _parse_optional_float(token: str, field_name: str, raw_line: str) -> float | None:
    if token.strip() == "--":                       # how v1.1.2 shows an ESR too small to measure
        return None
    try:
        val = float(token.strip())
    except ValueError as exc:
        raise ProtocolError(f"invalid {field_name} in measurement row: {raw_line!r}") from exc
    if not math.isfinite(val) or abs(val) >= INVALID_SENTINEL:
        return None
    return val


def parse_meas_row(line: str) -> LcrReading:
    """Parse an 11-field `MEAS?` / `MEAS:NEXT?` / `MEAS:STAB?` CSV row."""
    raw = line.strip()
    raise_if_err_reply(raw)
    if not raw:
        raise ProtocolError("empty measurement row")
    if raw == MEAS_HEADER:
        raise ProtocolError("expected measurement row, got CSV header")
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 11:
        raise ProtocolError(f"expected 11 CSV fields in measurement row, got {len(parts)}: {line!r}")

    t_s = _parse_finite_float(parts[0], "t_s", line)
    freq_val = _parse_finite_float(parts[1], "freq_hz", line)
    if freq_val <= 0 or freq_val != int(freq_val):
        raise ProtocolError(f"invalid freq_hz in measurement row: {line!r}")
    freq_hz = int(freq_val)

    state = parts[2]
    if not state:
        raise ProtocolError(f"missing state in measurement row: {line!r}")

    return LcrReading(
        t_s=t_s,
        freq_hz=freq_hz,
        state=state,
        param=parts[3],
        value=_parse_optional_float(parts[4], "value", line),
        unit=parts[5],
        sec_param=parts[6],
        sec_value=_parse_optional_float(parts[7], "sec_value", line),
        sec_unit=parts[8],
        z_ohm=_parse_optional_float(parts[9], "z_ohm", line),
        theta_deg=_parse_optional_float(parts[10], "theta_deg", line),
    )


def format_meas_row(reading: LcrReading) -> str:
    """Format an `LcrReading` into the 11-field OpenLCR wire CSV row."""
    def _fmt(v: float | None) -> str:
        return "9.91e+37" if v is None else f"{v:.5e}"

    return ",".join((
        f"{reading.t_s:.3f}",
        str(int(reading.freq_hz)),
        reading.state,
        reading.param,
        _fmt(reading.value),
        reading.unit,
        reading.sec_param,
        _fmt(reading.sec_value),
        reading.sec_unit,
        _fmt(reading.z_ohm),
        _fmt(reading.theta_deg),
    ))


def format_freq_arg(freq: int | float | str) -> str:
    """Format a frequency value for `FREQ <value>` (`100`, `120`, `1K`, `10K`, `100K`, `AUTO`).

    Positive integer Hz values are also accepted (e.g. `5500` -> `'5500'`).
    Strings with units such as `'1kHz'` are rejected with `ValueError`.
    """
    if isinstance(freq, bool):
        raise ValueError(f"invalid frequency: {freq!r}")
    if isinstance(freq, str):
        token = freq.strip().upper()
        if not token:
            raise ValueError("empty frequency argument")
        if token in _FREQ_STR_TOKENS:
            return _FREQ_STR_TOKENS[token]
        if token.isdigit() and int(token) > 0:
            hz = int(token)
            return _FREQ_TOKENS.get(hz, str(hz))
        raise ValueError(f"invalid OpenLCR frequency token {freq!r}; expected 100, 120, 1K, 10K, 100K, AUTO, or integer Hz")
    if isinstance(freq, (int, float)):
        if not math.isfinite(freq) or freq <= 0 or freq != int(freq):
            raise ValueError(f"invalid OpenLCR frequency {freq!r}; expected positive integer Hz")
        hz = int(freq)
        return _FREQ_TOKENS.get(hz, str(hz))
    raise ValueError(f"unsupported frequency type: {freq!r}")


def format_level_arg(level: float | int | str) -> str:
    """Format an AC test level argument for `LEV <value>` (`0.1`, `0.3`, `0.6`, or `AUTO`)."""
    if isinstance(level, bool):
        raise ValueError(f"invalid AC level: {level!r}")
    if isinstance(level, str):
        token = level.strip().upper()
        if token == "AUTO":
            return "AUTO"
        try:
            num = float(token)
        except ValueError as exc:
            raise ValueError(f"invalid AC level {level!r}; expected 0.1, 0.3, 0.6, or AUTO") from exc
    elif isinstance(level, (int, float)):
        num = float(level)
    else:
        raise ValueError(f"invalid AC level: {level!r}")
    for allowed in SUPPORTED_LEVELS:
        if math.isclose(num, allowed, rel_tol=0.0, abs_tol=1e-6):
            return f"{allowed:g}"
    raise ValueError(f"unsupported AC level {level!r}; choose from {SUPPORTED_LEVELS} or 'AUTO'")


def format_range_arg(range_mode: str) -> str:
    """Format a range argument (`AUTO`, `100`, `1K`, `10K`, `100K`). Rejects `'1000'`."""
    if not isinstance(range_mode, str):
        raise ValueError(f"range must be a string token, got {range_mode!r}")
    token = range_mode.strip().upper()
    if token not in SUPPORTED_RANGES:
        raise ValueError(f"unsupported range {range_mode!r}; choose from {SUPPORTED_RANGES}")
    return token


def format_bias_arg(bias: bool | int | str) -> str:
    """Format a bias argument (`0`, `1`, or `AUTO`)."""
    if isinstance(bias, bool):
        return "1" if bias else "0"
    if isinstance(bias, int):
        if bias in (0, 1):
            return str(bias)
        raise ValueError(f"invalid bias value {bias!r}; expected 0, 1, bool, or 'AUTO'")
    if isinstance(bias, str):
        token = bias.strip().upper()
        if token in ("0", "OFF", "FALSE"):
            return "0"
        if token in ("1", "ON", "TRUE"):
            return "1"
        if token == "AUTO":
            return "AUTO"
    raise ValueError(f"invalid bias value {bias!r}; expected 0, 1, bool, or 'AUTO'")


def parse_bmp_header(line: str) -> int:
    """Parse `##OLCR-BMP <bytes>##` and return the byte count."""
    text = line.strip()
    raise_if_err_reply(text)
    match = _BMP_HEADER_RE.match(text)
    if match is None:
        raise ProtocolError(f"expected BMP header '##OLCR-BMP <bytes>##', got {line!r}")
    nbytes = int(match.group(1))
    if nbytes <= 0 or nbytes > _MAX_BMP_BYTES:
        raise ProtocolError(f"invalid BMP byte count {nbytes} in header {line!r}")
    return nbytes


def parse_bmp_end(line: str) -> None:
    """Verify the trailing `##OLCR-BMP-END##` marker."""
    text = line.strip()
    if text != BMP_END:
        raise ProtocolError(f"expected BMP end marker {BMP_END!r}, got {line!r}")


def parse_log_rows(lines: Sequence[str]) -> list[LcrReading]:
    """Parse inner lines from a `LOG?` framed block into `LcrReading` objects."""
    rows: list[LcrReading] = []
    for raw in lines:
        line = raw.strip()
        if not line or line == MEAS_HEADER:
            continue
        rows.append(parse_meas_row(line))
    return rows


def parse_match_rows(lines: Sequence[str]) -> list[dict[str, Any]]:
    """Parse inner lines from a `MATCH:LIST?` framed block into dictionaries."""
    rows: list[dict[str, Any]] = []
    for raw in lines:
        line = raw.strip()
        if not line or line == MATCH_HEADER:
            continue
        raise_if_err_reply(line)
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 4:
            raise ProtocolError(f"expected 4 fields in MATCH:LIST? row, got {len(parts)}: {raw!r}")
        try:
            part_num = int(parts[0])
        except ValueError as exc:
            raise ProtocolError(f"invalid part number in MATCH:LIST? row: {raw!r}") from exc
        rows.append({
            "part": part_num,
            "value": _parse_optional_float(parts[1], "value", raw),
            "unit": parts[2],
            "set": parts[3],
        })
    return rows


def parse_hist_rows(lines: Sequence[str]) -> list[dict[str, Any]]:
    """Parse inner lines from a `HIST?` framed block into dictionaries."""
    rows: list[dict[str, Any]] = []
    for raw in lines:
        line = raw.strip()
        if not line or line == HIST_HEADER:
            continue
        raise_if_err_reply(line)
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 8:
            raise ProtocolError(f"expected 8 fields in HIST? row, got {len(parts)}: {raw!r}")
        ago_s = _parse_finite_float(parts[0], "ago_s", raw)
        freq_val = _parse_finite_float(parts[2], "freq_hz", raw)
        if freq_val <= 0 or freq_val != int(freq_val):
            raise ProtocolError(f"invalid freq_hz in HIST? row: {raw!r}")
        try:
            after_off = int(parts[7])
        except ValueError as exc:
            raise ProtocolError(f"invalid after_off in HIST? row: {raw!r}") from exc
        rows.append({
            "ago_s": ago_s,
            "kind": parts[1],
            "freq_hz": int(freq_val),
            "mean": _parse_optional_float(parts[3], "mean", raw),
            "min": _parse_optional_float(parts[4], "min", raw),
            "max": _parse_optional_float(parts[5], "max", raw),
            "unit": parts[6],
            "after_off": after_off,
        })
    return rows
