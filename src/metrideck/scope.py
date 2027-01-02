"""High-level Scope API."""
from __future__ import annotations

import logging
import math
import socket
import threading
import time
import functools
import weakref
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Callable, Iterator, Literal

import numpy as np

from . import hardware as hw
from .arb import arb_block, arb_codes
from .features import (ACQ_COUNTS, ACQ_TYPES, AM_DEPTH_RANGE, BURST_RANGE, BURST_TYPES, FEATURES, FM_DEV_RANGE,
                       LEVEL_SOURCE,
                       MOD_FREQ_RANGE, MOD_KINDS, MOD_WAVES)
from .parsing import _close, _fmt, _friendly, _parse_source, _source_token, _to_bool, _to_float
from .scpi import canon
from .errors import (CheckFailed, DsoError, InvalidMeasurement, NoTrigger, Preempted, ProtocolError, ScopeBusy,
                     ServiceGone, SettingMismatch)
from .mask import CLIPPED as _CLIPPED, MaskResult, compare, load_reference
from .names import program_name
from .transport import Transport, VisaTransport
from .triggers import TriggerModes
from .units import NOT_A_NUMBER, format_eng
from .waveform import Capture, build_capture, drain_transfer, parse_header, read_transfer
from .analysis import UnusableSignal

log = logging.getLogger("metrideck")

WRITE_RETRIES = 3

# friendly name -> Trace method, for measure(..., computed=True)
COMPUTED_ITEMS: dict[str, str] = {
    "vmax": "vmax", "vmin": "vmin", "vpp": "vpp", "vavg": "mean", "vrms": "rms",
    "period": "period", "freq": "freq", "duty": "duty", "rise": "rise_time",
}


SAMPLE_ITEMS = {**COMPUTED_ITEMS, "fall": "fall_time"}      # what `sample_item` can compute


_VOLTAGE_ITEMS = frozenset({"vmax", "vmin", "vpp", "vtop", "vbase", "vamp", "vavg", "vmid", "vrms",
                            "overshoot", "preshoot"})


def _frame_mismatch(meta, enabled: dict[int, bool], scales: dict[int, float], total: int | None = None,
                    points: int | None = None, expected_srates: tuple[float, ...] | None = None) -> str:
    """Describe how a frame's metadata disagrees with the scope's settings ('' = consistent)."""
    if total is not None and points is not None:
        want = points * sum(enabled.values())
        if total != want:
            return f"frame has {total} samples, expected {want} ({points} per channel)"
    for ch, on in enabled.items():
        if meta.enabled[ch - 1] != on:
            return f"CH{ch} {'on' if on else 'off'} but frame says otherwise"
        if on and not math.isclose(meta.vdiv[ch - 1], scales[ch], rel_tol=0.01):
            return f"CH{ch} is {scales[ch]:g} V/div but frame is {meta.vdiv[ch - 1]:g} V/div"
    if expected_srates is not None and not any(math.isclose(meta.srate, r, rel_tol=0.02) for r in expected_srates):
        # the frame's own rate against the one the current timebase gives: a timebase-only change leaves
        # V/div untouched, so without this a frame from the old timebase passes as fresh
        return (f"frame is {meta.srate:.4g} Sa/s but the timebase gives "
                f"{expected_srates[0]:.4g} Sa/s")
    return ""


def sample_item(trace, item: str) -> tuple[float | None, str]:
    """An item of `SAMPLE_ITEMS` computed from the samples of a trace, or None and why there is none."""
    if trace.clipped and item in _VOLTAGE_ITEMS:
        return None, _CLIPPED
    value = getattr(trace, SAMPLE_ITEMS[item])()
    if value is None:
        return None, "no edges in captured waveform"
    return (float(value), "") if math.isfinite(value) else (None, "no valid samples in captured waveform")


@dataclass(frozen=True)
class CheckResult:
    channel: int
    item: str
    value: float
    low: float
    high: float
    passed: bool = True


@dataclass(frozen=True)
class Identity:
    vendor: str
    model: str
    serial: str
    firmware: str


def _legal_list(values) -> str:
    return ", ".join(f"{v:g}" for v in values)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _hold_for(obj):
    """The transport's hold() for a Scope (or a group of one), or a no-op for direct transports."""
    scope = obj if isinstance(obj, Scope) else obj._scope
    hold = getattr(scope.transport, "hold", None)
    return hold() if hold is not None else nullcontext()


