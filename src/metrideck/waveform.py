"""Waveform transfer (PRIVate:WAVeform:DATA:ALL?), sample decoding, and the Trace/Capture model."""
from __future__ import annotations

import csv
import logging
import math
import os
import struct
import time
from dataclasses import dataclass, field
from typing import Callable
from datetime import datetime
from pathlib import Path

import numpy as np

from . import analysis
from . import hardware as hw
from .errors import NoTrigger, ProtocolError, ScopeTimeout

_log = logging.getLogger("metrideck")
_META = struct.Struct("cc16x7s7s7s7scccc9s6s9x9s6s10x")   # 99 bytes at header[29:128]


def _f(b: bytes) -> float:
    try:
        return float(b.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return math.nan


@dataclass(frozen=True)
class Meta:
    running: bool
    triggered: bool          # always 0 on firmware 3.0.0 - don't rely on it
    vdiv: tuple[float, float, float, float]
    enabled: tuple[bool, bool, bool, bool]
    srate: float


@dataclass(frozen=True)
class PacketHeader:
    length: int
    total: int
    offset: int
    meta: Meta | None
    empty: bool = False


def parse_meta(raw: bytes) -> Meta:
    if len(raw) != _META.size:
        raise ProtocolError(f"waveform metadata is {len(raw)} bytes, expected {_META.size}")
    f = _META.unpack(raw)
    enabled = tuple(c == b"1" for c in f[6:10])
    srate = _f(f[10])
    if not srate > 0:
        raise ProtocolError(f"bad sample rate in waveform metadata: {f[10]!r}")
    return Meta(running=f[0] == b"1", triggered=f[1] == b"1",
                vdiv=tuple(_f(v) for v in f[2:6]), enabled=enabled, srate=srate)  # type: ignore[arg-type]


def parse_header(pkt: bytes) -> PacketHeader:
    if pkt[:2] != b"#9" or not pkt[2:11].isdigit():
        raise ProtocolError(f"not a waveform packet: {pkt[:32]!r}")
    if pkt[2:11] == hw.EMPTY_PACKET_LEN_FIELD:
        return PacketHeader(0, 0, 0, None, empty=True)
    if len(pkt) < hw.HEADER_LEN or not pkt[11:29].isdigit():
        raise ProtocolError(f"truncated waveform packet ({len(pkt)} bytes): {pkt[:32]!r}")
    length, total, offset = int(pkt[2:11]), int(pkt[11:20]), int(pkt[20:29])
    if length != len(pkt):
        raise ProtocolError(f"packet says {length} bytes but {len(pkt)} arrived")
    meta = parse_meta(pkt[29:hw.HEADER_LEN]) if offset == 0 else None
    return PacketHeader(length, total, offset, meta)


PACKET_S = 0.15            # seconds per 4000-byte packet on the real unit (about 26 kB/s)
MAX_TAIL_PACKETS = 2 * max(hw.DEPTHS) // hw.PACKET_PAYLOAD + 10   # an abandoned 2 x 4M transfer, and some


def transfer_budget_s(total: int) -> float:
    """Automatic time limit for a whole transfer of `total` bytes once its first packet has arrived."""
    return 1.5 * math.ceil(total / hw.PACKET_PAYLOAD) * PACKET_S + 10.0


def read_transfer(t, max_packets: int | None = None, timeout_s: float = 5.0, *,
                  progress: Callable[[int, int], None] | None = None, stall_s: float = 10.0,
                  transfer_s: float | None = None, state: dict | None = None,
                  check_cancel: Callable[[], None] | None = None) -> tuple[Meta, bytes]:
    """Read one complete waveform transfer.

    Discards packets until one at offset 0 starts a transfer (the tail of an abandoned read), polls through
    empty packets (no data yet), and raises NoTrigger if no data arrives within `timeout_s`. Once data flows:
    ScopeTimeout if no data packet arrives for `stall_s` s, or the transfer takes longer than `transfer_s`
    (default `transfer_budget_s(total)`). `progress(done_bytes, total_bytes)` is called after every packet.
    `max_packets` (None = from the transfer's size) caps the data packets read.
    `state`, if given, gets "pending": True while the scope may be part-way through a transfer we started
    reading (a query in flight, or data received and not finished) - the caller then drains it.
    """
    st = state if state is not None else {}
    st["pending"] = False
    tail_logged = False
    deadline = time.monotonic() + timeout_s
    meta: Meta | None = None
    buf = bytearray()
    total = got = 0
    data_packets = 0
    in_transfer = 0
    last_data: float | None = None
    end_by: float | None = None
    limit_s = 0.0
    budget: int | None = max_packets
    while True:
        if check_cancel is not None:
            check_cancel()
        was_pending = st["pending"]
        st["pending"] = True                     # a query in flight may move the scope's transfer cursor
        t.write(hw.WAVEFORM_QUERY)
        pkt = t.read_raw()
        h = parse_header(pkt)
        st["pending"] = was_pending or not h.empty
        now = time.monotonic()
        if last_data is not None and now - last_data > stall_s:
            raise ScopeTimeout(f"waveform transfer stalled: no data for {now - last_data:.1f} s "
                               f"({got} of {total} bytes)")
        if end_by is not None and now > end_by:
            raise ScopeTimeout(f"waveform transfer took over {limit_s:.0f} s ({got} of {total} bytes)")
        if h.empty:
            if last_data is None and now > deadline:
                raise NoTrigger(f"no waveform data within {timeout_s:g} s (no trigger?)")
            time.sleep(0.03)
            continue
        data_packets += 1
        if max_packets is not None and data_packets > max_packets:
            raise ProtocolError(f"waveform transfer did not complete within {max_packets} packets")
        payload = pkt[hw.HEADER_LEN:]
        if h.offset == 0:
            meta, total, got = h.meta, h.total, 0
            buf = bytearray(total)
            in_transfer = 0
            if max_packets is None:
                budget = math.ceil(total / hw.PACKET_PAYLOAD) + 2
            limit_s = transfer_s if transfer_s is not None else transfer_budget_s(total)
            end_by = now + limit_s
        elif meta is None:
            if max_packets is None and data_packets > MAX_TAIL_PACKETS:
                raise ProtocolError(f"no transfer start after {data_packets} packets")
            if not tail_logged:
                tail_logged = True
                _log.info("discarding the rest of an earlier, abandoned waveform transfer (%d bytes)", h.total)
            deadline = now + timeout_s     # the trigger wait starts once the old tail is through
            continue          # tail of an abandoned transfer: discard
        last_data = now
        in_transfer += 1
        if max_packets is None and budget is not None and in_transfer > budget:
            raise ProtocolError(f"waveform transfer did not complete within {budget} packets")
        if h.offset != got or h.total != total:      # else the missing part would be zeros in the record
            raise ProtocolError(f"waveform packet at {h.offset} of {h.total} where {got} of {total} was due "
                                "(a packet is missing or came twice)")
        if h.offset + len(payload) > total:
            raise ProtocolError(f"packet at {h.offset}+{len(payload)} overruns transfer of {total}")
        buf[h.offset:h.offset + len(payload)] = payload
        got += len(payload)
        if progress is not None:
            progress(got, total)
        if got >= total:
            assert meta is not None
            st["pending"] = False
            return meta, bytes(buf)


def drain_transfer(t, stall_s: float = 10.0) -> int:
    """Read and discard the rest of a transfer that was abandoned part-way. Returns the packets read.

    The scope keeps its place in an unfinished transfer, even across a depth change, and a run-cycle in that
    state leaves it sending only empty packets until that transfer's depth is set again and run-cycled (it
    then resumes); reopening USB is no reliable cure (docs/hardware-notes.md section 8). Reading the rest recovers it cleanly, also after a depth change:
    this reads until a packet reaches its own total.
    """
    n = 0
    last = time.monotonic()
    while True:
        t.write(hw.WAVEFORM_QUERY)
        pkt = t.read_raw()
        h = parse_header(pkt)
        now = time.monotonic()
        if h.empty:
            if now - last > stall_s:
                raise ScopeTimeout(f"abandoned waveform transfer did not finish (no data for {stall_s:g} s)")
            time.sleep(0.03)
            continue
        last = now
        n += 1
        if h.offset + len(pkt) - hw.HEADER_LEN >= h.total:
            return n


def deinterleave(data: bytes, enabled: tuple[bool, ...]) -> dict[int, np.ndarray]:
    chans = [i + 1 for i, on in enumerate(enabled) if on]
    if not chans:
        raise ProtocolError("waveform metadata says no channel is enabled")
    a = np.frombuffer(data, dtype=np.int8)
    n = len(chans)
    if len(chans) == 1:
        return {chans[0]: a.copy()}
    if len(a) % (hw.BLOCK * n):
        raise ProtocolError(f"{len(a)} samples can't be split into {n} channels of {hw.BLOCK}-sample blocks")
    blocks = a.reshape(-1, n, hw.BLOCK)
    return {ch: blocks[:, k, :].ravel().copy() for k, ch in enumerate(chans)}


def counts_to_volts(counts: np.ndarray, vdiv: float, offset: float) -> np.ndarray:
    """volts = count * vdiv / 25 - offset (offset sign verified on hardware)."""
    return counts.astype(float) * vdiv / hw.COUNTS_PER_DIV - offset


@dataclass
class Trace:
    channel: int
    volts: np.ndarray
    srate: float
    vdiv: float
    offset: float
    trigger_offset: int | None = None     # trigger sample; None = the middle sample (set on windows)
    sample_resolution: float | None = None  # volts per count for instruments with independent scaling
    unit: str = "V"                       # what `volts` (and the envelope) measure
    # min/max records: (minimum, maximum) per sample; `volts` then holds their midpoint
    envelope: tuple[np.ndarray, np.ndarray] | None = None
    # the values of the lowest and highest sample the instrument can send, where its decoder knows them
    rails: tuple[float, float] | None = None
    clipped_input: bool = False           # made from a trace that is clipped (a math channel)

    @property
    def count(self) -> float:
        """One ADC count, in the trace's unit."""
        if self.sample_resolution is not None:
            return self.sample_resolution
        return self.vdiv / hw.COUNTS_PER_DIV

    @property
    def time(self) -> np.ndarray:
        """Seconds from the first sample."""
        return np.arange(len(self.volts)) / self.srate

    @property
    def trigger_index(self) -> int:
        """Sample index of the trigger point. For Hantek records this defaults to the middle sample. The horizontal position only moves
        the screen view, not the data sent over USB (docs/hardware-notes.md section 11). A window cut from a
        longer trace keeps the original trigger (which may then lie outside it)."""
        return len(self.volts) // 2 if self.trigger_offset is None else self.trigger_offset

    @property
    def time_from_trigger(self) -> np.ndarray:
        """Seconds relative to the trigger point (negative = before the trigger)."""
        return (np.arange(len(self.volts)) - self.trigger_index) / self.srate

    @property
    def clipped(self) -> bool:
        """Whether the signal reaches an end of the range of its samples: `rails` where the decoder gave them, else the
        rails of the Hantek ADC. A Hantek sample is never beyond a rail: if one is, the scale is not from the scope but
        estimated by an importer, and says nothing. A math channel is clipped if a trace it is made from is."""
        if self.clipped_input:
            return True
        if self.rails is not None and self.unit == "V":
            v, half = self._finite_volts(), (self.sample_resolution or 0.0) / 2
            return bool(len(v) and (v.min() <= self.rails[0] + half or v.max() >= self.rails[1] - half))
        if self.sample_resolution is not None or self.unit != "V" or not self.vdiv or self.vdiv <= 0:
            return False
        step = self.vdiv / hw.COUNTS_PER_DIV
        hi = hw.ADC_MAX * step - self.offset
        lo = hw.ADC_MIN * step - self.offset
        v = self._finite_volts()
        if not len(v):
            return False
        return bool(abs(v.max() - hi) <= step / 2 or abs(v.min() - lo) <= step / 2)

    def _finite_volts(self) -> np.ndarray:
        """Finite samples only; fast-path returns `self.volts` when all samples are finite."""
        v = self.volts
        if np.isfinite(v).all():
            return v
        return v[np.isfinite(v)]

    # ---- voltage measurements (always defined) ----
    def vmax(self) -> float:
        v = self._finite_volts()
        return float(v.max()) if len(v) else float("nan")

    def vmin(self) -> float:
        v = self._finite_volts()
        return float(v.min()) if len(v) else float("nan")

    def vpp(self) -> float:
        return self.vmax() - self.vmin()

    def mean(self) -> float:
        v = self._finite_volts()
        return float(v.mean()) if len(v) else float("nan")

    def rms(self) -> float:
        v = self._finite_volts()
        return float(np.sqrt(np.mean(v.astype(float) ** 2))) if len(v) else float("nan")

    # ---- time measurements (None = unmeasurable / no signal) ----
    def _edges(self):
        """Rising/falling midpoint crossings with 10% hysteresis. None if the trace is flat."""
        try:
            return analysis.edges(self.volts, count=self.count)
        except ValueError:
            return None

    def period(self) -> float | None:
        e = self._edges()
        if e is None or len(e[0]) < 2:
            return None
        return float(np.mean(np.diff(e[0]))) / self.srate

    def freq(self) -> float | None:
        p = self.period()
        return None if not p else 1.0 / p

    def duty(self) -> float | None:
        e = self._edges()
        if e is None or len(e[0]) < 2:
            return None
        r, f = e
        j = np.searchsorted(f, r[:-1], side="right")
        ok = j < len(f)
        ok[ok] &= f[j[ok]] < r[1:][ok]
        if not ok.any():
            return None
        a, b = r[:-1][ok], r[1:][ok]
        return 100.0 * float(np.mean((f[j[ok]] - a) / (b - a)))

    def rise_time(self) -> float | None:
        """Median 10-90 % rise time over all rising edges, between the levels the signal rests at (overshoot and
        spikes do not count, see `analysis.swing_levels`)."""
        return self._edge_time(rising=True)

    def fall_time(self) -> float | None:
        """Median 10-90 % fall time over all falling edges.

        The mirror image of `rise_time`: from the last sample at/above 90 % before the edge to the first
        sample at/below 10 % after it."""
        return self._edge_time(rising=False)

    def _edge_time(self, rising: bool) -> float | None:
        """The median time over the edges from 10 % to 90 % of the swing (falling: 90 % to 10 %). An edge that the
        start or the end of the record cuts off is left out, and so is one that turns back before it is through;
        None if no other is there.

        The 10/90 % levels are compared in the trace's own dtype (math F4): a float32 trace keeps main's
        threshold membership - the level is rounded to float32, not the samples promoted past it."""
        if self._edges() is None:
            return None
        v, _ = analysis.trim_nonfinite(self.volts, self.trigger_index)
        lo, hi = analysis.swing_levels(v)
        band = analysis.DEFAULT_HYSTERESIS * (hi - lo) / 2
        rise, fall = analysis._edges_at(v, (lo + hi) / 2 + band, (lo + hi) / 2 - band)
        edges = rise if rising else fall
        if len(edges) == 0:
            return None
        l10, l90 = lo + 0.1 * (hi - lo), lo + 0.9 * (hi - lo)
        dtype = self.volts.dtype
        if dtype != np.dtype(float) and np.issubdtype(dtype, np.floating):
            l10 = float(np.asarray(l10, dtype=dtype))     # math F4: round the level, keep main's membership
            l90 = float(np.asarray(l90, dtype=dtype))
        if rising:
            below = np.flatnonzero(v <= l10)      # start: last sample at/below 10 % at or before the edge
            k = np.searchsorted(below, edges, side="right") - 1
            a, whole = below[np.maximum(k, 0)], k >= 0
            above = np.flatnonzero(v >= l90)      # end: first sample at/above 90 % at or after the edge
            m = np.searchsorted(above, edges, side="left")
            b, whole = above[np.minimum(m, len(above) - 1)], whole & (m < len(above))
        else:
            above = np.flatnonzero(v >= l90)      # start: last sample at/above 90 % at or before the edge
            k = np.searchsorted(above, edges, side="right") - 1
            a, whole = above[np.maximum(k, 0)], k >= 0
            below = np.flatnonzero(v <= l10)      # end: first sample at/below 10 % at or after the edge
            m = np.searchsorted(below, edges, side="left")
            b, whole = below[np.minimum(m, len(below) - 1)], whole & (m < len(below))
        turns = np.sort(np.concatenate([rise, fall]))     # from start to end there must be this edge and no other
        whole &= np.searchsorted(turns, b, side="right") - np.searchsorted(turns, a, side="right") == 1
        return float(np.median((b - a)[whole] / self.srate)) if whole.any() else None

    # ---- analysis (see analysis.py) ----
    @property
    def find(self) -> "_Find":
        """Event finders: trace.find.pulses(width_lt=...), .gaps, .runts, .outside, .period_outliers."""
        return _Find(self)

    @property
    def stats(self) -> "_Stats":
        """Cycle statistics: trace.stats.periods(), .widths(), .duty(), .cycles(), .histogram()."""
        return _Stats(self)

    def spectrum(self, window: str = "hann", unit: str = "dBV") -> analysis.Spectrum:
        """Amplitude spectrum of a voltage trace (every `unit` choice here is a voltage one)."""
        if self.unit != "V":
            what = "dimensionless" if not self.unit else f"in {self.unit}"
            raise ValueError(f"A spectrum (dBV, Vrms or V) is only for voltage traces (this trace is {what})")
        return analysis.spectrum(self.volts, self.srate, window=window, unit=unit)

    def mask(self, reference, *, tol_v: float, tol_t: float | None = None, start: float | None = None,
             stop: float | None = None):
        """Does this trace stay within `tol_v` and `tol_t` (s; default one sample) of a good one? `reference`: a trace, a
        capture or the file of one (then its channel of the same number). Both are laid over each other at the trigger.
        `start` and `stop`: judge only this part, in s from the trigger. A `mask.MaskResult`, with `passed` and `margin`.
        ValueError: the two cannot be compared."""
        from .mask import compare, load_reference

        return compare(self, load_reference(reference, self.channel), tol_v=tol_v, tol_t=tol_t, start=start, stop=stop)

    def window(self, at, before: float, after: float) -> "Trace":
        """The part of the trace from `before` s before to `after` s after `at` (an Event, or seconds from the
        trigger). Keeps the sample rate and the trigger reference; clipped to the record."""
        t = at.time if isinstance(at, analysis.Event) else float(at)
        centre = self.trigger_index + int(round(t * self.srate))
        a = max(0, centre - int(round(before * self.srate)))
        b = min(len(self.volts), centre + int(round(after * self.srate)) + 1)
        if a >= b:
            raise ValueError(f"window at {t:g} s lies outside the record")
        envelope = None if self.envelope is None else (self.envelope[0][a:b].copy(), self.envelope[1][a:b].copy())
        return Trace(self.channel, self.volts[a:b].copy(), self.srate, self.vdiv, self.offset,
                     trigger_offset=self.trigger_index - a, sample_resolution=self.sample_resolution,
                     unit=self.unit, envelope=envelope, rails=self.rails,
                     clipped_input=self.clipped_input)


class _Find:
    """trace.find: the analysis finders with the trace's samples, sample rate, trigger and ADC count."""

    def __init__(self, tr: Trace):
        self._t = tr

    def _args(self, edge_based: bool = True):
        t = self._t
        kw = {"trigger_index": t.trigger_index}
        if edge_based:
            kw["count"] = t.count
        return t.volts, t.srate, kw

    def pulses(self, **kw) -> list[analysis.Event]:
        v, sr, c = self._args()
        return analysis.pulses(v, sr, **c, **kw)

    def gaps(self, **kw) -> list[analysis.Event]:
        v, sr, c = self._args()
        return analysis.gaps(v, sr, **c, **kw)

    def period_outliers(self, **kw) -> list[analysis.Event]:
        v, sr, c = self._args()
        return analysis.period_outliers(v, sr, **c, **kw)

    def runts(self, **kw) -> list[analysis.Event]:
        v, sr, c = self._args()
        return analysis.runts(v, sr, **c, **kw)

    def outside(self, **kw) -> list[analysis.Event]:
        v, sr, c = self._args()
        return analysis.outside(v, sr, **c, **kw)


class _Stats:
    """trace.stats: per-cycle statistics of the trace."""

    def __init__(self, tr: Trace):
        self._t = tr

    def cycles(self, level: float | None = None) -> analysis.Cycles:
        return analysis.cycles(self._t.volts, self._t.srate, level=level, count=self._t.count)

    def periods(self, level: float | None = None) -> analysis.Stats:
        """Period statistics; std and pk_pk are the RMS and peak-to-peak period jitter."""
        return analysis.describe(self.cycles(level).period)

    def widths(self, polarity: str = "positive", level: float | None = None) -> analysis.Stats:
        if polarity not in ("positive", "negative"):
            raise ValueError(f"polarity must be 'positive' or 'negative', not {polarity!r}")
        c = self.cycles(level)
        return analysis.describe(c.high_width if polarity == "positive" else c.low_width)

    def duty(self, level: float | None = None) -> analysis.Stats:
        return analysis.describe(self.cycles(level).duty)

    def histogram(self, bins: int | None = None):
        """(bin edges, counts); default one bin per ADC count."""
        return analysis.histogram(self._t.volts, bins=bins, count=None if bins else self._t.count)


@dataclass
class Capture:
    traces: dict[int, Trace]
    triggered: bool
    timestamp: datetime = field(default_factory=lambda: datetime.now().astimezone())
    fresh: bool | None = True   # False: frozen frame. None: older file with no freshness information.

    @property
    def freshness_label(self) -> str:
        return {True: "Fresh acquisition", False: "Frozen frame", None: "Freshness unknown"}[self.fresh]

    def _get(self, ch: int) -> Trace:
        if ch not in self.traces:
            have = ", ".join(f"CH{c}" for c in sorted(self.traces)) or "none"
            raise KeyError(f"CH{ch} was not captured (captured: {have}); enable it before capturing")
        return self.traces[ch]

    @property
    def ch1(self) -> Trace:
        return self._get(1)

    @property
    def ch2(self) -> Trace:
        return self._get(2)

    @property
    def ch3(self) -> Trace:
        return self._get(3)

    @property
    def ch4(self) -> Trace:
        return self._get(4)

    def channel(self, n: int) -> Trace:
        return self._get(n)

    @property
    def points(self) -> int:
        """Samples per channel."""
        return len(next(iter(self.traces.values())).volts) if self.traces else 0

    def save(self, path) -> None:
        arrs: dict[str, object] = {"triggered": self.triggered, "timestamp": self.timestamp.isoformat(),
                                   "channels": np.array(sorted(self.traces))}
        if self.fresh is not None:
            arrs["fresh"] = self.fresh
        for ch, tr in self.traces.items():
            arrs[f"ch{ch}_volts"] = tr.volts
            arrs[f"ch{ch}_meta"] = np.array([tr.srate, tr.vdiv, tr.offset, tr.trigger_index])
            if tr.sample_resolution is not None:
                arrs[f"ch{ch}_sample_resolution"] = tr.sample_resolution
            if tr.rails is not None:
                arrs[f"ch{ch}_rails"] = np.array(tr.rails, dtype=float)
            # only when they say something: a plain voltage capture keeps the arrays it always had
            if tr.unit != "V":
                arrs[f"ch{ch}_unit"] = np.array(tr.unit)
            if tr.envelope is not None:
                arrs[f"ch{ch}_env_min"], arrs[f"ch{ch}_env_max"] = tr.envelope
        target = Path(path)
        if target.suffix != ".npz":                         # as numpy does with a name
            target = target.with_name(target.name + ".npz")
        # Beside it, then into place: a full disk or a Ctrl+C must not cost the capture that was there.
        half = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        try:
            with open(half, "wb") as fh:
                np.savez_compressed(fh, **arrs)
            os.replace(half, target)
        except BaseException:
            half.unlink(missing_ok=True)
            raise

    @classmethod
    def load(cls, path) -> "Capture":
        with np.load(Path(path), allow_pickle=False) as z:   # the zip must be closed: it keeps the file locked
            traces = {}
            for ch in z["channels"].tolist():
                meta = z[f"ch{ch}_meta"].tolist()
                srate, vdiv, offset = meta[:3]
                volts = z[f"ch{ch}_volts"]
                trig = int(meta[3]) if len(meta) > 3 else None      # older files: the middle sample
                resolution_key = f"ch{ch}_sample_resolution"
                unit_key, min_key, max_key = f"ch{ch}_unit", f"ch{ch}_env_min", f"ch{ch}_env_max"
                if (min_key in z) != (max_key in z):
                    have, lack = (min_key, max_key) if min_key in z else (max_key, min_key)
                    raise ValueError(f"channel {ch} has only half of its min/max envelope ({have} is in the "
                                     f"file, {lack} is not): the file is damaged")
                traces[int(ch)] = Trace(int(ch), volts, srate, vdiv, offset,
                                        trigger_offset=None if trig == len(volts) // 2 else trig,
                                        sample_resolution=float(z[resolution_key]) if resolution_key in z else None,
                                        unit=str(z[unit_key]) if unit_key in z else "V",
                                        envelope=(z[min_key], z[max_key]) if min_key in z else None,
                                        rails=tuple(z[f"ch{ch}_rails"].tolist()) if f"ch{ch}_rails" in z else None)
            fresh = z["fresh"].item() if "fresh" in z else None
            if fresh is not None and not isinstance(fresh, bool):
                raise ValueError("capture freshness must be a boolean")
            return cls(traces, bool(z["triggered"]), datetime.fromisoformat(str(z["timestamp"])), fresh=fresh)

    CSV_MAX_ROWS = 1_000_000

    def to_csv(self, path, force: bool = False) -> None:
        """One row per sample. Refuses more than 1 000 000 rows unless force=True (a deep capture as CSV is
        hundreds of MB; save() writes a compressed .npz instead).

        The time column is relative to the trigger (0 at the trigger), like every other time reference in the
        library (the events, the plot and the report): the CSV and the PNG of one capture agree. A channel that is
        not in volts has its unit in its heading: "ch2 (A)". A min/max record has two more columns, "ch1_min" and
        "ch1_max": its value is the middle between them. There is one time column, so channels with another
        sample rate or trigger position are refused.
        """
        rows = {len(tr.volts) for tr in self.traces.values()}
        if len(rows) != 1:
            raise ValueError("a CSV needs channels of the same length" if rows else "the capture has no channels")
        if self.points > self.CSV_MAX_ROWS and not force:
            raise ValueError(f"{self.points} rows is more than {self.CSV_MAX_ROWS} for a CSV; use save() for an "
                             f".npz, or to_csv(..., force=True)")
        chans = sorted(self.traces)
        first = self.traces[chans[0]]
        for c in chans[1:]:
            if (self.traces[c].srate, self.traces[c].trigger_index) != (first.srate, first.trigger_index):
                raise ValueError(f"CH{c} has another sample rate or trigger position than CH{chans[0]}, and a CSV has "
                                 "one time column: write one file per channel, or use save() for an .npz")
        with open(Path(path), "w", newline="") as fh:
            w = csv.writer(fh)
            names, cols = ["time_from_trigger"], []
            for c in chans:
                tr = self.traces[c]
                unit = "" if tr.unit == "V" else f" ({tr.unit})"
                for side, values in (("", tr.volts), *zip(("_min", "_max"), tr.envelope or ())):
                    names.append(f"ch{c}{side}{unit}")
                    cols.append(values)
            w.writerow(names)
            for i, t in enumerate(first.time_from_trigger):
                w.writerow([f"{t:.12g}"] + [f"{col[i]:.9g}" for col in cols])

    PLOT_MAX_PAIRS = 20_000

    def plot(self, path) -> None:
        """PNG of every trace against time from the trigger. Long records are drawn as per-block min/max
        (at most 20 000 pairs), which keeps glitches visible and plotting fast. A min/max trace's envelope
        is a filled band behind its midpoint line."""
        try:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
        except ImportError as e:
            raise ImportError("plotting needs matplotlib: pip install metrideck[plot]") from e
        chans = sorted(self.traces)
        fig, axes = plt.subplots(len(chans), 1, figsize=(10, 3 * len(chans)), sharex=True, squeeze=False)
        colors = {1: "#d4a017", 2: "#1f9bd4"}
        for ax, ch in zip(axes[:, 0], chans):
            tr = self.traces[ch]
            if tr.envelope is not None:
                bt, lo, hi = _decimate_band(tr.time_from_trigger, *tr.envelope, self.PLOT_MAX_PAIRS)
                ax.fill_between(bt * 1e3, lo, hi, color=colors.get(ch, "k"), alpha=0.3, lw=0)
            t, v = _decimate(tr.time_from_trigger, tr.volts, self.PLOT_MAX_PAIRS)
            ax.plot(t * 1e3, v, color=colors.get(ch, "k"), lw=1)
            f = tr.freq()
            ax.set_title(f"CH{ch}: " + (f"{f:.4g} Hz, " if f else "") + f"{tr.vpp():.3g} {tr.unit}pp")
            ax.set_ylabel(f"CH{ch} ({tr.unit})")
            ax.grid(alpha=0.3)
        axes[-1, 0].set_xlabel("time from trigger (ms)")
        title = f"{self.timestamp:%Y-%m-%d %H:%M:%S}" + ("" if self.triggered else "  (not triggered)")
        if self.fresh is not True:
            title += f"  ({self.freshness_label})"
        fig.suptitle(title)
        fig.tight_layout()
        fig.savefig(Path(path), dpi=110)
        plt.close(fig)


def _decimate(t: np.ndarray, v: np.ndarray, pairs: int) -> tuple[np.ndarray, np.ndarray]:
    """At most `pairs` (min, max) pairs, in time order within each block."""
    if len(v) <= 2 * pairs:
        return t, v
    k = math.ceil(len(v) / pairs)
    m = len(v) // k
    blocks = v[: m * k].reshape(m, k)
    lo_i, hi_i = blocks.argmin(axis=1), blocks.argmax(axis=1)
    first = np.minimum(lo_i, hi_i)
    second = np.maximum(lo_i, hi_i)
    base = np.arange(m) * k
    idx = np.empty(2 * m, dtype=np.int64)
    idx[0::2], idx[1::2] = base + first, base + second
    return t[idx], v[idx]


def _decimate_band(t: np.ndarray, lo: np.ndarray, hi: np.ndarray,
                   points: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """An envelope in at most `points` blocks, each as wide as the extremes inside it."""
    if len(t) <= points:
        return t, lo, hi
    starts = np.arange(0, len(t), math.ceil(len(t) / points))
    return t[starts], np.minimum.reduceat(lo, starts), np.maximum.reduceat(hi, starts)


def build_capture(meta: Meta, data: bytes, offsets: dict[int, float], triggered: bool) -> Capture:
    counts = deinterleave(data, meta.enabled)
    traces = {ch: Trace(ch, counts_to_volts(c, meta.vdiv[ch - 1], offsets.get(ch, 0.0)), meta.srate,
                        meta.vdiv[ch - 1], offsets.get(ch, 0.0))
              for ch, c in counts.items()}
    return Capture(traces, triggered)
