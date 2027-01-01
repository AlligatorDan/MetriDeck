"""Pure-Python LAN/TCP SCPI driver for Rigol DHO800/DHO900 12-bit oscilloscopes.

Implements the `WaveformSource` capability protocol with zero Qt dependencies:
- Parses Rigol's 10-field comma-separated `:WAV:PRE?` preamble
  (`format,type,points,count,xinc,xorig,xref,yinc,yorig,yref`) for both 8-bit (`BYTE`) and
  12-bit HD (`WORD`, little-endian `uint16`) modes.
- Performs chunked 1-based inclusive `:WAV:STAR` / `:WAV:STOP` / `:WAV:DATA?` reads respecting
  Rigol's ~250 KB transfer chunk ceiling over raw TCP (default port 5555).
- Includes `FakeRigolDHO` answering exact Rigol DHO SCPI + binary IEEE-488.2 blocks.
"""
from __future__ import annotations

import contextlib
import logging
import math
import re
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from ...errors import ProtocolError
from ...transport import FakeScpiTransport, Transport
from ...units import NOT_A_NUMBER
from ...waveform import Capture, Trace
from .base import ScpiScopeBase, parse_scpi_bool, parse_scpi_float
from .siglent_hd import _ieee_block, _synth_waveform

log = logging.getLogger(__name__)

DEFAULT_WORD_CHUNK = 125_000   # 125k x 2 B = 250 KB (Rigol transfer buffer limit)
DEFAULT_BYTE_CHUNK = 250_000   # 250k x 1 B = 250 KB
RIGOL_DEPTHS: tuple[str, ...] = ("AUTO", "1k", "10k", "100k", "1M", "10M", "25M")


@dataclass(frozen=True)
class RigolPreamble:
    """Decoded 10-field Rigol `:WAV:PRE?` preamble."""

    fmt: int           # 0 = BYTE, 1 = WORD, 2 = ASC
    acq_type: int      # 0 = NORM, 1 = MAX, 2 = RAW
    points: int
    count: int
    xinc: float        # seconds per sample
    xorig: float       # time of sample 0 relative to trigger (seconds)
    xref: float        # horizontal reference index
    yinc: float        # volts per ADC count
    yorig: float       # vertical origin offset in ADC counts
    yref: float        # vertical reference code (e.g. 127 for BYTE, 32768 for WORD)


def parse_rigol_preamble(reply: str) -> RigolPreamble:
    """Parse Rigol's 10-field comma-separated `:WAV:PRE?` reply."""
    parts = [p.strip() for p in str(reply or "").strip().split(",") if p.strip()]
    if len(parts) < 10:
        raise ProtocolError(f"Rigol :WAV:PRE? expected 10 comma fields, got {len(parts)} ({reply!r})")
    try:
        fmt = int(float(parts[0]))
        acq_type = int(float(parts[1]))
        points = int(float(parts[2]))
        count = int(float(parts[3]))
        xinc = float(parts[4])
        xorig = float(parts[5])
        xref = float(parts[6])
        yinc = float(parts[7])
        yorig = float(parts[8])
        yref = float(parts[9])
    except ValueError as e:
        raise ProtocolError(f"invalid numeric value in Rigol :WAV:PRE? {reply!r}") from e
    if fmt not in (0, 1):
        raise ProtocolError(f"unsupported Rigol waveform format {fmt!r} (expected 0=BYTE or 1=WORD)")
    if not all(abs(value) < NOT_A_NUMBER for value in (xinc, xorig, xref, yinc, yorig, yref)):      # NaN too
        raise ProtocolError(f"Rigol :WAV:PRE? without a usable scale: {reply!r}")
    if not (math.isfinite(xinc) and xinc > 0):
        raise ProtocolError(f"invalid Rigol preamble xinc={xinc!r}")
    if not (math.isfinite(yinc) and yinc > 0):
        raise ProtocolError(f"invalid Rigol preamble yinc={yinc!r}")
    return RigolPreamble(
        fmt=fmt,
        acq_type=acq_type,
        points=points,
        count=count,
        xinc=xinc,
        xorig=xorig,
        xref=xref,
        yinc=yinc,
        yorig=yorig,
        yref=yref,
    )