def _held(fn):
    """Run a multi-step job inside transport.hold() when the transport is a scope-service client.

    The hold spans the whole call; for a context manager (Scope.preserved, applied above @contextmanager) it
    spans the whole `with` block, released after its teardown, also on exceptions.
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with _hold_for(self):
            return fn(self, *args, **kwargs)
    return wrapper


def _held_cm(fn):
    """_held for a @contextmanager-decorated method: the hold covers setup, the block and teardown."""
    @contextmanager
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with _hold_for(self):
            with fn(self, *args, **kwargs) as value:
                yield value
    return wrapper


class _Group:
    def __init__(self, scope: "Scope"):
        self._scope = scope

    def _q(self, cmd: str) -> str:
        return self._scope.transport.query(cmd)

    def _apply(self, cmd: str, value, parse: Callable[[str], object], name: str, send: str | None = None,
               *, key: str | None = None):
        return self._scope._apply(cmd, value, parse, name, send=send, key=key)


class Channel(_Group):
    def __init__(self, scope: "Scope", n: int):
        super().__init__(scope)
        self.n = n
        self._p = f":CHANnel{n}"

    # -- enabled --
    @property
    def enabled(self) -> bool:
        return _to_bool(self._q(f"{self._p}:DISPlay?"))

    @enabled.setter
    def enabled(self, on: bool) -> None:
        self._apply(f"{self._p}:DISPlay", bool(on), _to_bool, f"CH{self.n} enabled")

    # -- probe --
    @property
    def probe(self) -> float:
        return _to_float(self._q(f"{self._p}:PROBe?"))

    @probe.setter
    def probe(self, ratio: float) -> None:
        self.set(probe=ratio)

    # -- scale --
    @property
    def scale(self) -> float:
        return _to_float(self._q(f"{self._p}:SCALe?"))

    @scale.setter
    def scale(self, vdiv: float) -> None:
        self.set(scale=vdiv)

    # -- offset --
    @property
    def offset(self) -> float:
        return _to_float(self._q(f"{self._p}:OFFSet?"))

    @offset.setter
    def offset(self, volts: float) -> None:
        self.set(offset=volts)

    # -- coupling --
    @property
    def coupling(self) -> str:
        return self._q(f"{self._p}:COUPling?").strip().upper()

    @coupling.setter
    def coupling(self, mode: str) -> None:
        self.set(coupling=mode)

    @_held
    def set(self, *, enabled: bool | None = None, probe: float | None = None, scale: float | None = None,
            offset: float | None = None, coupling: str | None = None, bwlimit: bool | None = None,
            invert: bool | None = None) -> dict:
        """Validate everything first, then apply in a safe order. Returns the values the scope kept.

        bwlimit: 20 MHz bandwidth limit. invert: the scope inverts the channel, and captures come back inverted.
        """
        name = f"CH{self.n}"
        if probe is not None and _match(float(probe), hw.PROBES) is None:
            raise ValueError(f"{name} probe must be one of {_legal_list(hw.PROBES)}, got {probe:g}")
        eff_probe = float(probe) if probe is not None else (self.probe if scale is not None else 1.0)
        if scale is not None:
            legal = [v * eff_probe for v in hw.CH_SCALES_1X]
            if not legal[0] * 0.999 <= float(scale) <= legal[-1] * 1.001:
                raise ValueError(f"{name} scale {scale:g} V/div out of range "
                                 f"{legal[0]:g}..{legal[-1]:g} (probe {eff_probe:g}x)")
            if _match(float(scale), legal) is None:
                raise ValueError(f"{name} scale must be a 1-2-5 step (e.g. 0.5, 1, 2, 5), got {scale:g}")
        if offset is not None:
            lo, hi = hw.RANGES["ch_offset"]
            if not lo <= float(offset) <= hi:
                raise ValueError(f"{name} offset {offset:g} V out of range {lo:g}..{hi:g}")
        if coupling is not None and coupling.upper() not in hw.COUPLINGS:
            raise ValueError(f"{name} coupling must be one of {', '.join(hw.COUPLINGS)}, got {coupling!r}")
        out: dict = {}
        if enabled is not None:
            out["enabled"] = self._apply(f"{self._p}:DISPlay", bool(enabled), _to_bool, f"{name} enabled")
        if probe is not None:
            out["probe"] = self._apply(f"{self._p}:PROBe", float(probe), _to_float, f"{name} probe")
        if scale is not None:
            out["scale"] = self._apply(f"{self._p}:SCALe", float(scale), _to_float, f"{name} scale")
        if offset is not None:
            out["offset"] = self._apply(f"{self._p}:OFFSet", float(offset), _to_float, f"{name} offset")
        if coupling is not None:
            out["coupling"] = self._apply(f"{self._p}:COUPling", coupling.upper(), lambda r: r.strip().upper(),
                                          f"{name} coupling")
        if bwlimit is not None:
            out["bwlimit"] = self._apply(f"{self._p}:BWLimit", bool(bwlimit), _to_bool, f"{name} bandwidth limit")
        if invert is not None:
            out["invert"] = self._apply(f"{self._p}:INVert", bool(invert), _to_bool, f"{name} invert")
        return out

    @property
    def bwlimit(self) -> bool:
        return _to_bool(self._q(f"{self._p}:BWLimit?"))

    @bwlimit.setter
    def bwlimit(self, on: bool) -> None:
        self.set(bwlimit=on)

    @property
    def invert(self) -> bool:
        return _to_bool(self._q(f"{self._p}:INVert?"))

    @invert.setter
    def invert(self, on: bool) -> None:
        self.set(invert=on)

    def get(self) -> dict:
        return {"enabled": self.enabled, "scale": self.scale, "offset": self.offset,
                "coupling": self.coupling, "probe": self.probe, "bwlimit": self.bwlimit, "invert": self.invert}


class Acquire(_Group):
    """Acquisition type (normal | average | peak) and number of averages.

    HRESolution is not offered: firmware 3.0.0 ignores it. Averaging didn't measurably reduce the noise in
    the data sent over USB (docs/hardware-notes.md section 11).
    """

    @property
    def type(self) -> str:
        return _friendly(ACQ_TYPES)(self._q(":ACQuire:TYPE?"))

    @property
    def count(self) -> int:
        return int(_to_float(self._q(":ACQuire:COUNt?")))

    @property
    def depth(self) -> int:
        """The acquisition memory depth in points per channel - a read of `:ACQuire:POINts?`.

        Read-only here: `Scope.capture()` is what chooses the depth, and it checks the unit accepted
        the change, so there is no plain setter to offer."""
        return self._scope._depth()

    def set(self, *, type: str | None = None, count: int | None = None) -> dict:
        if type is not None:
            t = str(type).lower()
            if t in ("hresolution", "hres", "high_resolution"):
                raise ValueError("acquisition type hresolution is ignored by the DSO2D15 firmware")
            if t not in ACQ_TYPES:
                raise ValueError(f"acquisition type must be one of {', '.join(ACQ_TYPES)}, got {type!r}")
        if count is not None and (isinstance(count, bool) or count not in ACQ_COUNTS
                                  or count != int(count)):
            raise ValueError(f"averages must be one of {', '.join(map(str, ACQ_COUNTS))}, got {count!r}")
        out: dict = {}
        if count is not None:
            out["count"] = self._apply(":ACQuire:COUNt", int(count), lambda r: int(_to_float(r)), "averages")
        if type is not None:
            out["type"] = self._apply(":ACQuire:TYPE", str(type).lower(), _friendly(ACQ_TYPES), "acquisition type",
                                      send=ACQ_TYPES[str(type).lower()])
        return {k: out[k] for k in ("type", "count") if k in out}

    def get(self) -> dict:
        return {"type": self.type, "count": self.count}


def _match(value: float, legal) -> float | None:
    for v in legal:
        if math.isclose(value, v, rel_tol=1e-6):
            return v
    return None


class Timebase(_Group):
    @property
    def scale(self) -> float:
        return _to_float(self._q(":TIMebase:SCALe?"))

    @scale.setter
    def scale(self, sec_per_div: float) -> None:
        self.set(scale=sec_per_div)

    @property
    def position(self) -> float:
        return _to_float(self._q(":TIMebase:POSition?"))

    @position.setter
    def position(self, seconds: float) -> None:
        self.set(position=seconds)

    @property
    def srate(self) -> float:
        """Sample rate of a screen capture: 4000 points over 16 divisions, capped at 1 GSa/s.

        (:ACQuire:SRATe? is stale on firmware 3.0.0; captures carry the true rate in their metadata, which
        stays authoritative.) With two channels on the unit caps at 500 MSa/s: use sample_rate(channels)
        when the channel count is known.
        """
        return self.sample_rate(1)

    def sample_rate(self, channels: int = 1) -> float:
        """Sample rate of a 4k capture for `channels` enabled channels: points / (16 x timebase), capped at
        1 GSa/s (one channel) or 500 MSa/s (two)."""
        return hw.capped_srate(hw.POINTS_PER_CHANNEL, self.scale, channels)

    @_held
    def set(self, *, scale: float | None = None, position: float | None = None) -> dict:
        if scale is not None and _match(float(scale), hw.TIMEBASES) is None:
            raise ValueError(f"timebase must be a 1-2-5 step between {hw.TIMEBASES[0]:g} and "
                             f"{hw.TIMEBASES[-1]:g} s/div, got {scale:g}")
        out: dict = {}
        if scale is not None:
            out["scale"] = self._apply(":TIMebase:SCALe", float(scale), _to_float, "timebase scale")
        if position is not None:
            out["position"] = self._apply(":TIMebase:POSition", float(position), _to_float, "timebase position")
        return out

    def get(self) -> dict:
        return {"scale": self.scale, "position": self.position, "srate": self.srate}


class Trigger(TriggerModes, _Group):
    @property
    def source(self) -> int:
        return _parse_source(self._q(":TRIGger:EDGe:SOURce?"))

    @source.setter
    def source(self, ch: int) -> None:
        self.edge(source=ch)

    @property
    def level(self) -> float:
        return _to_float(self._q(":TRIGger:EDGe:LEVel?"))

    @level.setter
    def level(self, volts: float) -> None:
        self.edge(level=volts)

    @property
    def slope(self) -> str:
        return _friendly(hw.SLOPES)(self._q(":TRIGger:EDGe:SLOPe?"))

    @slope.setter
    def slope(self, s: str) -> None:
        self.edge(slope=s)

    @_held
    def edge(self, source: int | None = None, level: float | None = None, slope: str | None = None) -> dict:
        if source is not None:
            _source_token(source)
        if level is not None:
            lo, hi = hw.RANGES["trigger_level"]
            if not lo <= float(level) <= hi:
                raise ValueError(f"trigger level {level:g} V out of range {lo:g}..{hi:g}")
        if slope is not None and slope.lower() not in hw.SLOPES:
            raise ValueError(f"trigger slope must be one of {', '.join(hw.SLOPES)}, got {slope!r}")
        out: dict = {}
        if source is not None:
            out["source"] = self._apply(":TRIGger:EDGe:SOURce", source, _parse_source, "trigger source",
                                        send=_source_token(source))
        if level is not None:
            out["level"] = self._apply(":TRIGger:EDGe:LEVel", float(level), _to_float, "trigger level")
        if slope is not None:
            out["slope"] = self._apply(":TRIGger:EDGe:SLOPe", slope.lower(), _friendly(hw.SLOPES), "trigger slope",
                                       send=hw.SLOPES[slope.lower()])
        out["mode"] = self._set_mode("edge")   # otherwise a UART/pulse/... trigger from earlier stays active
        return out

    @property
    def sweep(self) -> str:
        return _friendly(hw.SWEEPS)(self._q(":TRIGger:SWEep?"))

    @sweep.setter
    def sweep(self, mode: str) -> None:
        m = mode.lower()
        if m not in hw.SWEEPS:
            raise ValueError(f"sweep must be one of {', '.join(hw.SWEEPS)}, got {mode!r}")
        self._apply(":TRIGger:SWEep", m, _friendly(hw.SWEEPS), "trigger sweep", send=hw.SWEEPS[m])

    @property
    def status(self) -> str:
        """'TRIGed' or 'NOTRIG'."""
        return self._q(":TRIGger:STATus?").strip()

    def get(self) -> dict:
        mode = self.mode
        return {"mode": mode, "source": self.source, "level": self.level, "slope": self.slope, "sweep": self.sweep,
                "holdoff": self.holdoff, "status": self.status, "settings": self.mode_settings(mode)}


ARB_SETTLE_S = 0.5   # let the generator take the uploaded table before reselecting the slot


class Generator(_Group):
    """The built-in DDS waveform generator."""

    @property
    def enabled(self) -> bool:
        return _to_bool(self._q(":DDS:SWITch?"))

    @enabled.setter
    def enabled(self, on: bool) -> None:
        self._apply(":DDS:SWITch", bool(on), _to_bool, "generator output")

    @property
    def shape(self) -> str:
        return _friendly(hw.DDS_SHAPES)(self._q(":DDS:TYPE?"))

    @property
    def freq(self) -> float:
        return _to_float(self._q(":DDS:FREQ?"))

    @property
    def amplitude(self) -> float:
        return _to_float(self._q(":DDS:AMP?"))

    @property
    def offset(self) -> float:
        return _to_float(self._q(":DDS:OFFSet?"))

    @property
    def duty(self) -> float:
        return _to_float(self._q(":DDS:DUTY?"))

    @_held
    def set(self, shape: str, freq: float, amplitude: float, offset: float = 0.0,
            duty: float | None = None) -> dict:
        """Configure the generator (does not switch the output on). Returns the values the scope kept."""
        s = shape.lower()
        if s not in hw.DDS_SHAPES:
            raise ValueError(f"generator shape must be one of {', '.join(hw.DDS_SHAPES)}, got {shape!r}")
        for nm, v, key in (("freq", freq, "dds_freq"), ("amplitude", amplitude, "dds_amp"),
                           ("offset", offset, "dds_offset")) + ((("duty", duty, "dds_duty"),) if duty is not None else ()):
            lo, hi = hw.RANGES[key]
            if not lo <= float(v) <= hi:
                raise ValueError(f"generator {nm} {float(v):g} out of range {lo:g}..{hi:g}")
        out = {"shape": self._apply(":DDS:TYPE", s, _friendly(hw.DDS_SHAPES), "generator shape",
                                    send=hw.DDS_SHAPES[s]),
               "freq": self._apply(":DDS:FREQ", float(freq), _to_float, "generator freq"),
               "amplitude": self._apply(":DDS:AMP", float(amplitude), _to_float, "generator amplitude"),
               "offset": self._apply(":DDS:OFFSet", float(offset), _to_float, "generator offset")}
        out["duty"] = (self._apply(":DDS:DUTY", float(duty), _to_float, "generator duty") if duty is not None
                       else self.duty)
        return out

    @_held
    def upload_arb(self, slot: int, samples) -> np.ndarray:
        """Upload one period of `samples` (-1..1, any length >= 2) into ARB slot 1-4 and select it.

        -1/+1 are the bottom/top of the generator amplitude; `set("arbN", freq, amplitude, offset)`
        scales it as for any shape. The samples are resampled to the 4096 points the scope needs.
        The slot keeps the table (`preserved()` restores the selected shape, not the table).
        Returns the 4096 codes sent.
        """
        if isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= 4:
            raise ValueError(f"ARB slot must be 1, 2, 3 or 4, got {slot!r}")
        codes = arb_codes(samples)
        block = arb_block(codes)
        name = f"arb{slot}"
        parse = _friendly(hw.DDS_SHAPES)
        self._apply(":DDS:TYPE", name, parse, "generator shape", send=hw.DDS_SHAPES[name])
        self._scope.transport.write_raw(block)
        time.sleep(ARB_SETTLE_S)
        # select another shape and back so the generator reloads the slot
        self._apply(":DDS:TYPE", "sine", parse, "generator shape", send=hw.DDS_SHAPES["sine"])
        self._apply(":DDS:TYPE", name, parse, "generator shape", send=hw.DDS_SHAPES[name])
        return codes

    # ---- modulation ----
    @_held
    def modulate(self, kind: str, freq: float, *, depth: float | None = None, deviation: float | None = None,
                 wave: str = "sine") -> dict:
        """AM (depth 0-120 %) or FM (deviation in Hz) of the generator output by a `wave` at `freq` Hz, and switch
        modulation on. Omitting depth/deviation keeps the scope's current one for that kind."""
        k = str(kind).lower()
        if k not in MOD_KINDS:
            raise ValueError(f"modulation must be am or fm, got {kind!r}")
        w = str(wave).lower()
        if w not in MOD_WAVES:
            raise ValueError(f"modulating wave must be one of {', '.join(MOD_WAVES)}, got {wave!r}")
        lo, hi = MOD_FREQ_RANGE
        if not _is_num(freq) or not lo <= freq <= hi:
            raise ValueError(f"modulation frequency must be {lo:g}..{hi:g} Hz, got {freq!r}")
        if k == "am" and deviation is not None:
            raise ValueError("deviation is for fm; am takes depth (%)")
        if k == "fm" and depth is not None:
            raise ValueError("depth is for am; fm takes deviation (Hz)")
        amount = depth if k == "am" else deviation
        if amount is not None:
            lo, hi = AM_DEPTH_RANGE if k == "am" else FM_DEV_RANGE
            if not _is_num(amount) or not lo <= amount <= hi or (k == "fm" and amount <= 0):
                raise ValueError(f"{'am depth' if k == 'am' else 'fm deviation'} {amount!r} out of range "
                                 f"{lo:g}..{hi:g}")
        # type first: depth/deviation is one header whose meaning follows the type (restore relies on this order)
        out: dict = {"kind": self._apply(":DDS:MODE:TYPE", k, _friendly(MOD_KINDS), "modulation type",
                                         send=MOD_KINDS[k])}
        out["freq"] = self._apply(":DDS:MODE:FREQ", float(freq), _to_float, "modulation frequency")
        name = "depth" if k == "am" else "deviation"
        if amount is not None:
            out[name] = self._apply(":DDS:MODE:DEPThordeviation", float(amount), _to_float, f"modulation {name}")
        out["wave"] = self._apply(":DDS:MODE:WAVE:TYPE", w, _friendly(MOD_WAVES), "modulating wave",
                                  send=MOD_WAVES[w])
        out["on"] = self._apply(":DDS:WAVE:MODE", True, _to_bool, "modulation")
        return out

    def modulate_off(self) -> None:
        self._apply(":DDS:WAVE:MODE", False, _to_bool, "modulation")

    # ---- burst ----
    @_held
    def burst(self, cycles: int | None) -> dict:
        """Burst mode on: `cycles` periods per burst (1-1024), or None for an infinite burst. Fire with fire_burst()."""
        if cycles is not None:
            lo, hi = BURST_RANGE
            if isinstance(cycles, bool) or not isinstance(cycles, int) or not lo <= cycles <= hi:
                raise ValueError(f"burst cycles must be a whole number {lo}..{hi} (or None for infinite), "
                                 f"got {cycles!r}")
        kind = "cycles" if cycles is not None else "infinite"
        self._apply(":DDS:BURSt:TYPE", kind, _friendly(BURST_TYPES), "burst type", send=BURST_TYPES[kind])
        out: dict = {"on": None}
        if cycles is not None:
            out["cycles"] = self._apply(":DDS:BURSt:CNT", int(cycles), lambda r: int(_to_float(r)), "burst cycles")
        else:
            out["infinite"] = True
        out["on"] = self._apply(":DDS:BURSt:SWITch", True, _to_bool, "burst")
        return out

    def burst_off(self) -> None:
        self._apply(":DDS:BURSt:SWITch", False, _to_bool, "burst")

    def fire_burst(self) -> None:
        """Start one burst now (:DDS:BURSt:TRIGger)."""
        self._scope.transport.write(":DDS:BURSt:TRIGger")

    def get(self) -> dict:
        kind = _friendly(MOD_KINDS)(self._q(":DDS:MODE:TYPE?"))
        mod = {"on": _to_bool(self._q(":DDS:WAVE:MODE?")), "kind": kind,
               "freq": _to_float(self._q(":DDS:MODE:FREQ?")),
               ("depth" if kind == "am" else "deviation"): _to_float(self._q(":DDS:MODE:DEPThordeviation?")),
               "wave": _friendly(MOD_WAVES)(self._q(":DDS:MODE:WAVE:TYPE?"))}
        burst: dict = {"on": _to_bool(self._q(":DDS:BURSt:SWITch?"))}
        if _friendly(BURST_TYPES)(self._q(":DDS:BURSt:TYPE?")) == "infinite":
            burst["infinite"] = True
        else:
            burst["cycles"] = int(_to_float(self._q(":DDS:BURSt:CNT?")))
        return {"enabled": self.enabled, "shape": self.shape, "freq": self.freq, "amplitude": self.amplitude,
                "offset": self.offset, "duty": self.duty, "modulation": mod, "burst": burst}


