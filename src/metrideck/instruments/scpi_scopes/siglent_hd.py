"""Pure-Python LAN/TCP SCPI driver for Siglent HD oscilloscopes (SDS800X HD / 1000X HD / 2000X HD / 3000X HD / 7000A).

Implements the `WaveformSource` capability protocol with zero Qt dependencies:
- Decodes Siglent's 346-byte binary `WAVEDESC` preamble (`:WAVeform:PREamble?`) for both 8-bit (`BYTE`)
  and 12-bit HD (`WORD`, little- or big-endian) transfers.
- Performs chunked `:WAVeform:STARt` / `:WAVeform:POINt` / `:WAVeform:DATA?` reads so deep memory
  captures transfer reliably over raw TCP (default port 5025) without socket timeouts.
- Includes `FakeSiglentHD` answering exact Siglent SCPI 2.0 + binary `WAVEDESC` / IEEE-488.2 blocks.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

from ...errors import DsoError, ProtocolError
from ...transport import FakeScpiTransport, Transport
from ...waveform import Capture, Trace
from .base import ScpiScopeBase, open_scope_transport, parse_scpi_bool, parse_scpi_float

WAVEDESC_LEN = 346
DEFAULT_CHUNK_POINTS = 200_000
SIGLENT_TIMEBASES: tuple[float, ...] = (
    1e-9, 2e-9, 5e-9,
    10e-9, 20e-9, 50e-9,
    100e-9, 200e-9, 500e-9,
    1e-6, 2e-6, 5e-6,
    10e-6, 20e-6, 50e-6,
    100e-6, 200e-6, 500e-6,
    1e-3, 2e-3, 5e-3,
    10e-3, 20e-3, 50e-3,
    100e-3, 200e-3, 500e-3,
    1.0, 2.0, 5.0, 10.0,
)
SIGLENT_VDIVS: tuple[float, ...] = (
    500e-6, 1e-3, 2e-3, 5e-3,
    10e-3, 20e-3, 50e-3,
    100e-3, 200e-3, 500e-3,
    1.0, 2.0, 5.0, 10.0,
)
SIGLENT_DEPTHS: tuple[str, ...] = ("10k", "100k", "1M", "10M", "25M", "50M")


@dataclass(frozen=True)
class WaveDesc:
    """Decoded fields from Siglent's 346-byte `WAVEDESC` binary waveform descriptor."""

    comm_type: int           # 0 = BYTE (int8), 1 = WORD (int16)
    comm_order: int          # 0 = big-endian (HIFIRST), 1 = little-endian (LOFIRST)
    points: int              # wave_array_count
    first_point: int
    sparsing: int
    vdiv: float              # vertical_gain (V/div)
    voffset: float           # vertical_offset (V)
    code_per_div: float      # ADC counts per division (e.g. 30.0 for 8-bit, 7680.0 for 12-bit WORD)
    adc_bit: int             # 8, 10, or 12
    horiz_interval: float    # dt (seconds per sample)
    horiz_offset: float      # trigger delay / t0 (seconds)
    probe: float             # probe attenuation factor