def decode_rigol_samples(raw: bytes, pre: RigolPreamble) -> np.ndarray:
    """Convert Rigol `BYTE` (`uint8`) or `WORD` (`uint16` little-endian) samples to volts."""
    if pre.fmt == 1:
        if len(raw) % 2:
            raise ProtocolError(f"odd number of bytes ({len(raw)}) for 16-bit Rigol samples")
        codes = np.frombuffer(raw, dtype="<u2").astype(np.float64)
    else:
        codes = np.frombuffer(raw, dtype=np.uint8).astype(np.float64)
    return (codes - pre.yorig - pre.yref) * pre.yinc


def rigol_rails(pre: RigolPreamble) -> tuple[float, float]:
    """The values of the lowest and highest sample of this format, in volts: a signal that reaches one of them is
    clipped. The top of a `WORD` is the highest step of a left-aligned 12-bit converter. From the format alone, not
    yet checked on a real scope."""
    high = 65520 if pre.fmt == 1 else 255
    return (0 - pre.yorig - pre.yref) * pre.yinc, (high - pre.yorig - pre.yref) * pre.yinc


class RigolDHO(ScpiScopeBase):
    """Pure-Python LAN/TCP driver for Rigol DHO800 / DHO900 12-bit oscilloscopes (default TCP port 5555)."""

    model_id = "rigol-dho800"
    display_name = "Rigol DHO804 / DHO900"
    default_port = 5555
    idn_match = r"(?i)RIGOL.*DHO[89][0-9]{2}"
    channel_count = 4
    memory_depths = RIGOL_DEPTHS

    def __init__(
        self,
        transport: Transport,
        *,
        channel_count: int = 4,
        model_id: str | None = None,
        display_name: str | None = None,
        verify_idn: bool = False,
        chunk_points: int | None = None,
    ) -> None:
        if model_id is not None:
            self.model_id = model_id
        if display_name is not None:
            self.display_name = display_name
        self._chunk_points_override = None if chunk_points is None else max(500, int(chunk_points))
        super().__init__(transport, channel_count=channel_count, verify_idn=verify_idn)

    @classmethod
    def open(
        cls,
        endpoint: str | None = None,
        *,
        channel_count: int = 4,
        model_id: str | None = None,
        display_name: str | None = None,
        fake: bool = False,
        timeout_ms: int = 5000,
        options: dict[str, Any] | None = None,
        instrument_id: str | None = None,
    ) -> "RigolDHO":
        if fake:
            return FakeRigolDHO.create_driver(
                channel_count=channel_count,
                model_id=model_id or ("rigol-dho802" if channel_count == 2 else "rigol-dho800"),
                display_name=display_name or ("Rigol DHO802" if channel_count == 2 else "Rigol DHO804 / DHO900"),
            )
        opts = dict(options or {})
        skip_idn = bool(opts.get("skip_idn_check", False))
        tr, follow_service = cls._open_transport(
            endpoint, timeout_ms=timeout_ms, options=opts, instrument_id=instrument_id, model=model_id)
        try:
            scope = cls(
                tr,
                channel_count=channel_count,
                model_id=model_id or ("rigol-dho802" if channel_count == 2 else "rigol-dho800"),
                display_name=display_name or ("Rigol DHO802" if channel_count == 2 else "Rigol DHO804 / DHO900"),
                verify_idn=not skip_idn,
                chunk_points=opts.get("chunk_points"),
            )
            follow_service(scope)
            return scope
        except BaseException:
            tr.close()
            raise

    # ---- Channel, timebase & trigger controls ----------------------------------------------------
    def channel_enabled(self, channel: int) -> bool:
        ch = self._check_channel(channel)
        return parse_scpi_bool(self.transport.query(f":CHAN{ch}:DISP?"))

    def set_channel(
        self,
        channel: int,
        *,
        enabled: bool | None = None,
        vdiv: float | None = None,
        offset: float | None = None,
        coupling: Literal["DC", "AC", "GND"] | None = None,
        probe: float | None = None,
        bwlimit: Literal["OFF", "20M", "FULL"] | None = None,
    ) -> None:
        ch = self._check_channel(channel)
        if enabled is not None:
            self.transport.write(f":CHAN{ch}:DISP {'ON' if enabled else 'OFF'}")
        if probe is not None:
            p = float(probe)
            if not (math.isfinite(p) and p > 0):
                raise ValueError(f"probe attenuation must be positive, got {probe!r}")
            self.transport.write(f":CHAN{ch}:PROB {p:g}")
        if vdiv is not None:
            v = float(vdiv)
            if not (math.isfinite(v) and v > 0):
                raise ValueError(f"vdiv must be positive, got {vdiv!r}")
            self.transport.write(f":CHAN{ch}:SCAL {v:.6g}")
        if offset is not None:
            o = float(offset)
            if not math.isfinite(o):
                raise ValueError(f"offset must be finite, got {offset!r}")
            self.transport.write(f":CHAN{ch}:OFFS {o:.6g}")
        if coupling is not None:
            coup = str(coupling).strip().upper()
            if coup not in ("DC", "AC", "GND"):
                raise ValueError(f"coupling must be DC, AC, or GND, got {coupling!r}")
            self.transport.write(f":CHAN{ch}:COUP {coup}")
        if bwlimit is not None:
            bw = str(bwlimit).strip().upper()
            if bw == "FULL":
                bw = "OFF"
            if bw not in ("OFF", "20M"):
                raise ValueError(f"bwlimit must be OFF/FULL or 20M, got {bwlimit!r}")
            self.transport.write(f":CHAN{ch}:BWL {bw}")

    def set_timebase(self, s_per_div: float, *, delay_s: float | None = None) -> None:
        tb = float(s_per_div)
        if not (math.isfinite(tb) and tb > 0):
            raise ValueError(f"timebase must be positive, got {s_per_div!r}")
        self.transport.write(f":TIM:MAIN:SCAL {tb:.6g}")
        if delay_s is not None:
            d = float(delay_s)
            if not math.isfinite(d):
                raise ValueError(f"timebase delay must be finite, got {delay_s!r}")
            self.transport.write(f":TIM:MAIN:OFFS {d:.6g}")

    def set_memory_depth(self, depth: str | int) -> None:
        token = str(depth).strip()
        if not token:
            raise ValueError("memory depth must not be empty")
        self.transport.write(f":ACQ:MDEP {token}")

    def set_trigger(
        self,
        *,
        source: str | int | None = None,
        slope: Literal["POS", "NEG", "RFAL"] | str | None = None,
        level: float | None = None,
        mode: Literal["AUTO", "NORM", "SING"] | str | None = None,
    ) -> None:
        if source is not None:
            src = str(source).strip().upper()
            if m := re.fullmatch(r"(?:CHANNEL|CHAN|CH|C)?([1-9])", src):
                src = f"CHAN{self._check_channel(int(m.group(1)))}"
            self.transport.write(f":TRIG:EDGE:SOUR {src}")
        if slope is not None:
            sl = str(slope).strip().upper()
            mapped = {"RISING": "POS", "POS": "POS", "FALLING": "NEG", "NEG": "NEG", "ALTERNATE": "RFAL", "RFAL": "RFAL"}.get(sl)
            if mapped is None:
                raise ValueError(f"invalid trigger slope {slope!r}")
            self.transport.write(f":TRIG:EDGE:SLOP {mapped}")
        if level is not None:
            lv = float(level)
            if not math.isfinite(lv):
                raise ValueError(f"trigger level must be finite, got {level!r}")
            self.transport.write(f":TRIG:EDGE:LEV {lv:.6g}")
        if mode is not None:
            m = str(mode).strip().upper()
            mapped_m = {"AUTO": "AUTO", "NORMAL": "NORM", "NORM": "NORM", "SINGLE": "SING", "SING": "SING"}.get(m)
            if mapped_m is None:
                raise ValueError(f"invalid trigger mode {mode!r}")
            self.transport.write(f":TRIG:SWE {mapped_m}")

    def run(self) -> None:
        self.transport.write(":RUN")

    def stop(self) -> None:
        self.transport.write(":STOP")

    def single(self) -> None:
        self.transport.write(":SING")

    def auto(self) -> None:
        self.transport.write(":AUT")

    # ---- Waveform acquisition --------------------------------------------------------------------
    def capture(
        self,
        channels: list[int] | tuple[int, ...] | None = None,
        *,
        depth: int | None = None,
        mode: Literal["NORM", "RAW"] | None = None,
        form: Literal["WORD", "BYTE"] = "WORD",
    ) -> Capture:
        """Acquire enabled (or requested) channels via Rigol `:WAV:PRE?` + chunked `:WAV:DATA?`.

        - Defaults to `mode="RAW"` for full-record captures (`depth=None`, stopping & restoring run state)
          and `mode="NORM"` when a fast/thinned `depth` is requested (M1, H1).
        - Holds the service lock across the entire capture sequence when remote (H5).
        - Caps chunk sizes below `RemoteScpiTransport.max_payload_bytes` (C1).
        - When `depth` is smaller than the transferred record, thins evenly across the full time window
          instead of truncating the front of the record (H1).
        """
        depth = self._check_depth(depth)
        wf_mode = (
            ("NORM" if (depth is not None and int(depth) <= 4000) else "RAW")
            if mode is None
            else str(mode).strip().upper()
        )
        wf_form = str(form).strip().upper()
        if wf_mode not in ("NORM", "RAW"):
            raise ValueError(f"mode must be 'NORM' or 'RAW', got {mode!r}")
        if wf_form not in ("WORD", "BYTE"):
            raise ValueError(f"form must be 'WORD' or 'BYTE', got {form!r}")

        max_payload = getattr(self.transport, "max_payload_bytes", None)

        with self._hold_session():
            wanted = self._wanted_channels(channels)
            triggered, fresh, running = self._acquisition(":TRIG:STAT?", ("WAIT",))
            # the memory can only be read while it is stopped, and several channels have to come from the same record
            freeze = (self._stopped(":STOP", ":RUN") if running and (wf_mode == "RAW" or len(wanted) > 1)
                      else contextlib.nullcontext())

            with freeze:
                traces: dict[int, Trace] = {}
                for ch in wanted:
                    self.transport.write(f":WAV:SOUR CHAN{ch}")
                    self.transport.write(f":WAV:MODE {wf_mode}")
                    self.transport.write(f":WAV:FORM {wf_form}")
                    pre = parse_rigol_preamble(self.transport.query(":WAV:PRE?"))
                    total_pts = pre.points
                    if total_pts <= 0:
                        raise ProtocolError(f"{self.display_name} CH{ch} reported 0 waveform points")

                    bytes_per_pt = 2 if pre.fmt == 1 else 1             # what it sends, not what it was asked for
                    chunk_size = self._chunk_points_override or (DEFAULT_WORD_CHUNK if pre.fmt == 1 else DEFAULT_BYTE_CHUNK)
                    if isinstance(max_payload, int) and max_payload > 0:
                        chunk_size = min(chunk_size, max(500, (max_payload - 64) // bytes_per_pt))

                    vdiv = parse_scpi_float(self.transport.query(f":CHAN{ch}:SCAL?"), what=f"CH{ch} scale")
                    voff = parse_scpi_float(self.transport.query(f":CHAN{ch}:OFFS?"), what=f"CH{ch} offset")

                    chunks: list[bytes] = []
                    start_1b = 1
                    while start_1b <= total_pts:
                        stop_1b = min(total_pts, start_1b + chunk_size - 1)
                        self.transport.write(f":WAV:STAR {start_1b}")
                        self.transport.write(f":WAV:STOP {stop_1b}")
                        part = self._query_binary(":WAV:DATA?")
                        if len(part) % bytes_per_pt:
                            raise ProtocolError(f"{self.display_name} CH{ch} sent half a sample at "
                                                f"{start_1b}..{stop_1b} ({len(part)} bytes)")
                        got_pts = len(part) // bytes_per_pt
                        if got_pts <= 0:
                            raise ProtocolError(
                                f"{self.display_name} CH{ch} returned empty/short chunk at {start_1b}..{stop_1b} "
                                f"(got {len(part)} bytes)"
                            )
                        chunks.append(part)
                        start_1b += got_pts

                    volts = decode_rigol_samples(b"".join(chunks), pre)
                    if len(volts) < total_pts:
                        raise ProtocolError(
                            f"{self.display_name} CH{ch} truncated transfer: got {len(volts)} of {total_pts} points"
                        )
                    volts = volts[:total_pts]
                    srate = 1.0 / pre.xinc
                    trig_idx = int(round(-pre.xorig / pre.xinc + pre.xref))

                    # Thin evenly across the full record when depth < total_pts (preserves full window & trigger)
                    if depth is not None and int(depth) > 0 and len(volts) > int(depth):
                        step = max(1, math.ceil(len(volts) / int(depth)))
                        if step > 1:
                            volts = volts[::step]
                            srate /= step
                            trig_idx = int(round(trig_idx / step))

                    traces[ch] = Trace(
                        channel=ch,
                        volts=volts,
                        srate=srate,
                        vdiv=vdiv,
                        offset=voff,
                        trigger_offset=trig_idx,
                        sample_resolution=pre.yinc,
                        rails=rigol_rails(pre),
                    )

                return Capture(traces=traces, triggered=triggered, fresh=fresh)

    def settings(self) -> dict[str, str]:
        """Snapshot key scope settings in the standard MetriDeck settings dict format."""
        out: dict[str, str] = {"Model": self.display_name}
        with self._hold_session():
            self._read_setting(out, ":TIMebase:SCALe", ":TIM:MAIN:SCAL?", parse_scpi_float)
            self._read_setting(out, ":ACQuire:MDEPth", ":ACQ:MDEP?")
            self._read_setting(out, ":TRIGger:TYPE", ":TRIG:MODE?")         # its word for the kind of trigger
            self._read_setting(out, ":TRIGger:EDGE:SOURce", ":TRIG:EDGE:SOUR?")
            self._read_setting(out, ":TRIGger:EDGE:SLOPe", ":TRIG:EDGE:SLOP?")
            self._read_setting(out, ":TRIGger:EDGE:LEVel", ":TRIG:EDGE:LEV?", parse_scpi_float)
            self._read_setting(out, ":TRIGger:MODE", ":TRIG:SWE?")
            for ch in range(1, self.channel_count + 1):
                key, name = f":CHANnel{ch}", f":CHAN{ch}"
                self._read_setting(out, f"{key}:DISPlay", f"{name}:DISP?",
                                   lambda reply: "ON" if parse_scpi_bool(reply) else "OFF")
                if out.get(f"{key}:DISPlay") == "ON":
                    self._read_setting(out, f"{key}:SCALe", f"{name}:SCAL?", parse_scpi_float)
                    self._read_setting(out, f"{key}:OFFSet", f"{name}:OFFS?", parse_scpi_float)
                    self._read_setting(out, f"{key}:COUPling", f"{name}:COUP?")
                    self._read_setting(out, f"{key}:PROBe", f"{name}:PROB?", parse_scpi_float)
        return out


# ---- Deterministic Offline Simulator (`FakeRigolDHO`) --------------------------------------------

class FakeRigolDHO:
    """Deterministic in-memory Rigol DHO800/DHO900 SCPI simulator (direct or over loopback TCP)."""

    def __init__(
        self,
        *,
        channel_count: int = 4,
        points: int = 4000,
        model_name: str | None = None,
    ) -> None:
        self.channel_count = int(channel_count)
        self.model_name = model_name or ("DHO802" if self.channel_count == 2 else "DHO804")
        self.points = int(points)
        self.timebase = 500e-6
        self.delay = 0.0
        self.mdepth = "10k"
        self.trig_source = "CHAN1"
        self.trig_slope = "POS"
        self.trig_level = 0.0
        self.trig_sweep = "AUTO"
        self.running = True
        self.unknown: list[str] = []
        self.wf_source = 1
        self.wf_mode = "NORM"
        self.wf_form = "WORD"
        self.wf_start = 1
        self.wf_stop = points
        self.ch_state: dict[int, dict[str, Any]] = {
            ch: {
                "on": ch <= 2,
                "vdiv": 1.0,
                "offset": 0.0,
                "coupling": "DC",
                "probe": 1.0,
                "bwl": "OFF",
            }
            for ch in range(1, self.channel_count + 1)
        }

    def _srate(self) -> float:
        return self.points / (10.0 * self.timebase)

    def _preamble_for(self, ch: int) -> RigolPreamble:
        st = self.ch_state[ch]
        is_word = self.wf_form == "WORD"
        xinc = 1.0 / self._srate()
        xorig = -(self.points / 2.0) * xinc + self.delay
        vdiv = float(st["vdiv"])
        # 8 vertical divisions across full scale: 12-bit left-aligned WORD uses 65536 codes (yref=32768)
        yref = 32768.0 if is_word else 128.0
        codes_per_div = 6400.0 if is_word else 25.0
        yinc = vdiv / codes_per_div
        yorig = float(st["offset"]) / yinc
        return RigolPreamble(
            fmt=1 if is_word else 0,
            acq_type=2 if self.wf_mode == "RAW" else 0,
            points=self.points,
            count=1,
            xinc=xinc,
            xorig=xorig,
            xref=0.0,
            yinc=yinc,
            yorig=yorig,
            yref=yref,
        )

    def _raw_samples_for(self, ch: int, pre: RigolPreamble) -> bytes:
        volts = _synth_waveform(ch, self.points, 1.0 / pre.xinc)
        codes = np.round(volts / pre.yinc + pre.yorig + pre.yref)
        if pre.fmt == 1:
            arr = np.clip(codes, 0, 65535).astype("<u2")
        else:
            arr = np.clip(codes, 0, 255).astype(np.uint8)
        a = max(0, self.wf_start - 1)
        b = min(self.points, self.wf_stop)
        return arr[a:b].tobytes()

    def handle(self, cmd: str) -> str | bytes | None:
        text = cmd.strip()
        upper = text.upper()
        if upper == "*IDN?":
            return f"RIGOL TECHNOLOGIES,{self.model_name},DHO8SIM0001,00.01.02-fake"
        if upper.startswith(":WAV:SOUR "):
            tok = text.split()[-1].upper().replace("CHAN", "").replace("CH", "")
            self.wf_source = int(tok)
            return None
        if upper.startswith(":WAV:MODE "):
            self.wf_mode = text.split()[-1].upper()
            return None
        if upper.startswith(":WAV:FORM "):
            self.wf_form = text.split()[-1].upper()
            return None
        if upper.startswith(":WAV:STAR "):
            self.wf_start = int(float(text.split()[-1]))
            return None
        if upper.startswith(":WAV:STOP "):
            self.wf_stop = int(float(text.split()[-1]))
            return None
        if upper == ":WAV:PRE?":
            p = self._preamble_for(self.wf_source)
            return (
                f"{p.fmt},{p.acq_type},{p.points},{p.count},"
                f"{p.xinc:.8E},{p.xorig:.8E},{p.xref:g},"
                f"{p.yinc:.8E},{p.yorig:.6E},{p.yref:g}"
            )
        if upper == ":WAV:DATA?":
            pre = self._preamble_for(self.wf_source)
            return _ieee_block(self._raw_samples_for(self.wf_source, pre))

        if upper == ":TIM:MAIN:SCAL?":
            return f"{self.timebase:.6E}"
        if upper.startswith(":TIM:MAIN:SCAL "):
            self.timebase = float(text.split()[-1])
            return None
        if upper.startswith(":TIM:MAIN:OFFS "):
            self.delay = float(text.split()[-1])
            return None
        if upper == ":ACQ:MDEP?":
            return self.mdepth
        if upper.startswith(":ACQ:MDEP "):
            self.mdepth = text.split()[-1]
            return None
        if upper == ":TRIG:STAT?":
            return "TD" if self.running else "STOP"
        if upper == ":RUN":
            self.running = True
            return None
        if upper == ":STOP":
            self.running = False
            return None
        if upper == ":SING":
            self.trig_sweep = "SING"
            return None
        if upper == ":AUT":
            self.timebase = 500e-6
            return None
        if upper == ":TRIG:MODE?":
            return "EDGE"
        if upper == ":TRIG:EDGE:SOUR?":
            return self.trig_source
        if upper.startswith(":TRIG:EDGE:SOUR "):
            self.trig_source = text.split()[-1].upper()
            return None
        if upper == ":TRIG:EDGE:SLOP?":
            return self.trig_slope
        if upper.startswith(":TRIG:EDGE:SLOP "):
            self.trig_slope = text.split()[-1].upper()
            return None
        if upper == ":TRIG:EDGE:LEV?":
            return f"{self.trig_level:.4E}"
        if upper.startswith(":TRIG:EDGE:LEV "):
            self.trig_level = float(text.split()[-1])
            return None
        if upper == ":TRIG:SWE?":
            return self.trig_sweep
        if upper.startswith(":TRIG:SWE "):
            self.trig_sweep = text.split()[-1].upper()
            return None

        for ch in range(1, self.channel_count + 1):
            pref = f":CHAN{ch}:"
            if upper.startswith(pref):
                rest = text[len(pref):]
                ru = rest.upper()
                st = self.ch_state[ch]
                if ru == "DISP?":
                    return "1" if st["on"] else "0"
                if ru.startswith("DISP "):
                    st["on"] = ru.split()[-1] in ("ON", "1")
                    return None
                if ru == "SCAL?":
                    return f"{st['vdiv']:.6E}"
                if ru.startswith("SCAL "):
                    st["vdiv"] = float(rest.split()[-1])
                    return None
                if ru == "OFFS?":
                    return f"{st['offset']:.6E}"
                if ru.startswith("OFFS "):
                    st["offset"] = float(rest.split()[-1])
                    return None
                if ru == "COUP?":
                    return st["coupling"]
                if ru.startswith("COUP "):
                    st["coupling"] = rest.split()[-1].upper()
                    return None
                if ru == "PROB?":
                    return f"{st['probe']:.4E}"
                if ru.startswith("PROB "):
                    st["probe"] = float(rest.split()[-1])
                    return None
                if ru == "BWL?":
                    return st["bwl"]
                if ru.startswith("BWL "):
                    st["bwl"] = rest.split()[-1].upper()
                    return None

        # As on the scope: a question it does not know gets no answer. `unknown` lets a test see a misspelt command.
        self.unknown.append(text)
        log.warning("the simulated %s does not know %r", self.model_name, text)
        return None

    @classmethod
    def create_driver(
        cls,
        *,
        channel_count: int = 4,
        points: int = 4000,
        chunk_points: int = 1000,
        model_id: str | None = None,
        display_name: str | None = None,
    ) -> RigolDHO:
        sim = cls(channel_count=channel_count, points=points)
        tr = FakeScpiTransport(sim.handle, resource_name=f"fake://{model_id or 'rigol-dho800'}")
        drv = RigolDHO(
            tr,
            channel_count=channel_count,
            model_id=model_id or ("rigol-dho802" if channel_count == 2 else "rigol-dho800"),
            display_name=display_name or ("Rigol DHO802" if channel_count == 2 else "Rigol DHO804 / DHO900"),
            verify_idn=True,
            chunk_points=chunk_points,
        )
        drv._fake_sim = sim  # type: ignore[attr-defined]
        return drv