_FEATURE_KEYS = tuple(FEATURES)
_MODE_AT = _FEATURE_KEYS.index(":TRIGger:MODE")
_DDS_AT = _FEATURE_KEYS.index(":DDS:MODE:WAVE:TYPE")

# Everything the library can change, in the order it must be restored. Table rows (features.py) keep
# their own order: channel extras and acquisition, every trigger sub-setting, then the edge keys,
# the trigger mode and holdoff, then modulation/burst before the generator's own shape and switch.
SNAPSHOT_KEYS: tuple[str, ...] = (
    ":CHANnel1:PROBe", ":CHANnel1:SCALe", ":CHANnel1:OFFSet", ":CHANnel1:COUPling", ":CHANnel1:DISPlay",
    ":CHANnel2:PROBe", ":CHANnel2:SCALe", ":CHANnel2:OFFSet", ":CHANnel2:COUPling", ":CHANnel2:DISPlay",
    ":TIMebase:SCALe", ":TIMebase:POSition",
    *_FEATURE_KEYS[:_MODE_AT],
    ":TRIGger:EDGe:SOURce", ":TRIGger:EDGe:LEVel", ":TRIGger:EDGe:SLOPe",
    *_FEATURE_KEYS[_MODE_AT:_DDS_AT],
    ":MEASure:ENABle",
    ":DDS:TYPE", ":DDS:FREQ", ":DDS:AMP", ":DDS:OFFSet", ":DDS:DUTY",   # carrier before modulation limits
    *_FEATURE_KEYS[_DDS_AT:],
    ":DDS:SWITch",
    ":TRIGger:SWEep",
    ":RUNning",          # last: changing the sweep can stop the scope, and AUTO doesn't restart it
)
_SNAPSHOT_SET = frozenset(SNAPSHOT_KEYS)