def parse_wavedesc(raw: bytes) -> WaveDesc:
    """Parse a 346-byte Siglent `WAVEDESC` binary descriptor into a `WaveDesc`."""
    idx = raw.find(b"WAVEDESC")
    if idx > 0:
        raw = raw[idx:]
    if len(raw) < WAVEDESC_LEN:
        raise ProtocolError(f"Siglent WAVEDESC too short: got {len(raw)} bytes, expected >= {WAVEDESC_LEN}")

    # comm_order @ offset 34 determines byte order (0 = big-endian HIFIRST, 1 = little-endian LOFIRST)
    order_le = struct.unpack_from("<H", raw, 34)[0]
    order_be = struct.unpack_from(">H", raw, 34)[0]
    if order_le == 0 and order_be == 0:
        endian = ">"
    elif order_le == 1:
        endian = "<"
    else:
        endian = "<" if struct.unpack_from("<H", raw, 32)[0] in (0, 1) else ">"

    comm_type = struct.unpack_from(f"{endian}H", raw, 32)[0]
    comm_order = struct.unpack_from(f"{endian}H", raw, 34)[0]
    if comm_type not in (0, 1):
        raise ProtocolError(f"unsupported Siglent WAVEDESC comm_type={comm_type!r}")
    points = struct.unpack_from(f"{endian}I", raw, 116)[0]
    first_point = struct.unpack_from(f"{endian}i", raw, 132)[0]
    sparsing = max(1, struct.unpack_from(f"{endian}i", raw, 136)[0])
    vdiv = float(struct.unpack_from(f"{endian}f", raw, 156)[0])
    voffset = float(struct.unpack_from(f"{endian}f", raw, 160)[0])
    code_per_div = float(struct.unpack_from(f"{endian}f", raw, 164)[0])
    adc_bit = int(struct.unpack_from(f"{endian}H", raw, 172)[0]) or (12 if comm_type == 1 else 8)
    horiz_interval = float(struct.unpack_from(f"{endian}f", raw, 176)[0])
    horiz_offset = float(struct.unpack_from(f"{endian}d", raw, 180)[0])
    probe = float(struct.unpack_from(f"{endian}f", raw, 328)[0])
    if not (math.isfinite(probe) and probe > 0):
        probe = 1.0
    if not (math.isfinite(code_per_div) and code_per_div > 0):
        code_per_div = 7680.0 if comm_type == 1 else 30.0
    if not (math.isfinite(horiz_interval) and horiz_interval > 0):
        raise ProtocolError(f"invalid Siglent WAVEDESC horiz_interval={horiz_interval!r}")
    if not (math.isfinite(vdiv) and vdiv > 0):
        raise ProtocolError(f"invalid Siglent WAVEDESC vertical_gain={vdiv!r}")

    return WaveDesc(
        comm_type=comm_type,
        comm_order=comm_order,
        points=int(points),
        first_point=int(first_point),
        sparsing=int(sparsing),
        vdiv=vdiv,
        voffset=voffset if math.isfinite(voffset) else 0.0,
        code_per_div=code_per_div,
        adc_bit=adc_bit,
        horiz_interval=horiz_interval,
        horiz_offset=horiz_offset if math.isfinite(horiz_offset) else 0.0,
        probe=probe,
    )


def pack_wavedesc(desc: WaveDesc) -> bytes:
    """Serialize a `WaveDesc` into a valid 346-byte Siglent `WAVEDESC` binary descriptor."""
    buf = bytearray(WAVEDESC_LEN)
    buf[0:8] = b"WAVEDESC"
    endian = "<" if desc.comm_order == 1 else ">"
    struct.pack_into(f"{endian}H", buf, 32, desc.comm_type)
    struct.pack_into(f"{endian}H", buf, 34, desc.comm_order)
    struct.pack_into(f"{endian}I", buf, 116, max(0, int(desc.points)))
    struct.pack_into(f"{endian}i", buf, 132, int(desc.first_point))
    struct.pack_into(f"{endian}i", buf, 136, max(1, int(desc.sparsing)))
    struct.pack_into(f"{endian}f", buf, 156, float(desc.vdiv))
    struct.pack_into(f"{endian}f", buf, 160, float(desc.voffset))
    struct.pack_into(f"{endian}f", buf, 164, float(desc.code_per_div))
    struct.pack_into(f"{endian}H", buf, 172, int(desc.adc_bit))
    struct.pack_into(f"{endian}f", buf, 176, float(desc.horiz_interval))
    struct.pack_into(f"{endian}d", buf, 180, float(desc.horiz_offset))
    struct.pack_into(f"{endian}f", buf, 328, float(desc.probe))
    return bytes(buf)


def decode_siglent_samples(raw: bytes, desc: WaveDesc) -> np.ndarray:
    """Convert raw `BYTE` (`int8`) or `WORD` (`int16`) Siglent samples to volts (`float64`).

    Per Siglent's HD programming manual (`main_desc()`), `WAVEDESC` stores pre-probe `vdiv` and
    `voffset` alongside `probe`, so both are scaled by `desc.probe`.
    """
    if desc.comm_type == 1:
        dtype = np.dtype("<i2" if desc.comm_order == 1 else ">i2")
        if len(raw) % 2:
            raw = raw[:-1]
    else:
        dtype = np.dtype("i1")
    codes = np.frombuffer(raw, dtype=dtype).astype(np.float64)
    eff_vdiv = desc.vdiv * desc.probe
    eff_voffset = desc.voffset * desc.probe
    return codes * (eff_vdiv / desc.code_per_div) - eff_voffset


