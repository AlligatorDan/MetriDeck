"""Automated frequency sweep and component batch logging workflows for OpenLCR."""
from __future__ import annotations

import contextlib
import math
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ...errors import ScopeTimeout
from ...units import parse_unit
from .driver import OpenLCR
from .protocol import SUPPORTED_FREQUENCIES, LcrIdentity, LcrReading

_SWEEP_CSV_HEADER = [
    "freq_hz",
    "state",
    "param",
    "value",
    "unit",
    "sec_param",
    "sec_value",
    "sec_unit",
    "z_ohm",
    "theta_deg",
]

_BATCH_CSV_HEADER = [
    "part_number",
    "label",
    "timestamp",
    "state",
    "param",
    "value",
    "unit",
    "sec_param",
    "sec_value",
    "sec_unit",
    "z_ohm",
    "theta_deg",
    "verdict",
    "reason",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _opt_float(val: Any) -> float | None:
    return None if val is None else float(val)


@dataclass(frozen=True)
class SweepPoint:
    """One frequency point captured during an OpenLCR frequency sweep."""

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

    @classmethod
    def from_reading(cls, reading: LcrReading) -> SweepPoint:
        return cls(
            freq_hz=reading.freq_hz,
            state=reading.state,
            param=reading.param,
            value=reading.value,
            unit=reading.unit,
            sec_param=reading.sec_param,
            sec_value=reading.sec_value,
            sec_unit=reading.sec_unit,
            z_ohm=reading.z_ohm,
            theta_deg=reading.theta_deg,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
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
    def from_dict(cls, data: Mapping[str, Any]) -> SweepPoint:
        return cls(
            freq_hz=int(data["freq_hz"]),
            state=str(data["state"]),
            param=str(data["param"]),
            value=_opt_float(data.get("value")),
            unit=str(data["unit"]),
            sec_param=str(data["sec_param"]),
            sec_value=_opt_float(data.get("sec_value")),
            sec_unit=str(data["sec_unit"]),
            z_ohm=_opt_float(data.get("z_ohm")),
            theta_deg=_opt_float(data.get("theta_deg")),
        )


def _cell(value: Any) -> Any:
    """Of a CSV: a text that a spreadsheet would take for a formula gets an apostrophe before it."""
    return "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


@dataclass(frozen=True)
class SweepResult:
    """Completed multi-frequency OpenLCR sweep with metadata and serialization helpers."""

    identity: LcrIdentity
    started: str
    func: str
    sec: str
    circuit: str
    level_v: float
    speed: str
    bias: bool
    points: tuple[SweepPoint, ...]
    name: str = "LCR sweep"
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "started": self.started,
            "func": self.func,
            "sec": self.sec,
            "circuit": self.circuit,
            "level_v": self.level_v,
            "speed": self.speed,
            "bias": self.bias,
            "points": [p.to_dict() for p in self.points],
            "name": self.name,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SweepResult:
        raw_ident = data["identity"]
        identity = (
            raw_ident
            if isinstance(raw_ident, LcrIdentity)
            else LcrIdentity.from_dict(raw_ident)
        )
        return cls(
            identity=identity,
            started=str(data["started"]),
            func=str(data["func"]),
            sec=str(data["sec"]),
            circuit=str(data["circuit"]),
            level_v=float(data["level_v"]),
            speed=str(data["speed"]),
            bias=bool(data["bias"]),
            points=tuple(SweepPoint.from_dict(p) for p in data["points"]),
            name=str(data.get("name", "LCR sweep")),
            notes=str(data.get("notes", "")),
        )

    def to_csv_rows(self) -> list[list[Any]]:
        rows: list[list[Any]] = [list(_SWEEP_CSV_HEADER)]
        for p in self.points:
            rows.append([_cell(v) for v in (
                p.freq_hz,
                p.state,
                p.param,
                p.value,
                p.unit,
                p.sec_param,
                p.sec_value,
                p.sec_unit,
                p.z_ohm,
                p.theta_deg,
            )])
        return rows


def run_sweep(
    lcr: OpenLCR,
    freqs: Iterable[int | str] = SUPPORTED_FREQUENCIES,
    *,
    func: str = "AUTO",
    sec: str = "ESR",
    circuit: str = "SER",
    level: float | str | None = None,
    speed: str = "MED",
    bias: bool | int | str | None = None,
    settle_ms: int = 5000,
    preserve: bool = True,
    name: str = "LCR sweep",
    notes: str = "",
    on_point: Callable[[SweepPoint], None] | None = None,
) -> SweepResult:
    """Measure a component across `freqs` and return a `SweepResult`."""
    freq_list = list(freqs)
    if not freq_list:
        raise ValueError("freqs cannot be empty")

    ctx = lcr.preserved() if preserve else contextlib.nullcontext(lcr)
    with ctx:
        lcr.set_func(func)
        lcr.set_sec(sec)
        lcr.set_circuit(circuit)
        lcr.set_speed(speed)
        if bias is not None:
            lcr.set_bias(bias)
        if level is not None:
            lcr.set_level(level)

        cfg = lcr.config()
        started = _utc_now_iso()
        points: list[SweepPoint] = []
        for freq in freq_list:
            lcr.set_freq(freq)
            reading = lcr.measure_stable(timeout_ms=settle_ms)
            point = SweepPoint.from_reading(reading)
            points.append(point)
            if on_point is not None:
                on_point(point)

        return SweepResult(
            identity=lcr.identity,
            started=started,
            func=cfg.func,
            sec=cfg.sec,
            circuit=cfg.circuit,
            level_v=cfg.level_v,
            speed=cfg.speed,
            bias=cfg.bias,
            points=tuple(points),
            name=name,
            notes=notes,
        )


def meter_unit(unit: str) -> tuple[str, float]:
    """The meter answers in F, H and Ohm: "uF" is ("F", 1e-6)."""
    known = parse_unit(unit, typed=True)
    if known is None or known[0] not in ("F", "H", "Ω", "°", "deg"):
        raise ValueError(f"{unit!r} is not a unit of this meter (F, H, Ohm, deg; with p, n, u, m, k or M before it)")
    base, scale = known
    return {"Ω": "Ohm", "°": "deg"}.get(base, base), scale


def main_quantity(points: Iterable[SweepPoint], *, secondary: bool = False) -> tuple[str, str]:
    """(parameter, unit) of most points that have a value. With AUTO a sweep can go from C to L: farads and henries
    belong neither in one column without their units nor in one curve."""
    found = Counter((p.sec_param, p.sec_unit) if secondary else (p.param, p.unit) for p in points
                    if (p.sec_value if secondary else p.value) is not None)
    return found.most_common(1)[0][0] if found else ("", "")


@dataclass(frozen=True)
class BatchSpec:
    """Tolerance specification for pass/fail screening in `BatchSession`.

    `tol_pct` specifies a symmetric percentage tolerance around `nominal`.
    `tol_low` and `tol_high` specify explicit absolute lower/upper limits in `unit`.
    """

    nominal: float
    unit: str
    param: str = "AUTO"
    tol_pct: float | None = None
    tol_low: float | None = None
    tol_high: float | None = None
    sec_param: str | None = None
    sec_max: float | None = None
    sec_min: float | None = None
    freq_hz: int | None = None

    def _pct_bounds(self) -> tuple[float, float]:
        assert self.tol_pct is not None
        if self.tol_pct < 0:
            raise ValueError(f"tol_pct must be non-negative, got {self.tol_pct!r}")
        delta = abs(float(self.nominal)) * (float(self.tol_pct) / 100.0)
        return float(self.nominal) - delta, float(self.nominal) + delta

    def bounds(self) -> tuple[float, float]:
        """Return `(low, high)` acceptance bounds for the primary quantity. Raises `ValueError` if a value of the
        spec is not a finite number: compared with one, every part passes."""
        for name in ("nominal", "tol_pct", "tol_low", "tol_high", "sec_max", "sec_min"):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} has to be a finite number, not {value} (leave it out for no limit)")
        if self.tol_low is None and self.tol_high is None and self.tol_pct is None:
            raise ValueError("BatchSpec requires tol_pct or tol_low/tol_high")

        if self.tol_pct is not None:
            pct_low, pct_high = self._pct_bounds()
            low = float(self.tol_low) if self.tol_low is not None else pct_low
            high = float(self.tol_high) if self.tol_high is not None else pct_high
            if not (math.isfinite(low) and math.isfinite(high)):
                raise ValueError(f"the limits of {self.tol_pct:g} % around {self.nominal:g} are not finite numbers")
        else:
            low = float(self.tol_low) if self.tol_low is not None else -math.inf
            high = float(self.tol_high) if self.tol_high is not None else math.inf

        if low > high:
            raise ValueError(f"invalid BatchSpec bounds: low ({low}) > high ({high})")
        return low, high

    def evaluate(self, reading: LcrReading) -> tuple[str, str]:
        """Evaluate `reading` against this spec, returning `('PASS'|'FAIL'|'OPEN', reason)`."""
        low, high = self.bounds()
        if reading.is_open:
            return "OPEN", "open fixture"
        if reading.value is None:
            return "FAIL", "no valid primary reading"
        if not reading.is_stable:                           # settling, overload, short, held: that is no verdict
            return "FAIL", f"the reading is not stable (the meter says {reading.state!r}): measure again"

        expected_param = self.param.strip().upper()
        if expected_param != "AUTO" and reading.param.strip().upper() != expected_param:
            return "FAIL", f"parameter mismatch: expected {expected_param}, got {reading.param}"

        if self.unit and reading.unit and reading.unit.strip().lower() != self.unit.strip().lower():
            return "FAIL", f"unit mismatch: expected {self.unit}, got {reading.unit}"

        if self.freq_hz is not None and reading.freq_hz != self.freq_hz:
            return "FAIL", f"frequency mismatch: expected {self.freq_hz} Hz, got {reading.freq_hz} Hz"

        if reading.value < low or reading.value > high:
            return "FAIL", f"{reading.param}={reading.value:g} {reading.unit} outside [{low:g}, {high:g}]"

        if self.sec_max is not None or self.sec_min is not None:
            if self.sec_param is not None and self.sec_param.strip().upper() != "AUTO":
                if reading.sec_param.strip().upper() != self.sec_param.strip().upper():
                    return (
                        "FAIL",
                        f"secondary parameter mismatch: expected {self.sec_param}, got {reading.sec_param}",
                    )
            if reading.sec_value is None:
                return "FAIL", "no valid secondary reading"
            if self.sec_max is not None and reading.sec_value > self.sec_max:
                return "FAIL", f"{reading.sec_param}={reading.sec_value:g} {reading.sec_unit} > max {self.sec_max:g}"
            if self.sec_min is not None and reading.sec_value < self.sec_min:
                return "FAIL", f"{reading.sec_param}={reading.sec_value:g} {reading.sec_unit} < min {self.sec_min:g}"

        return "PASS", "within spec"

    def to_dict(self) -> dict[str, Any]:
        return {
            "nominal": self.nominal,
            "unit": self.unit,
            "param": self.param,
            "tol_pct": self.tol_pct,
            "tol_low": self.tol_low,
            "tol_high": self.tol_high,
            "sec_param": self.sec_param,
            "sec_max": self.sec_max,
            "sec_min": self.sec_min,
            "freq_hz": self.freq_hz,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchSpec:
        return cls(
            nominal=float(data["nominal"]),
            unit=str(data["unit"]),
            param=str(data.get("param", "AUTO")),
            tol_pct=_opt_float(data.get("tol_pct")),
            tol_low=_opt_float(data.get("tol_low")),
            tol_high=_opt_float(data.get("tol_high")),
            sec_param=None if data.get("sec_param") is None else str(data["sec_param"]),
            sec_max=_opt_float(data.get("sec_max")),
            sec_min=_opt_float(data.get("sec_min")),
            freq_hz=None if data.get("freq_hz") is None else int(data["freq_hz"]),
        )


@dataclass(frozen=True)
class BatchRow:
    """One evaluated component record inside a `BatchResult`."""

    part_number: int
    label: str
    timestamp: str
    state: str
    param: str
    value: float | None
    unit: str
    sec_param: str
    sec_value: float | None
    sec_unit: str
    z_ohm: float | None
    theta_deg: float | None
    verdict: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "part_number": self.part_number,
            "label": self.label,
            "timestamp": self.timestamp,
            "state": self.state,
            "param": self.param,
            "value": self.value,
            "unit": self.unit,
            "sec_param": self.sec_param,
            "sec_value": self.sec_value,
            "sec_unit": self.sec_unit,
            "z_ohm": self.z_ohm,
            "theta_deg": self.theta_deg,
            "verdict": self.verdict,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchRow:
        return cls(
            part_number=int(data["part_number"]),
            label=str(data["label"]),
            timestamp=str(data["timestamp"]),
            state=str(data["state"]),
            param=str(data["param"]),
            value=_opt_float(data.get("value")),
            unit=str(data["unit"]),
            sec_param=str(data["sec_param"]),
            sec_value=_opt_float(data.get("sec_value")),
            sec_unit=str(data["sec_unit"]),
            z_ohm=_opt_float(data.get("z_ohm")),
            theta_deg=_opt_float(data.get("theta_deg")),
            verdict=str(data["verdict"]),
            reason=str(data["reason"]),
        )


@dataclass(frozen=True)
class BatchResult:
    """Completed component batch log with pass/fail/open counts and CSV/dict export."""

    identity: LcrIdentity
    started: str
    spec: BatchSpec
    rows: tuple[BatchRow, ...]
    name: str = "LCR batch"
    notes: str = ""

    @property
    def pass_count(self) -> int:
        return sum(1 for r in self.rows if r.verdict == "PASS")

    @property
    def fail_count(self) -> int:
        return sum(1 for r in self.rows if r.verdict == "FAIL")

    @property
    def open_count(self) -> int:
        return sum(1 for r in self.rows if r.verdict == "OPEN")

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "started": self.started,
            "spec": self.spec.to_dict(),
            "rows": [r.to_dict() for r in self.rows],
            "name": self.name,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatchResult:
        raw_ident = data["identity"]
        identity = (
            raw_ident
            if isinstance(raw_ident, LcrIdentity)
            else LcrIdentity.from_dict(raw_ident)
        )
        raw_spec = data["spec"]
        spec = raw_spec if isinstance(raw_spec, BatchSpec) else BatchSpec.from_dict(raw_spec)
        return cls(
            identity=identity,
            started=str(data["started"]),
            spec=spec,
            rows=tuple(BatchRow.from_dict(r) for r in data["rows"]),
            name=str(data.get("name", "LCR batch")),
            notes=str(data.get("notes", "")),
        )

    def to_csv_rows(self) -> list[list[Any]]:
        rows: list[list[Any]] = [list(_BATCH_CSV_HEADER)]
        for r in self.rows:
            rows.append([_cell(v) for v in (
                r.part_number,
                r.label,
                r.timestamp,
                r.state,
                r.param,
                r.value,
                r.unit,
                r.sec_param,
                r.sec_value,
                r.sec_unit,
                r.z_ohm,
                r.theta_deg,
                r.verdict,
                r.reason,
            )])
        return rows


class BatchSession:
    """Stateful component-batch capture session (manual or stabilization-triggered)."""

    def __init__(
        self,
        lcr: OpenLCR,
        spec: BatchSpec,
        *,
        name: str = "LCR batch",
        notes: str = "",
        wait_stable_ms: int = 5000,
    ):
        spec.bounds()                   # before the first part is measured, not after
        self._lcr = lcr
        self._spec = spec
        self._name = name
        self._notes = notes
        self._wait_stable_ms = int(wait_stable_ms)
        self._started = _utc_now_iso()
        self._rows: list[BatchRow] = []
        self._has_captured = False

    @property
    def spec(self) -> BatchSpec:
        return self._spec

    @property
    def rows(self) -> tuple[BatchRow, ...]:
        return tuple(self._rows)

    def go_on_with(self, lcr: OpenLCR) -> None:
        """Go on through a new connection to the same meter."""
        if lcr is self._lcr:
            return
        if self._rows and lcr.identity != self._lcr.identity:
            raise ValueError("this is not the meter that the batch was started with: save the batch and start a new one")
        self._lcr = lcr

    def _append_reading(self, reading: LcrReading, label: str | None) -> BatchRow:
        part_number = len(self._rows) + 1
        verdict, reason = self._spec.evaluate(reading)
        row = BatchRow(
            part_number=part_number,
            label=label if label is not None else f"Part #{part_number}",
            timestamp=_utc_now_iso(),
            state=reading.state,
            param=reading.param,
            value=reading.value,
            unit=reading.unit,
            sec_param=reading.sec_param,
            sec_value=reading.sec_value,
            sec_unit=reading.sec_unit,
            z_ohm=reading.z_ohm,
            theta_deg=reading.theta_deg,
            verdict=verdict,
            reason=reason,
        )
        self._rows.append(row)
        if not reading.is_open:
            self._has_captured = True
        return row

    def record_manual(self, label: str | None = None) -> BatchRow:
        """Capture one reading on demand and append an evaluated `BatchRow`."""
        if self._wait_stable_ms > 0:
            reading = self._lcr.measure_stable(timeout_ms=self._wait_stable_ms)
        else:
            reading = self._lcr.measure()
        return self._append_reading(reading, label)

    def wait_next_part(
        self,
        timeout_s: float = 30.0,
        poll_s: float = 0.1,
        require_open_between: bool = True,
        label: str | None = None,
    ) -> BatchRow:
        """Wait for an inserted part to stabilize and record it as `Part #N`.

        When `require_open_between=True` and at least one part has already been captured,
        waits for the fixture to read `open` before waiting for the next `stable` reading.
        """
        deadline = time.monotonic() + float(timeout_s)

        if require_open_between and self._has_captured:
            while True:
                reading = self._lcr.measure()
                if reading.is_open:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ScopeTimeout("timed out waiting for open fixture between parts")
                if poll_s > 0:
                    time.sleep(min(poll_s, remaining))

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScopeTimeout("timed out waiting for next stabilized part")
            step_ms = max(100, min(self._wait_stable_ms, int(remaining * 1000)))
            reading = self._lcr.measure_stable(timeout_ms=step_ms)
            if reading.is_stable:
                return self._append_reading(reading, label)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScopeTimeout("timed out waiting for next stabilized part")
            if poll_s > 0:
                time.sleep(min(poll_s, remaining))

    def result(self) -> BatchResult:
        """Return an immutable `BatchResult` snapshot of all recorded rows."""
        return BatchResult(
            identity=self._lcr.identity,
            started=self._started,
            spec=self._spec,
            rows=tuple(self._rows),
            name=self._name,
            notes=self._notes,
        )