# The few settings a GUI shows or records with a capture (a full snapshot is ~120 slow queries on the real
# scope). For settings(keys=PANEL_KEYS); never for apply_settings/restore, which need everything.
PANEL_KEYS: tuple[str, ...] = (
    ":CHANnel1:PROBe", ":CHANnel1:SCALe", ":CHANnel1:OFFSet", ":CHANnel1:COUPling", ":CHANnel1:DISPlay",
    ":CHANnel2:PROBe", ":CHANnel2:SCALe", ":CHANnel2:OFFSet", ":CHANnel2:COUPling", ":CHANnel2:DISPlay",
    ":TIMebase:SCALe", ":TIMebase:POSition",
    ":TRIGger:MODE", ":TRIGger:EDGe:SOURce", ":TRIGger:EDGe:LEVel", ":TRIGger:EDGe:SLOPe", ":TRIGger:SWEep",
    ":DDS:TYPE", ":DDS:FREQ", ":DDS:AMP", ":DDS:OFFSet", ":DDS:DUTY", ":DDS:SWITch",
    ":RUNning",
)
assert set(PANEL_KEYS) <= _SNAPSHOT_SET


def _canon_key(key: str) -> str:
    header, _, index = key.partition("#")
    return canon(header) + (f"#{index}" if index else "")


_KEY_BY_CANON = {_canon_key(k): k for k in SNAPSHOT_KEYS}


_GEN_SWITCH = ":DDS:SWITch"
_GIVE_UP_AFTER = 3      # settings in a row that could not be restored

# AM depth and FM deviation share this header; the unit keeps one value per modulation type. Journal and
# snapshot entries for it are keyed per type (":DDS:MODE:DEPThordeviation@AM" / "@FM") so both come back.
_DEPTH_KEY = ":DDS:MODE:DEPThordeviation"


def _entry_key(transport: Transport, key: str) -> str:
    """Journal/snapshot key: the setting key, or for the depth/deviation header its per-type key."""
    if key != _DEPTH_KEY:
        return key
    return f"{key}@{transport.query(':DDS:MODE:TYPE?').strip().upper()}"


def _query_cmd(key: str) -> str:
    row = FEATURES.get(key)
    return row.query_cmd if row is not None else key + "?"


def _write_cmd(key: str, value: str) -> str:
    row = FEATURES.get(key)
    return row.write_cmd(value) if row is not None else f"{key} {value}"


def _key_for_write(cmd: str) -> str | None:
    """Journal key of a raw setting write, including indexed bus data ('HEADER i,v' -> 'HEADER#i')."""
    head, _, arg = cmd.strip().partition(" ")
    c = canon(head)
    if c in _KEY_BY_CANON:
        return _KEY_BY_CANON[c]
    index = arg.split(",", 1)[0].strip()
    return _KEY_BY_CANON.get(f"{c}#{index}") if "," in arg else None

# Changing a setting can move others: scale/probe re-snap offset and trigger level, a new trigger
# source re-snaps the level, SINGle sweep stops acquisition, the DDS shape can reset duty.
_SIDE_EFFECTS: dict[str, tuple[str, ...]] = {
    **{f":CHANnel{n}:SCALe": (f":CHANnel{n}:OFFSet", ":TRIGger:EDGe:LEVel") for n in (1, 2)},
    **{f":CHANnel{n}:PROBe": (f":CHANnel{n}:SCALe", f":CHANnel{n}:OFFSet", ":TRIGger:EDGe:LEVel") for n in (1, 2)},
    ":TRIGger:EDGe:SOURce": (":TRIGger:EDGe:LEVel",),
    ":TRIGger:SWEep": (":RUNning",),
    ":DDS:TYPE": (":DDS:DUTY",),
    # a new trigger source shows that source's own levels (levels are stored per source channel)
    **{src: tuple(lv for lv, s2 in LEVEL_SOURCE.items() if s2 == src) for src in set(LEVEL_SOURCE.values())},
}


def _same_reply(a: str, b: str) -> bool:
    try:
        return math.isclose(float(a), float(b), rel_tol=0.01, abs_tol=1e-12)
    except ValueError:
        return a.strip().upper() == b.strip().upper()


def _left_open(transport) -> None:
    """A program ended, or forgot its scope, without closing it. It says so to the service: without a word it would
    count as one that died, and the service would switch the generator off."""
    transport.restore_depth_on_close = True
    transport.close(total_s=2.0)