class SiglentHD(ScpiScopeBase):
    """Pure-Python LAN/TCP driver for Siglent HD oscilloscopes (SDS800X HD / 1000X HD / 2000X HD / 3000X HD)."""

    model_id = "siglent-sds800x-hd"
    display_name = "Siglent SDS804X HD"
    default_port = 5025
    idn_match = r"(?i)Siglent.*SDS(8[0-2][24]X|1[12]0[24]X|2[0-9]{2}[24]X|3[0-9]{2}4X|7[0-9]{3})"
    channel_count = 4

    def __init__(
        self,
        transport: Transport,
        *,
        channel_count: int = 4,
        model_id: str | None = None,
        display_name: str | None = None,
        verify_idn: bool = False,
        chunk_points: int = DEFAULT_CHUNK_POINTS,
    ) -> None:
        if model_id is not None:
            self.model_id = model_id
        if display_name is not None:
            self.display_name = display_name
        self._chunk_points = max(1000, int(chunk_points))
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
    ) -> "SiglentHD":
        if fake:
            return FakeSiglentHD.create_driver(
                channel_count=channel_count,
                model_id=model_id or ("siglent-sds802x-hd" if channel_count == 2 else "siglent-sds800x-hd"),
                display_name=display_name or ("Siglent SDS802X HD" if channel_count == 2 else "Siglent SDS804X HD"),
            )
        opts = dict(options or {})
        skip_idn = bool(opts.get("skip_idn_check", False))
        tr = open_scope_transport(
            endpoint,
            default_port=cls.default_port,
            timeout_ms=timeout_ms,
            options=opts,
            instrument_id=instrument_id,
        )
        try:
            return cls(
                tr,
                channel_count=channel_count,
                model_id=model_id or ("siglent-sds802x-hd" if channel_count == 2 else "siglent-sds800x-hd"),
                display_name=display_name or ("Siglent SDS802X HD" if channel_count == 2 else "Siglent SDS804X HD"),
                verify_idn=not skip_idn,
                chunk_points=int(opts.get("chunk_points", DEFAULT_CHUNK_POINTS)),
            )
        except BaseException:
            tr.close()
            raise

    # ---- Channel, timebase & trigger controls ----------------------------------------------------
    def channel_enabled(self, channel: int) -> bool:
        ch = self._check_channel(channel)
        return parse_scpi_bool(self.transport.query(f":CHANnel{ch}:SWITch?"))

    def set_channel(
        self,
        channel: int,
        *,
        enabled: bool | None = None,
        vdiv: float | None = None,
        offset: float | None = None,
        coupling: Literal["DC", "AC", "GND"] | None = None,
        probe: float | None = None,
        bwlimit: Literal["FULL", "20M"] | None = None,
    ) -> None:
        ch = self._check_channel(channel)
        if enabled is not None:
            self.transport.write(f":CHANnel{ch}:SWITch {'ON' if enabled else 'OFF'}")
        if probe is not None:
            p = float(probe)
            if not (math.isfinite(p) and p > 0):
                raise ValueError(f"probe attenuation must be positive, got {probe!r}")
            self.transport.write(f":CHANnel{ch}:PROBe VALue,{p:g}")
        if vdiv is not None:
            v = float(vdiv)
            if not (math.isfinite(v) and v > 0):
                raise ValueError(f"vdiv must be positive, got {vdiv!r}")
            self.transport.write(f":CHANnel{ch}:SCALe {v:.6g}")
        if offset is not None:
            o = float(offset)
            if not math.isfinite(o):
                raise ValueError(f"offset must be finite, got {offset!r}")
            self.transport.write(f":CHANnel{ch}:OFFSet {o:.6g}")
        if coupling is not None:
            coup = str(coupling).strip().upper()
            if coup not in ("DC", "AC", "GND"):
                raise ValueError(f"coupling must be DC, AC, or GND, got {coupling!r}")
            self.transport.write(f":CHANnel{ch}:COUPling {coup}")
        if bwlimit is not None:
            bw = str(bwlimit).strip().upper()
            if bw not in ("FULL", "20M"):
                raise ValueError(f"bwlimit must be FULL or 20M, got {bwlimit!r}")
            self.transport.write(f":CHANnel{ch}:BWLimit {bw}")

    def set_timebase(self, s_per_div: float, *, delay_s: float | None = None) -> None:
        tb = float(s_per_div)
        if not (math.isfinite(tb) and tb > 0):
            raise ValueError(f"timebase must be positive, got {s_per_div!r}")
        self.transport.write(f":TIMebase:SCALe {tb:.6g}")
        if delay_s is not None:
            d = float(delay_s)
            if not math.isfinite(d):
                raise ValueError(f"timebase delay must be finite, got {delay_s!r}")
            self.transport.write(f":TIMebase:DELay {d:.6g}")

    def set_memory_depth(self, depth: str | int) -> None:
        token = str(depth).strip()
        if not token:
            raise ValueError("memory depth must not be empty")
        self.transport.write(f":ACQuire:MDEPth {token}")

    def set_trigger(
        self,
        *,
        source: str | int | None = None,
        slope: Literal["RISing", "FALLing", "ALTernate"] | str | None = None,
        level: float | None = None,
        mode: Literal["AUTO", "NORMal", "SINGle"] | str | None = None,
    ) -> None:
        if source is not None:
            src = f"C{int(source)}" if isinstance(source, int) else str(source).strip().upper().replace("CH", "C")
            self.transport.write(f":TRIGger:EDGE:SOURce {src}")
        if slope is not None:
            sl = str(slope).strip().upper()
            mapped = {"RISING": "RISing", "POS": "RISing", "FALLING": "FALLing", "NEG": "FALLing", "ALTERNATE": "ALTernate"}.get(sl)
            if mapped is None:
                raise ValueError(f"invalid trigger slope {slope!r}")
            self.transport.write(f":TRIGger:EDGE:SLOPe {mapped}")
        if level is not None:
            lv = float(level)
            if not math.isfinite(lv):
                raise ValueError(f"trigger level must be finite, got {level!r}")
            self.transport.write(f":TRIGger:EDGE:LEVel {lv:.6g}")
        if mode is not None:
            m = str(mode).strip().upper()
            mapped_m = {"AUTO": "AUTO", "NORMAL": "NORMal", "NORM": "NORMal", "SINGLE": "SINGle", "SING": "SINGle"}.get(m)
            if mapped_m is None:
                raise ValueError(f"invalid trigger mode {mode!r}")
            self.transport.write(f":TRIGger:MODE {mapped_m}")

    def run(self) -> None:
        self.transport.write(":TRIGger:RUN")

    def stop(self) -> None:
        self.transport.write(":TRIGger:STOP")

    def single(self) -> None:
        self.transport.write(":TRIGger:MODE SINGle")

    def auto(self) -> None:
        self.transport.write(":AUToset")

    # ---- Waveform acquisition --------------------------------------------------------------------
    def capture(
        self,
        channels: list[int] | tuple[int, ...] | None = None,
        *,
        depth: int | None = None,
        width: Literal["WORD", "BYTE"] = "WORD",
    ) -> Capture:
        """Acquire enabled (or requested) channels via Siglent `WAVEDESC` + chunked `:WAV:DATA?`.

        - Holds the service lock across the entire multi-command capture sequence when remote (H5).
        - Caps chunk sizes to fit cleanly below `RemoteScpiTransport.max_payload_bytes` (C1).
        - Uses `:WAVeform:INTerval` thinning when `depth < record_points` so the full horizontal
          window is preserved rather than truncated (H1).
        - Freezes acquisition across multi-channel full-record (`depth=None`) reads and restores
          the prior run state afterwards (M1).
        """
        w_mode = str(width).strip().upper()
        if w_mode not in ("WORD", "BYTE"):
            raise ValueError(f"width must be 'WORD' or 'BYTE', got {width!r}")
        bytes_per_pt = 2 if w_mode == "WORD" else 1

        with self._hold_session():
            if channels is None:
                wanted = [ch for ch in range(1, self.channel_count + 1) if self.channel_enabled(ch)]
                if not wanted:
                    raise DsoError(f"{self.display_name}: no channels are enabled")
            else:
                wanted = [self._check_channel(c) for c in channels]

            was_running = False
            triggered = True
            if depth is None:
                try:
                    tstat = self.transport.query(":TRIGger:STATus?").strip().upper()
                    was_running = tstat not in ("STOP", "READY", "")
                    if tstat:
                        triggered = tstat != "AUTO"
                except Exception:  # noqa: BLE001
                    was_running = False
                if was_running:
                    self.transport.write(":TRIGger:STOP")

            try:
                try:
                    tdiv = parse_scpi_float(self.transport.query(":TIMebase:SCALe?"), what="timebase scale")
                except Exception:  # noqa: BLE001
                    tdiv = None

                self.transport.write(f":WAVeform:WIDTh {w_mode}")
                try:
                    max_pts = int(round(parse_scpi_float(self.transport.query(":WAVeform:MAXPoint?"), what="MAXPoint")))
                except Exception:  # noqa: BLE001 - fall back to conservative chunk size
                    max_pts = self._chunk_points
                chunk_size = max(1000, min(self._chunk_points, max_pts))
                max_payload = getattr(self.transport, "max_payload_bytes", None)
                if isinstance(max_payload, int) and max_payload > 0:
                    service_cap = max(1000, (max_payload - 64) // bytes_per_pt)
                    chunk_size = min(chunk_size, service_cap)

                traces: dict[int, Trace] = {}
                for ch in wanted:
                    self.transport.write(f":WAVeform:SOURce C{ch}")
                    self.transport.write(":WAVeform:INTerval 1")
                    self.transport.write(":WAVeform:STARt 0")
                    self.transport.write(":WAVeform:POINt 0")
                    # Keep the INTerval-1 preamble as the authoritative full record count & sample interval
                    # so thinned captures work identically whether firmware reports full or thinned
                    # wave_array_count after :WAVeform:INTerval (N1).
                    desc = parse_wavedesc(self._query_binary(":WAVeform:PREamble?"))
                    if desc.points <= 0:
                        raise ProtocolError(f"{self.display_name} CH{ch} reported 0 waveform points")

                    step = 1
                    if depth is not None and int(depth) > 0 and desc.points > int(depth):
                        step = max(1, math.ceil(desc.points / int(depth)))
                        if step > 1:
                            self.transport.write(f":WAVeform:INTerval {step}")

                    eff_sparsing = max(step, desc.sparsing)
                    total_pts = math.ceil(desc.points / eff_sparsing)
                    if total_pts <= 0:
                        raise ProtocolError(f"{self.display_name} CH{ch} reported 0 waveform points")

                    chunks: list[bytes] = []
                    offset = 0
                    while offset < total_pts:
                        want_n = min(chunk_size, total_pts - offset)
                        self.transport.write(f":WAVeform:STARt {offset}")
                        self.transport.write(f":WAVeform:POINt {want_n}")
                        part = self._query_binary(":WAVeform:DATA?")
                        got_pts = len(part) // (2 if desc.comm_type == 1 else 1)
                        if got_pts <= 0:
                            raise ProtocolError(
                                f"{self.display_name} CH{ch} returned empty/short chunk at offset {offset} "
                                f"(got {len(part)} bytes, expected {want_n} points)"
                            )
                        chunks.append(part)
                        offset += got_pts

                    volts = decode_siglent_samples(b"".join(chunks), desc)
                    if len(volts) < total_pts:
                        raise ProtocolError(
                            f"{self.display_name} CH{ch} truncated transfer: got {len(volts)} of {total_pts} points"
                        )
                    volts = volts[:total_pts]

                    dt_eff = desc.horiz_interval * eff_sparsing
                    srate = 1.0 / dt_eff
                    # Siglent WAVEDESC offset 180 is trigger delay (0 when trigger is centered across 10 divisions):
                    # t[i] = -delay - 5 * tdiv + i * dt_eff  ==>  t = 0 at idx = (5 * tdiv + delay) / dt_eff.
                    span_half_s = 5.0 * tdiv if (tdiv is not None and tdiv > 0) else 0.5 * desc.points * desc.horiz_interval
                    trig_idx = int(round((span_half_s + desc.horiz_offset) / dt_eff))
                    eff_vdiv = desc.vdiv * desc.probe
                    eff_voffset = desc.voffset * desc.probe
                    sample_res = eff_vdiv / desc.code_per_div
                    traces[ch] = Trace(
                        channel=ch,
                        volts=volts,
                        srate=srate,
                        vdiv=eff_vdiv,
                        offset=eff_voffset,
                        trigger_offset=trig_idx,
                        sample_resolution=sample_res,
                    )

                return Capture(traces=traces, triggered=triggered, fresh=True)
            finally:
                if was_running:
                    try:
                        self.transport.write(":TRIGger:RUN")
                    except Exception:  # noqa: BLE001
                        pass

    def settings(self) -> dict[str, str]:
        """Snapshot key scope settings in the standard MetriDeck settings dict format."""
        out: dict[str, str] = {"Model": self.display_name}
        with self._hold_session():
            try:
                out[":TIMebase:SCALe"] = str(parse_scpi_float(self.transport.query(":TIMebase:SCALe?")))
            except Exception:  # noqa: BLE001
                pass
            try:
                out[":ACQuire:MDEPth"] = self.transport.query(":ACQuire:MDEPth?").strip()
            except Exception:  # noqa: BLE001
                pass
            try:
                out[":TRIGger:EDGE:SOURce"] = self.transport.query(":TRIGger:EDGE:SOURce?").strip()
                out[":TRIGger:EDGE:SLOPe"] = self.transport.query(":TRIGger:EDGE:SLOPe?").strip()
                out[":TRIGger:EDGE:LEVel"] = str(parse_scpi_float(self.transport.query(":TRIGger:EDGE:LEVel?")))
                out[":TRIGger:MODE"] = self.transport.query(":TRIGger:MODE?").strip()
            except Exception:  # noqa: BLE001
                pass
            for ch in range(1, self.channel_count + 1):
                try:
                    on = self.channel_enabled(ch)
                    out[f":CHANnel{ch}:DISPlay"] = "ON" if on else "OFF"
                    if on:
                        out[f":CHANnel{ch}:SCALe"] = str(parse_scpi_float(self.transport.query(f":CHANnel{ch}:SCALe?")))
                        out[f":CHANnel{ch}:OFFSet"] = str(parse_scpi_float(self.transport.query(f":CHANnel{ch}:OFFSet?")))
                        out[f":CHANnel{ch}:COUPling"] = self.transport.query(f":CHANnel{ch}:COUPling?").strip()
                        out[f":CHANnel{ch}:PROBe"] = str(parse_scpi_float(self.transport.query(f":CHANnel{ch}:PROBe?")))
                except Exception:  # noqa: BLE001
                    pass
        return out


# ---- Deterministic Offline Simulator (`FakeSiglentHD`) -------------------------------------------

def _synth_waveform(ch: int, n_pts: int, srate: float) -> np.ndarray:
    """Generate distinct deterministic bench signals across CH1..CH4."""
    t = (np.arange(n_pts, dtype=np.float64) - n_pts / 2.0) / srate
    if ch == 1:
        # 1 kHz 2 Vpp sine
        return 1.0 * np.sin(2.0 * np.pi * 1000.0 * t)
    if ch == 2:
        # 1 kHz 3.3 Vpp CMOS square wave (0..3.3 V)
        return np.where(np.sin(2.0 * np.pi * 1000.0 * t) >= 0.0, 3.3, 0.0)
    if ch == 3:
        # 2 kHz 1 Vpp triangle wave
        phase = (2000.0 * t + 0.25) % 1.0
        return 0.5 * (4.0 * np.abs(phase - 0.5) - 1.0)
    # CH4: 500 Hz damped ringing pulse
    phase = (500.0 * t) % 1.0
    return 1.2 * np.exp(-6.0 * phase) * np.sin(2.0 * np.pi * 8.0 * phase)


def _ieee_block(payload: bytes) -> bytes:
    len_s = str(len(payload)).encode("ascii")
    return b"#" + str(len(len_s)).encode("ascii") + len_s + payload


class FakeSiglentHD:
    """Deterministic in-memory Siglent HD SCPI 2.0 simulator (usable directly or over loopback TCP)."""

    def __init__(
        self,
        *,
        channel_count: int = 4,
        points: int = 4000,
        max_chunk: int = 1000,
        model_name: str | None = None,
        report_thinned_points: bool = False,
    ) -> None:
        self.channel_count = int(channel_count)
        self.model_name = model_name or ("SDS802X HD" if self.channel_count == 2 else "SDS804X HD")
        self.points = int(points)
        self.max_chunk = int(max_chunk)
        self.report_thinned_points = bool(report_thinned_points)
        self.timebase = 500e-6
        self.delay = 0.0
        self.mdepth = "10k"
        self.trig_source = "C1"
        self.trig_slope = "RISing"
        self.trig_level = 0.0
        self.trig_mode = "AUTO"
        self.running = True
        self.wf_source = 1
        self.wf_width = "WORD"
        self.wf_start = 0
        self.wf_point = 0
        self.wf_interval = 1
        self.ch_state: dict[int, dict[str, Any]] = {
            ch: {
                "on": ch <= 2,
                "vdiv": 1.0,
                "offset": 0.0,
                "coupling": "DC",
                "probe": 1.0,
                "bwlimit": "FULL",
            }
            for ch in range(1, self.channel_count + 1)
        }

    def _srate(self) -> float:
        # 10 horizontal divisions across the record
        return self.points / (10.0 * self.timebase)

    def _desc_for(self, ch: int) -> WaveDesc:
        st = self.ch_state[ch]
        is_word = self.wf_width == "WORD"
        srate = self._srate()
        dt = 1.0 / srate
        probe = float(st["probe"]) or 1.0
        # Siglent HD stores pre-probe vdiv & voffset in WAVEDESC alongside probe attenuation,
        # and stores trigger delay (0.0 when centered) in horiz_offset (offset 180).
        step = max(1, int(self.wf_interval))
        reported_pts = math.ceil(self.points / step) if self.report_thinned_points else self.points
        return WaveDesc(
            comm_type=1 if is_word else 0,
            comm_order=1,  # little-endian
            points=reported_pts,
            first_point=0,
            sparsing=step,
            vdiv=float(st["vdiv"]) / probe,
            voffset=float(st["offset"]) / probe,
            code_per_div=7680.0 if is_word else 30.0,
            adc_bit=12 if is_word else 8,
            horiz_interval=dt,
            horiz_offset=float(self.delay),
            probe=probe,
        )

    def _raw_samples_for(self, ch: int, desc: WaveDesc) -> bytes:
        volts = _synth_waveform(ch, self.points, 1.0 / desc.horiz_interval)
        eff_vdiv = desc.vdiv * desc.probe
        eff_voffset = desc.voffset * desc.probe
        counts = np.round((volts + eff_voffset) * (desc.code_per_div / eff_vdiv))
        if desc.comm_type == 1:
            arr = np.clip(counts, -32768, 32767).astype("<i2")
        else:
            arr = np.clip(counts, -128, 127).astype("i1")
        step = max(1, int(self.wf_interval))
        thinned = arr[::step]
        start = max(0, min(len(thinned), self.wf_start))
        count = self.wf_point if self.wf_point > 0 else len(thinned)
        end = min(len(thinned), start + count)
        return thinned[start:end].tobytes()

    def handle(self, cmd: str) -> str | bytes | None:
        text = cmd.strip()
        upper = text.upper()
        if upper == "*IDN?":
            return f"Siglent Technologies,{self.model_name},SDS8XHD-SIM001,1.1.3.8-fake"
        if upper == ":WAVEFORM:MAXPOINT?" or upper == ":WAV:MAXP?":
            return str(self.max_chunk)
        if upper.startswith(":WAVEFORM:WIDTH ") or upper.startswith(":WAV:WIDT "):
            self.wf_width = text.split()[-1].upper()
            return None
        if upper.startswith(":WAVEFORM:SOURCE ") or upper.startswith(":WAV:SOUR "):
            tok = text.split()[-1].upper().replace("CH", "").replace("C", "")
            self.wf_source = int(tok)
            return None
        if upper.startswith(":WAVEFORM:START ") or upper.startswith(":WAV:STAR "):
            self.wf_start = int(float(text.split()[-1]))
            return None
        if upper.startswith(":WAVEFORM:POINT ") or upper.startswith(":WAV:POIN "):
            self.wf_point = int(float(text.split()[-1]))
            return None
        if upper.startswith(":WAVEFORM:INTERVAL ") or upper.startswith(":WAV:INT "):
            self.wf_interval = max(1, int(float(text.split()[-1])))
            return None
        if upper in (":WAVEFORM:PREAMBLE?", ":WAV:PRE?"):
            return _ieee_block(pack_wavedesc(self._desc_for(self.wf_source)))
        if upper in (":WAVEFORM:DATA?", ":WAV:DATA?"):
            desc = self._desc_for(self.wf_source)
            return _ieee_block(self._raw_samples_for(self.wf_source, desc))

        # Timebase & acquire
        if upper in (":TIMEBASE:SCALE?", ":TIM:SCAL?"):
            return f"{self.timebase:.6E}"
        if upper.startswith(":TIMEBASE:SCALE ") or upper.startswith(":TIM:SCAL "):
            self.timebase = float(text.split()[-1])
            return None
        if upper.startswith(":TIMEBASE:DELAY "):
            self.delay = float(text.split()[-1])
            return None
        if upper in (":ACQUIRE:MDEPTH?", ":ACQ:MDEP?"):
            return self.mdepth
        if upper.startswith(":ACQUIRE:MDEPTH ") or upper.startswith(":ACQ:MDEP "):
            self.mdepth = text.split()[-1]
            return None

        # Trigger & run/stop
        if upper in (":TRIGGER:STATUS?", ":TRIG:STAT?"):
            return "TRIG'D" if self.running else "STOP"
        if upper == ":TRIGGER:RUN":
            self.running = True
            return None
        if upper == ":TRIGGER:STOP":
            self.running = False
            return None
        if upper == ":AUTOSET":
            self.timebase = 500e-6
            return None
        if upper == ":TRIGGER:EDGE:SOURCE?":
            return self.trig_source
        if upper.startswith(":TRIGGER:EDGE:SOURCE "):
            self.trig_source = text.split()[-1].upper()
            return None
        if upper == ":TRIGGER:EDGE:SLOPE?":
            return self.trig_slope
        if upper.startswith(":TRIGGER:EDGE:SLOPE "):
            self.trig_slope = text.split()[-1]
            return None
        if upper == ":TRIGGER:EDGE:LEVEL?":
            return f"{self.trig_level:.4E}"
        if upper.startswith(":TRIGGER:EDGE:LEVEL "):
            self.trig_level = float(text.split()[-1])
            return None
        if upper == ":TRIGGER:MODE?":
            return self.trig_mode
        if upper.startswith(":TRIGGER:MODE "):
            self.trig_mode = text.split()[-1]
            return None

        # Channel settings
        for ch in range(1, self.channel_count + 1):
            pref = f":CHANNEL{ch}:"
            if upper.startswith(pref):
                rest = text[len(pref):]
                ru = rest.upper()
                st = self.ch_state[ch]
                if ru == "SWITCH?":
                    return "ON" if st["on"] else "OFF"
                if ru.startswith("SWITCH "):
                    st["on"] = ru.split()[-1] in ("ON", "1")
                    return None
                if ru == "SCALE?":
                    return f"{st['vdiv']:.6E}"
                if ru.startswith("SCALE "):
                    st["vdiv"] = float(rest.split()[-1])
                    return None
                if ru == "OFFSET?":
                    return f"{st['offset']:.6E}"
                if ru.startswith("OFFSET "):
                    st["offset"] = float(rest.split()[-1])
                    return None
                if ru == "COUPLING?":
                    return st["coupling"]
                if ru.startswith("COUPLING "):
                    st["coupling"] = rest.split()[-1].upper()
                    return None
                if ru == "PROBE?":
                    return f"{st['probe']:.4E}"
                if ru.startswith("PROBE "):
                    tok = rest.split(",")[-1].split()[-1]
                    st["probe"] = float(tok)
                    return None
                if ru == "BWLIMIT?":
                    return st["bwlimit"]
                if ru.startswith("BWLIMIT "):
                    st["bwlimit"] = rest.split()[-1].upper()
                    return None

        return "0" if upper.endswith("?") else None

    @classmethod
    def create_driver(
        cls,
        *,
        channel_count: int = 4,
        points: int = 4000,
        max_chunk: int = 1000,
        model_id: str | None = None,
        display_name: str | None = None,
    ) -> SiglentHD:
        sim = cls(channel_count=channel_count, points=points, max_chunk=max_chunk)
        tr = FakeScpiTransport(sim.handle, resource_name=f"fake://{model_id or 'siglent-sds800x-hd'}")
        drv = SiglentHD(
            tr,
            channel_count=channel_count,
            model_id=model_id or ("siglent-sds802x-hd" if channel_count == 2 else "siglent-sds800x-hd"),
            display_name=display_name or ("Siglent SDS802X HD" if channel_count == 2 else "Siglent SDS804X HD"),
            verify_idn=True,
        )
        drv._fake_sim = sim  # type: ignore[attr-defined]
        return drv