class Scope:
    def __init__(self, transport: Transport, strict: bool = False):
        self.transport = transport
        self.strict = strict
        self.ch1 = Channel(self, 1)
        self.ch2 = Channel(self, 2)
        self.timebase = Timebase(self)
        self.trigger = Trigger(self)
        self.gen = Generator(self)
        self.acquire = Acquire(self)
        self.last_capture: Capture | None = None
        self.last_mask: MaskResult | None = None                 # of `check_mask`
        # the samples of the last frame read, and the channels on with their V/div and offset when it was new
        self._frame_seen: tuple[bytes, dict[int, tuple[float, float]]] | None = None
        self._journals: list[dict[str, str]] = []
        self.not_restored: list[tuple[str, str, str]] = []      # (setting, wanted, is) of the last apply_settings()
        # a capture's transfer was abandoned and its own drain didn't finish (a second Ctrl-C). The depth to
        # restore once the next capture has finished that transfer (hardware-notes s.8).
        self._unfinished_restore: int | None = None
        self._unfinished = False             # set by _read when its drain didn't finish
        # this Scope finished (or drained) the last waveform transfer it started, so none is in progress
        # unless someone else started one; False until then (another program may have left one part-read)
        self._transfer_idle = False

    @classmethod
    def open(cls, resource: str | None = None, *, fake: bool = False, strict: bool = False,
             timeout_ms: int = 3000, direct: bool = False, kind: str = "client", name: str | None = None,
             share: bool = False, wait_s: float | None = None,
             on_wait: Callable[[dict | None], None] | None = None,
             cancel: threading.Event | None = None,
             on_socket: Callable[[socket.socket], None] | None = None,
             service_only: bool = False) -> "Scope":
        """Open the scope. By default through the scope service (started on demand), which lets several
        programs take turns; `direct=True` opens USB itself (refused while the service has clients);
        `fake=True` uses the simulator.

        `cancel` and `on_socket` are those of `RemoteTransport.connect`: another thread ends a connect that
        is blocked - on the discovery read, on starting the service, or on a `hello` queued for the scope -
        by setting `cancel` and closing every socket `on_socket` was given. A cancelled open raises
        `DsoError("cancelled")`, and cancellation is never a reason to fall back: neither to opening USB
        directly nor to trying the service again. So the token is looked at again at the top of the retry,
        before the service is looked for a second time, and once more immediately before a fallback open -
        the moment between saying what is about to happen and doing it. A `direct` open asks the service
        nothing, so it ignores both.

        `service_only=True` is for a program that has no business holding the scope itself - a log, which
        is written row by row while other clients take their turns. There is no fallback to USB for it at
        all: a service it cannot reach is the open's ending, in words, and it is still never a fallback on
        cancellation's account."""
        if fake:
            from .fake import FakeTransport
            t: Transport = FakeTransport()
            t.timeout_ms = timeout_ms
            return cls(t, strict=strict)
        from .service import launch
        from .service.protocol import check_cancel, is_cancelled
        if service_only and direct:
            raise ValueError("service_only and direct are opposite ways to open the scope")
        if direct:
            ep = launch.find_service()
            status = launch.fetch_status(ep) if ep is not None else None
            clients = (status or {}).get("clients") or []
            if clients:
                c = clients[0]
                raise ScopeBusy(f"scope in use through the service by {c['name']} (PID {c['pid']})", holder=c)
            return cls(VisaTransport.open(resource, timeout_ms), strict=strict)
        from .service.client import RemoteTransport
        watched = {} if cancel is None and on_socket is None else {"cancel": cancel, "on_socket": on_socket}
        for attempt in range(2):
            if attempt:
                # The top of the retry, before the service is looked for again: finding it is not what
                # notices a Stop, and neither a second discovery nor the `hello` behind it belongs after
                # one.
                check_cancel(cancel)
            try:
                ep = launch.ensure_service(**watched)
            except (DsoError, OSError) as e:      # OSError: e.g. the service dir can't be created
                if is_cancelled(e):               # cancelled says so itself: no fallback on that account
                    raise
                check_cancel(cancel)              # cancelled is not "no service": never open USB for it
                if service_only:                  # a log does not take the scope for itself: the service's
                    raise DsoError(f"no scope service: {e}") from e
                log.warning("scope service unavailable (%s); opening USB directly", e)
                # The last look, immediately before the fallback: what the warning says and what the next
                # statement does are two different moments, and a Stop that lands between them - the person
                # pressing Stop while the open is still explaining itself - ends the open rather than
                # taking the scope off the service's hands.
                check_cancel(cancel)
                return cls(VisaTransport.open(resource, timeout_ms), strict=strict)
            try:
                t = RemoteTransport.connect(ep, name=name or program_name(), kind=kind,
                                            share=share, resource=resource, wait_s=wait_s,
                                            timeout_ms=timeout_ms, on_wait=on_wait, **watched)
            except DsoError as e:
                if is_cancelled(e):               # the same: an ended connect is not a lost connection
                    raise
                check_cancel(cancel)              # the same: a cancelled `hello` is not a lost connection
                # the service may have idle-stopped between finding it and the hello: find/start it once more
                if attempt == 0 and str(e).startswith("lost connection to the scope service"):
                    continue
                raise
            scope = cls(t, strict=strict)
            weakref.finalize(scope, _left_open, t)
            return scope
        raise AssertionError("unreachable")

    @property
    def through_service(self) -> bool:
        """True when the transport is a client of the scope service."""
        return bool(getattr(self.transport, "through_service", False))

    def on_release_request(self, fn: Callable[[dict], None]) -> bool:
        """Call `fn(requester_public)` when someone asks this client to release the scope (service only).

        `fn` runs on a background thread. Returns False, doing nothing, when not through the service."""
        if not self.through_service:
            return False
        self.transport.on_release_request(fn)
        return True

    def close(self) -> None:
        if self._unfinished_restore is not None and self.through_service:
            # a capture left its deep depth set: the service restores it after finishing that transfer
            self.transport.restore_depth_on_close = True
        elif not self.through_service and (self._unfinished or self._unfinished_restore is not None):
            self._finish_before_close()
        self.transport.close()

    def _finish_before_close(self) -> None:
        """Direct USB: the scope is left at a deep depth with an unfinished transfer - the state
        docs/hardware-notes.md section 8 calls a jam risk. Try to finish the transfer and put the depth back.

        It can take as long as the abandoned transfer, and it never raises: closing the scope must work.
        """
        depth, self._unfinished_restore = self._unfinished_restore, None
        try:
            if self._unfinished:
                log.warning("finishing the waveform transfer the last capture abandoned before closing")
                drain_transfer(self.transport)
                self._unfinished = False
            if depth is not None and self._depth() != depth:
                self._set_depth(depth)
        except Exception as e:  # noqa: BLE001 - close() must not raise
            log.warning("could not restore the scope's memory depth %s before closing (%s): the scope stays at "
                        "the deep depth and the next run-cycle can jam it until that transfer is read to the "
                        "end (docs/hardware-notes.md section 8)", depth, e)

    def __enter__(self) -> "Scope":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def channel(self, n: int) -> Channel:
        if n == 1:
            return self.ch1
        if n == 2:
            return self.ch2
        raise ValueError(f"channel must be 1 or 2, got {n!r}")

    @property
    def identity(self) -> Identity:
        reply = self.transport.query("*IDN?")
        parts = [p.strip() for p in reply.split(",")]
        if len(parts) != 4:
            raise ProtocolError(f"unexpected *IDN? reply: {reply!r}")
        return Identity(*parts)

    def raw(self, cmd: str) -> str | None:
        """Send any SCPI command. Queries (ending in '?', optionally with arguments) return the reply."""
        head = cmd.strip().split(" ", 1)[0]
        if head.endswith("?"):
            return self.transport.query(cmd)
        self._write(cmd)
        return None

    # ---- journal: remember old values before the first change inside preserved() ----
    def _note(self, key: str, before: str | None = None) -> None:
        if not self._journals:
            return
        for k in (key, *_SIDE_EFFECTS.get(key, ())):
            if k not in _SNAPSHOT_SET:
                continue
            ek = _entry_key(self.transport, k)
            missing = [j for j in self._journals if ek not in j]
            if not missing:
                continue
            value = before if (k == key and before is not None) else self.transport.query(_query_cmd(k)).strip()
            for j in missing:
                j[ek] = value

    def _write(self, cmd: str) -> None:
        """Every setting write goes through here so preserved() can restore it."""
        key = _key_for_write(cmd)
        if key is not None:
            self._note(key)
        self.transport.write(cmd)

    # ---- run state ----
    @property
    def running(self) -> bool:
        return _to_bool(self.transport.query(":RUNning?"))

    @running.setter
    def running(self, on: bool) -> None:
        self._apply(":RUNning", bool(on), _to_bool, "running")

    # ---- acquisition ----
    def _fresh_acquisition(self) -> None:
        """Make the next transfer reflect current settings: stop and restart acquisition.

        Probed on hardware: reading right after a change returns a stale frame about half the time;
        a :RUNning OFF/ON cycle was 8/8 reliable. A stopped scope is left stopped (its frozen frame is used).
        """
        was = self.running
        try:
            self._set_running_verified(False)
            self._set_running_verified(True)
        except DsoError as e:
            raise DsoError(f"{e}{self._restore_run_state(was)}") from e

    def _restore_run_state(self, want: bool) -> str:
        """Put the scope back to `want` after a failed run-cycle; returns a note for the error message.

        A scope left stopped captures its frozen frame from then on, silently: the next capture must not
        look like a fresh acquisition.
        """
        try:
            if self.running == want:
                return ""
            self._set_running_verified(want)
        except DsoError as e:
            return f"; the scope could not be put back to {'running' if want else 'stopped'} ({e})"
        return f"; the scope was put back to {'running' if want else 'stopped'}"

    def _set_running_verified(self, on: bool) -> None:
        """Run/stop must really happen (a dropped write here would mean stale data), whatever `strict` says."""
        want = "ON" if on else "OFF"
        for _ in range(WRITE_RETRIES):
            self._write(f":RUNning {want}")
            if _to_bool(self.transport.query(":RUNning?")) == on:
                return
        raise DsoError(f"scope did not {'start' if on else 'stop'} acquisition (:RUNning {want} ignored)")

    def _is_live(self) -> bool:
        """True if the scope's current frame belongs to the current settings, so a measurement of it is
        worth taking.

        A running scope produces a new acquisition, so it is always live. A stopped one keeps its last
        frame: in Single sweep that frame is the one the unit just took, and it can still be measured
        while it matches the current settings (sample rate, channels on, V/div and offset) - the unit does not restart
        by itself (docs/hardware-notes.md
        section 2). After a settings change the frame predates them, and every number taken from it would
        be wrong by the ratio the settings changed.
        """
        if self.running:
            return True
        if self.trigger.sweep != "single":
            return False
        return self._frame_matches_settings()

    def _frame_matches_settings(self) -> bool:
        """Does the scope's last frame still belong to the current settings?"""
        cap = self.last_capture
        if cap is None:
            return False
        tr = next(iter(cap.traces.values()), None)
        if tr is None:
            return False
        rates = self._expected_srates(len(tr.volts), len(cap.traces))
        if not any(math.isclose(tr.srate, r, rel_tol=0.02) for r in rates):
            return False
        assert self._frame_seen is not None             # set with `last_capture`
        then = self._frame_seen[1]
        if [ch for ch in hw.CHANNELS if self.channel(ch).enabled] != sorted(then):
            return False
        for ch, (scale, offset) in then.items():
            now = self.channel(ch).scale
            # the frame also says its own V/div, which covers one that was first read after a change
            if not (math.isclose(now, scale, rel_tol=0.01) and math.isclose(now, cap.traces[ch].vdiv, rel_tol=0.01)
                    and math.isclose(self.channel(ch).offset, offset, abs_tol=scale / 1000)):
                return False
        return True

    def _not_live_reason(self) -> str:
        """Why the scope's current frame can't be measured."""
        if self.trigger.sweep == "single":
            return ("the scope is stopped (Run/Stop) and its last frame predates the current settings; "
                    "start it with scope.running = True for a fresh one")
        return ("scope is stopped (Run/Stop); a check needs live data - start it with scope.running = True "
                "or the Run/Stop key")

    def _expected_srates(self, points: int, channels: int) -> tuple[float, ...]:
        """The sample rate the current timebase gives for `points` samples per channel.

        srate = min(points / (16 x timebase), cap), where cap is 1 GSa/s (1 ch) / 500 MSa/s (2 ch)
        for 4k/40k and 250 MSa/s (1 ch) / 125 MSa/s (2 ch) for 400k/4M/8M (probed on DSO2D15).
        """
        return (hw.capped_srate(points, self.timebase.scale, channels),)

    # ---- memory depth ----
    def _depth(self) -> int:
        return int(float(self.transport.query(":ACQuire:POINts?")))

    def _set_depth(self, n: int) -> None:
        """Set :ACQuire:POINts and wait until it reads back (immediate on the unit: probe 9)."""
        for _ in range(WRITE_RETRIES):
            self.transport.write(f":ACQuire:POINts {n}")
            t_end = time.monotonic() + 1.0
            while True:
                if self._depth() == n:
                    return
                if time.monotonic() > t_end:
                    break
                time.sleep(0.05)
        raise DsoError(f"scope did not accept memory depth {n} (:ACQuire:POINts reads {self._depth()})")

    @staticmethod
    def _check_points(points) -> int:
        if points is None:
            return hw.POINTS_PER_CHANNEL
        if isinstance(points, bool) or not isinstance(points, (int, float)) or points != int(points) \
                or int(points) not in hw.DEPTHS:
            raise ValueError(f"points must be one of {', '.join(f'{d:_}' for d in hw.DEPTHS)}, not {points!r}")
        return int(points)

    def _acquire(self, timeout_s: float, *, points: int | None = None,
                 progress: Callable[[int, int], None] | None = None, stall_s: float = 10.0,
                 check_cancel: Callable[[], None] | None = None) -> tuple[Capture, bool]:
        """Read one frame of all enabled channels at `points` per channel (None = 4000). Returns (capture, fresh).

        A different depth is set for the read and the previous one restored afterwards, also on errors and
        Ctrl-C; a transfer abandoned part-way is drained first so the scope keeps answering.
        fresh=False for a stopped scope: its frozen frame may predate the current settings.
        Fresh frames are cross-checked against the scope's settings; a mismatch is retried once, then raised.
        """
        want = self._check_points(points)
        enabled = {ch: self.channel(ch).enabled for ch in hw.CHANNELS}
        on = [ch for ch, e in enabled.items() if e]
        if not on:
            raise ValueError("no channel is enabled; enable CH1 and/or CH2 before capturing")
        if want == 8_000_000 and len(on) > 1:
            raise ValueError("8M is one-channel only; use 4M (4 000 000 points) with both channels on, "
                             "or turn one channel off")
        self._finish_unfinished(stall_s)
        have = self._depth()
        if have == want:
            return self._acquire_at(timeout_s, enabled, want, progress, stall_s, check_cancel)
        changed = False
        try:
            if want < have:
                # first the smaller depth: a depth change without a run-cycle doesn't jam (probe 10 C), and the
                # peek then costs one shallow frame instead of a whole deep one; an old tail still arrives
                changed = True                    # (set first: an interrupt may land after the write)
                self._set_depth(want)
            # before the live check: a part-read deep transfer makes :RUNning? read OFF on the unit
            self._finish_transfer_in_progress(stall_s)
            if points is not None and not self.running:
                # a deep read needs a new acquisition, not the frozen frame: the scope has to run
                raise DsoError(f"scope is stopped (Run/Stop): its frozen frame can't be read at {want} points; "
                               "start it with scope.running = True for a deep capture")
            if not changed:
                changed = True
                self._set_depth(want)
            result = self._acquire_at(timeout_s, enabled, want, progress, stall_s, check_cancel)
        except BaseException:
            if not changed:
                raise
            if self._unfinished:
                # a depth change now, and the next capture's run-cycle, would jam the unit (probe 10). Through
                # the service too: its guard would finish the transfer first, blocking this Ctrl-C for the rest
                # of it (minutes at 4M, past the client's socket timeout); its lock-end recover does it anyway
                self._unfinished_restore = have
                log.warning("memory depth left at %d because the abandoned transfer couldn't be finished; "
                            "the next capture restores it%s", want,
                            " (or the scope service, when this program lets go of the scope)"
                            if self.through_service else "")
                raise
            try:
                self._set_depth(have)
            except Exception as e:  # noqa: BLE001 - keep the original error (or Ctrl-C) visible
                log.warning("could not restore memory depth %d after an error: %s", have, e)
            raise
        try:
            self._set_depth(have)
        except Exception as e:  # noqa: BLE001 - the capture is good; a failed restore must not throw it away
            log.warning("could not restore memory depth %d after the capture: %s", have, e)
        return result

    def _finish_unfinished(self, stall_s: float) -> None:
        """Finish the transfer a capture left unfinished, then restore the depth it left set.

        The unit keeps sending an abandoned transfer until its end, also after a depth change; a run-cycle
        before then jams it (empty packets only) until that transfer's own depth is set and run-cycled
        (docs/hardware-notes.md section 8). So nothing changes the depth or run state before this drain, and a
        drain that fails leaves the depth as it is."""
        if not self._unfinished:
            return
        log.warning("finishing the waveform transfer the last capture abandoned before capturing again")
        try:
            n = drain_transfer(self.transport, stall_s=stall_s)
            self._transfer_idle = True
            log.info("finished the abandoned transfer (%d packets)", n)
        except DsoError as e:
            self._unfinished = False
            self._unfinished_restore = None
            log.warning("could not finish the abandoned transfer (%s): memory depth left at %d", e, self._depth())
            return
        self._unfinished = False                  # (a Ctrl-C above leaves it set, for the next capture)
        depth, self._unfinished_restore = self._unfinished_restore, None
        if depth is not None and self._depth() != depth:
            self._set_depth(depth)

    def _finish_transfer_in_progress(self, stall_s: float) -> None:
        """Around a depth change: unless this Scope finished its own last transfer, peek with one waveform query
        and, if a transfer is in progress (the tail of one another program or an interrupted capture left, or
        one the peek just started), read it to the end. A depth change and run-cycle with a transfer
        unfinished would jam the scope (docs/hardware-notes.md section 8). Called after a decrease (the peek is
        then a shallow frame) and before an increase."""
        if self._transfer_idle:
            return
        self.transport.write(hw.WAVEFORM_QUERY)
        pkt = self.transport.read_raw()
        h = parse_header(pkt)
        if not h.empty and h.offset + len(pkt) - hw.HEADER_LEN < h.total:
            n = drain_transfer(self.transport, stall_s=stall_s)
            log.info("finished a waveform transfer in progress (offset %d of %d, %d more packets) before "
                     "changing the memory depth", h.offset, h.total, n)
        self._transfer_idle = True

    def _acquire_at(self, timeout_s, enabled, points, progress, stall_s, check_cancel) -> tuple[Capture, bool]:
        on = [ch for ch, e in enabled.items() if e]
        scales = {ch: self.channel(ch).scale for ch in on}
        offsets = {ch: self.channel(ch).offset for ch in on}
        running = self.running
        fresh = running
        # the rate the current timebase gives: a frame from an older timebase carries the old rate in its
        # metadata, and a timebase-only change leaves V/div untouched (one extra query, ~0.16 s)
        expected_srates = self._expected_srates(points, len(on))
        problem = ""
        for _attempt in range(2):
            if running:
                self._fresh_acquisition()
            meta, data = self._read(timeout_s, progress, stall_s, check_cancel)
            problem = _frame_mismatch(meta, enabled, scales, total=len(data), points=points,
                                      expected_srates=expected_srates)
            if not problem or not fresh:
                break
            if not running:
                break
        if problem and fresh:
            raise ProtocolError(f"stale frame from the scope ({problem}); not using it")
        if running and points > hw.POINTS_PER_CHANNEL and not self.running:
            self._set_running_verified(True)       # deep transfers can leave the unit reporting "stopped"
        triggered = self.trigger.status.upper() == "TRIGED"
        cap = build_capture(meta, data, offsets, triggered)
        cap.fresh = fresh and not problem
        # A frozen frame that is read again keeps the settings it had when it was first seen: those of now may have
        # been changed since. Only a running scope, or other samples at the same depth, is a new frame.
        seen = self._frame_seen
        if cap.fresh or seen is None or (len(data) == len(seen[0]) and data != seen[0]):
            self._frame_seen = data, {ch: (scales[ch], offsets[ch]) for ch in on}
        if not cap.fresh:
            log.warning("scope is stopped: this capture is its frozen frame and may predate current settings")
        self.last_capture = cap
        return cap, cap.fresh

    def _read(self, timeout_s, progress, stall_s, check_cancel=None):
        """read_transfer, draining an unfinished transfer if anything (error, Ctrl-C) stops it part-way."""
        state: dict = {"done": 0, "total": 0, "pending": False}

        activity = getattr(self.transport, "report_activity", None)

        def track(done, total):
            state["done"], state["total"] = done, total
            if activity is not None and total > 0:
                activity(f"capture {done * 100 // total} %", force=done >= total)
            if progress is not None:
                progress(done, total)

        self._transfer_idle = False
        try:
            result = read_transfer(self.transport, timeout_s=timeout_s, progress=track, stall_s=stall_s,
                                   state=state, check_cancel=check_cancel)
            self._transfer_idle = True
            return result
        except BaseException:
            if not state["pending"]:
                self._transfer_idle = True
            else:
                left = max(state["total"] - state["done"], 0) / hw.PACKET_PAYLOAD
                log.warning("finishing the abandoned waveform transfer (~%.0f s) so the scope keeps answering",
                            left * 0.15)
                try:
                    drain_transfer(self.transport, stall_s=stall_s)
                    self._transfer_idle = True
                except BaseException as e:  # noqa: BLE001 - a second Ctrl-C or a dead link: say what it costs
                    self._unfinished = True
                    if self.through_service:
                        log.warning("could not finish the abandoned transfer (%s): the scope service finishes it "
                                    "before the depth or run state changes and before anyone else uses the scope",
                                    type(e).__name__)
                    else:
                        log.warning("could not finish the abandoned transfer (%s): the next capture finishes it "
                                    "first (~%.0f s)", type(e).__name__, left * 0.15)
            raise

    @_held
    def capture(self, timeout_s: float = 5.0, *, points: int | None = None,
                progress: Callable[[int, int], None] | None = None, stall_s: float = 10.0,
                check_cancel: Callable[[], None] | None = None) -> Capture:
        """Fresh acquisition of all enabled channels. Leaves the scope's settings as they were.

        points: samples per channel, one of 4 000 (default), 40 000, 400 000, 4 000 000, 8 000 000 (one channel
        only). Deep reads are slow (about 40 s per million samples per channel); `progress(done_bytes,
        total_bytes)` is called after every packet. The memory depth is restored afterwards, even on Ctrl-C.
        Raises NoTrigger if no waveform arrives within timeout_s (Normal/Single sweep with no trigger), and
        ScopeTimeout if a transfer stops for stall_s seconds.
        On a stopped scope the frozen frame is returned with capture.fresh == False.
        The frame carries its sample rate and scale, but voltage conversion uses the scope's
        current channel offsets, which may differ from the offsets at acquisition.
        """
        return self._acquire(timeout_s, points=points, progress=progress, stall_s=stall_s,
                             check_cancel=check_cancel)[0]

    # ---- measurements ----
    @_held
    def measure(self, channel: int, *items: str, computed: bool = False,
                invalid: Literal["raise", "none"] = "raise", timeout_s: float = 5.0) -> dict[str, float | None]:
        """Measure items on a channel.

        computed=False uses the scope's own :MEASure (items: hardware.MEASURE_ITEMS);
        computed=True takes a fresh capture and computes from samples (items: COMPUTED_ITEMS).
        Unmeasurable values (no signal) raise InvalidMeasurement, or give None with invalid="none".
        """
        if not items:
            raise ValueError("name at least one item to measure")
        ch = self.channel(channel)
        table = COMPUTED_ITEMS if computed else hw.MEASURE_ITEMS
        for it in items:
            if it.lower() not in table:
                if not computed and it.lower() in hw.UNSUPPORTED_ITEMS | set(COMPUTED_ITEMS):
                    raise ValueError(f"{it!r} is not supported by the scope's own measurements on this firmware"
                                     f" (it returns a placeholder); use computed=True"
                                     + ("" if it.lower() in COMPUTED_ITEMS else " if available"))
                raise ValueError(f"unknown measurement {it!r}; choose from {', '.join(table)}")
        if not ch.enabled:
            raise ValueError(f"CH{channel} is off; enable it before measuring")
        if computed:
            cap = self.capture(timeout_s=timeout_s)
            tr = cap.channel(channel)
            out: dict[str, float | None] = {}
            for it in items:
                name = it.lower()
                v, why = sample_item(tr, name)
                if v is None and invalid == "raise":
                    raise InvalidMeasurement(name, channel, why)
                out[name] = v
            return out
        was_enabled = _to_bool(self.transport.query(":MEASure:ENABle?"))
        failing: BaseException | None = None        # what the read itself ended on, if anything
        try:
            # Borrowing the panel is inside the region that gives it back, not before it. An interrupt that
            # lands after the enable reached the scope and before the acquisition started - with the
            # connection still working, which is the ordinary case for a Ctrl-C that arrives this early -
            # would otherwise leave the panel on and the holder already out of the door: the service sees a
            # clean release and discards the panel state it had saved.
            if not was_enabled:
                self._apply(":MEASure:ENABle", True, _to_bool, "measure enable")
            frame, _fresh = self._acquire(timeout_s)     # new frame exists; also tells us about clipping
            clipped = frame.channel(channel).clipped
            out = {}
            for it in items:
                name = it.lower()
                if clipped and name in _VOLTAGE_ITEMS:
                    if invalid == "raise":
                        raise InvalidMeasurement(name, channel, _CLIPPED)
                    out[name] = None
                    continue
                raw = self.transport.query(f":MEASure:CHANnel{channel}:ITEM? {hw.MEASURE_ITEMS[name]}")
                v = _to_float(raw)
                if name in hw.TIME_ITEMS and v == 0.0 or not abs(v) < NOT_A_NUMBER:     # NaN too
                    if invalid == "raise":
                        raise InvalidMeasurement(name, channel, raw)
                    out[name] = None
                else:
                    out[name] = v
            return out
        except BaseException as e:                # noqa: BLE001 - remembered, and handed straight back
            failing = e
            raise
        finally:
            if not was_enabled:
                try:
                    self._apply(":MEASure:ENABle", False, _to_bool, "measure enable")
                except BaseException as e:        # noqa: BLE001 - a panel that cannot be put back
                    if failing is None:
                        raise                     # nothing else was going wrong: this is the failure
                    # Ctrl-C is the usual reason here: the service client drops its socket when a request
                    # is interrupted, because a late reply would be read as the next one, so the restore
                    # has no connection to go over. It must not take the interrupt with it - that is what
                    # the caller (and a log, which ends on it) needs to hear. The service puts the panel
                    # back when that client's session ends; see `service.guard`.
                    log.warning("could not turn the measurement panel back off: %s", e)

    @_held
    def check(self, channel: int, item: str, low: float, high: float, computed: bool = False,
              timeout_s: float = 5.0) -> "CheckResult":
        """Pass/fail check. Raises CheckFailed when out of limits OR when there is no signal."""
        if not low <= high:
            raise ValueError(f"check limits must be numbers, the lower one first: {low:g}, {high:g}")
        name = item.lower()
        if not self._is_live():
            raise DsoError(self._not_live_reason())
        try:
            value = self.measure(channel, name, computed=computed, timeout_s=timeout_s)[name]
        except InvalidMeasurement as e:
            reason = (f"{e.raw}" if e.raw == _CLIPPED
                      else f"no signal / no valid {name} (scope returned {e.raw!r})")
            raise CheckFailed(channel, name, None, low, high, reason) from e
        except NoTrigger as e:
            raise CheckFailed(channel, name, None, low, high, f"no signal / no trigger: {e}") from e
        assert value is not None
        if not low <= value <= high:
            raise CheckFailed(channel, name, value, low, high, "out of limits")
        return CheckResult(channel, name, value, low, high)

    EVENT_KINDS = ("pulses", "gaps", "runts", "outside", "period_outliers")

    @_held
    def check_no_events(self, channel: int, kind: str, *, points: int | None = None, captures: int = 1,
                        timeout_s: float = 5.0, **finder_args) -> "CheckResult":
        """Pass/fail: no `kind` events on `channel` (see trace.find). Raises CheckFailed with the event count
        and the first event times if any are found, and also when there is no signal or the threshold can't
        be used on it. points= captures deep (slow, see capture()); captures=N repeats with fresh acquisitions
        to catch rare events, stopping at the first capture that has any.

            scope.check_no_events(1, "pulses", width_lt=400e-6, points=400_000)   # glitch hunt

        A "gaps" check only fails on a dropout between two edges: the record is centred on the trigger, so
        its ends hold no edges whenever the signal is slower than the record.
        """
        if kind not in self.EVENT_KINDS:
            raise ValueError(f"unknown event kind {kind!r}; choose from {', '.join(self.EVENT_KINDS)}")
        if captures < 1:
            raise ValueError("captures must be at least 1")
        if not self._is_live():
            raise DsoError(self._not_live_reason())
        if not self.channel(channel).enabled:
            raise ValueError(f"CH{channel} is off; enable it before checking it")
        for i in range(1, captures + 1):
            try:
                tr = self.capture(timeout_s=timeout_s, points=points).channel(channel)
            except NoTrigger as e:
                raise CheckFailed(channel, kind, None, 0, 0, f"no signal / no trigger: {e}") from e
            if kind in ("runts", "outside") and tr.clipped:
                raise CheckFailed(channel, kind, None, 0, 0, _CLIPPED)
            try:
                if kind == "gaps":
                    # the record is centred on the trigger: its ends hold no edges when the signal's
                    # half-period is longer than half the record, which is not a dropout
                    finder_args.setdefault("include_ends", False)
                events = getattr(tr.find, kind)(**finder_args)
            except UnusableSignal as e:
                raise CheckFailed(channel, kind, None, 0, 0, f"no usable signal: {e}") from e
            if events:
                n = len(events)
                first = ", ".join(format_eng(ev.time, "s") for ev in events[:5])
                where = f" (capture {i} of {captures})" if captures > 1 else ""
                raise CheckFailed(channel, kind, n, 0, 0,
                                  f"{n} event{'s' if n != 1 else ''}, first at t = {first} from the trigger{where}")
        return CheckResult(channel, kind, 0, 0, 0)

    @_held
    def check_mask(self, channel: int, reference, *, tol_v: float, tol_t: float | None = None, start: float | None = None,
                   stop: float | None = None, points: int | None = None, timeout_s: float = 5.0) -> "CheckResult":
        """Pass/fail: a fresh capture of `channel` stays within `tol_v` and `tol_t` (s; default one sample) of a good one.

            scope.check_mask(1, "golden/startup.npz", tol_v=0.1, tol_t=2e-6)

        `reference`: the file of a saved capture, a Capture or a Trace. Both are laid over each other at the trigger. The value
        of the result is the margin in volts. Raises CheckFailed when the waveform is outside, clipped or not there, and
        ValueError when the two cannot be compared. `last_mask` keeps the details, and its `svg()` is the picture."""
        self.last_mask = None
        good = load_reference(reference, channel)               # before anything is asked of the scope
        if not self._is_live():
            raise DsoError(self._not_live_reason())
        if not self.channel(channel).enabled:
            raise ValueError(f"CH{channel} is off; enable it before checking it")
        try:
            trace = self.capture(timeout_s=timeout_s, points=points).channel(channel)
        except NoTrigger as e:
            raise CheckFailed(channel, "mask margin", None, 0, math.inf, f"no signal / no trigger: {e}") from e
        result = self.last_mask = compare(trace, good, tol_v=tol_v, tol_t=tol_t, start=start, stop=stop)
        if not result.passed:
            auto = "; the trigger is on auto, so this may not be where the signal crosses its level" \
                if result.margin is not None and self.trigger.sweep == "auto" else ""
            raise CheckFailed(channel, "mask margin", result.margin, 0, math.inf, result.reason + auto)
        assert result.margin is not None
        return CheckResult(channel, "mask margin", result.margin, 0, math.inf)

    # ---- write / read back / retry ----
    def _apply(self, cmd: str, value, parse: Callable[[str], object], name: str, send: str | None = None,
               *, key: str | None = None):
        """Write, read back, retry dropped writes; warn (or raise in strict mode) if the scope kept another value.

        `key` names an indexed table row (e.g. ':TRIGger:CAN:DATA#2'), whose query and write forms differ.
        """
        payload = send if send is not None else _fmt(value)
        key = key or _KEY_BY_CANON.get(canon(cmd))
        qcmd = _query_cmd(key) if key else cmd + "?"
        before_raw = self.transport.query(qcmd)
        if key is not None:
            self._note(key, before_raw.strip())
        before = parse(before_raw)
        actual = before
        for _ in range(WRITE_RETRIES):
            self.transport.write(_write_cmd(key, payload) if key else f"{cmd} {payload}")
            actual = parse(self.transport.query(qcmd))
            if _close(actual, value):
                return actual
            if not _close(actual, before):
                break                    # the scope changed it, just not to what we asked: snapped/clamped
        if self.strict:
            raise SettingMismatch(name, value, actual)
        log.warning("%s: requested %s, scope kept %s", name, value, actual)
        return actual

    # ---- snapshot / restore ----
    def settings(self, keys: tuple[str, ...] | None = None) -> dict[str, str]:
        """Raw replies for every setting the library can change (see SNAPSHOT_KEYS), or just `keys`
        (e.g. PANEL_KEYS: a restorable snapshot needs them all)."""
        return {_entry_key(self.transport, k): self.transport.query(_query_cmd(k)).strip()
                for k in (SNAPSHOT_KEYS if keys is None else keys)}

    @_held
    def apply_settings(self, snap: dict[str, str]) -> None:
        """Restore a snapshot from settings(). Retries dropped writes; tolerates small snapping.

        A setting that fails does not keep the others from being restored; the first failure is raised at the
        end. A generator that was off goes off before anything else. One that was on is off while its settings
        change, and is only switched on again if all of them were restored."""
        mismatches: list = []
        self.not_restored = mismatches
        failures: list[tuple[str, DsoError]] = []
        in_a_row = 0

        def restore(key: str, want: str, label: str | None = None) -> bool:
            nonlocal in_a_row
            if in_a_row >= _GIVE_UP_AFTER:              # it does not answer at all: each more costs a timeout
                return False
            try:
                done = self._restore_one(key, want, mismatches, label)
            except (ServiceGone, Preempted):
                raise                                   # nothing more gets through
            except DsoError as e:
                failures.append((label or key, e))
                in_a_row += 1
                return False
            in_a_row = 0
            return done

        generator_off = _GEN_SWITCH in snap and not _to_bool(snap[_GEN_SWITCH])
        if generator_off:
            restore(_GEN_SWITCH, snap[_GEN_SWITCH])
        elif self._changes_live_output(snap):
            snap = {_GEN_SWITCH: "ON", **snap}
            restore(_GEN_SWITCH, "OFF")
        for key in SNAPSHOT_KEYS:
            if key == _DEPTH_KEY:       # one entry per modulation type, each written back under its type
                for ek in [k for k in snap if k.startswith(_DEPTH_KEY + "@")]:
                    kind = ek.split("@", 1)[1]
                    if restore(":DDS:MODE:TYPE", kind):
                        restore(key, snap[ek], label=ek)
                continue
            if key not in snap:
                continue
            if key == _GEN_SWITCH and not generator_off and (
                    wrong := [k for k, *_ in (*failures, *mismatches) if k.startswith(":DDS")]):
                log.warning("the generator was not switched on again: %s could not be restored", ", ".join(wrong))
                continue
            restore(key, snap[key])
        for key, e in failures:
            log.warning("restore %s failed: %s", key, e)
        if failures:
            raise failures[0][1]
        for key, want, got in mismatches:
            log.warning("restore %s: wanted %s, scope is at %s", key, want, got)
        if mismatches and self.strict:
            key, want, got = mismatches[0]
            raise SettingMismatch(f"restore {key}", want, got)

    def _changes_live_output(self, snap: dict[str, str]) -> bool:
        """The generator is on, and restoring `snap` would change one of its settings. If that cannot be read: yes."""
        wanted = {k: v for k, v in snap.items() if k.startswith(":DDS") and k != _GEN_SWITCH}
        if not wanted:
            return False
        try:
            if not _to_bool(self.transport.query(_query_cmd(_GEN_SWITCH))):
                return False
            for key, want in wanted.items():
                key, _, kind = key.partition("@")       # a depth is only the one of its modulation type
                if kind and not _same_reply(self.transport.query(_query_cmd(":DDS:MODE:TYPE")), kind):
                    return True
                if not _same_reply(self.transport.query(_query_cmd(key)).strip(), want):
                    return True
            return False
        except (ServiceGone, Preempted):
            raise
        except DsoError:
            return True

    def _restore_one(self, key: str, want: str, mismatches: list, label: str | None = None) -> bool:
        got = self.transport.query(_query_cmd(key)).strip()
        for _ in range(WRITE_RETRIES):
            if _same_reply(got, want):
                return True
            self.transport.write(_write_cmd(key, want))
            got = self.transport.query(_query_cmd(key)).strip()
        if _same_reply(got, want):
            return True
        mismatches.append((label or key, want, got))
        return False

    @_held_cm
    @contextmanager
    def preserved(self, *, but_not: str | None = None) -> Iterator["Scope"]:
        """Run the block, then restore every setting it changed - even if the block raised.

        Old values are recorded just before the library first changes each setting (plus settings that
        change as a side effect), so only touched settings are queried and restored. Writes made with
        scope.raw() are tracked too, if the command is one of the settings of settings(). Not restored: the
        memory depth set with scope.raw() (capture(points=) puts it back by itself), and anything written
        directly on scope.transport.

        `but_not`: settings whose command begins with this stay as the block left them (":DDS": a generator that was on
        before is then not switched on again).
        """
        journal: dict[str, str] = {}
        self._journals.append(journal)

        def drop() -> None:   # by identity: equal (e.g. empty) journals must not be confused
            self._journals[:] = [j for j in self._journals if j is not journal]
            for key in [k for k in journal if but_not is not None and k.startswith(but_not)]:
                del journal[key]

        try:
            yield self
        except BaseException:
            drop()
            try:
                self.apply_settings(journal)
            except Exception as e:  # noqa: BLE001 - never mask the original error
                log.warning("could not restore scope settings after an error: %s", e)
            raise
        else:
            drop()
            self.apply_settings(journal)
