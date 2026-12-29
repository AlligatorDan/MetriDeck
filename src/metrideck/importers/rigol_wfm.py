"""Pure-Python binary importer for Rigol `RG01` / `RG03` `.bin` captures (DHO800/900/1000/4000, MSO5000).

Implements Rigol's documented binary file layout (matching Keysight/Agilent `AG01` / `AG03`):
- File Header (16 B): cookie `b"RG"`, version `b"03"` (or `b"01"`), `file_size` (`u64`), `n_waveforms` (`u32`)
- Per-waveform block:
  - Waveform Header (140 B): `header_size` (`u32`), `waveform_type` (`u32`), `n_buffers` (`u32`),
    `points` (`u32`), `count` (`u32`), `x_display_range` (`f32`), `x_display_origin` (`f64`),
    `x_increment` (`f64`), `x_origin` (`f64`), `x_units` (`u32`), `y_units` (`u32`),
    `date` (`16s`), `time` (`16s`), `frame` (`24s`), `waveform_label` (`16s`),
    `time_tag` (`f64`), `segment_index` (`u32`)
  - For each buffer:
    - Waveform Data Header (16 B): `header_size` (`u32`), `buffer_type` (`u16`),
      `bytes_per_point` (`u16`), `buffer_size` (`u64`)
    - Raw sample payload (`buffer_size` B; `<f4` Volts for `buffer_type` 1/2/3)

The MSO5000 writes `RG01` with 32-bit sizes, so its file header and data headers are 12 bytes, and leaves the labels
empty. `x_origin` is the time from the first sample to the trigger, positive when the trigger is in the record.

Rigol DS1000Z `.wfm` (`01 FF FF FF`) uses an unrelated interleaved layout and is explicitly
rejected with an actionable error until hardware-verified fixtures are added.
"""
from __future__ import annotations

import math
import re
import struct
from datetime import datetime
from pathlib import Path

import numpy as np

from ..waveform import Capture, Trace
from .types import ImportedCapture, ImportFormatError, with_notes

_DS1000Z_MAGIC = b"\x01\xff\xff\xff"
_RG_MAGICS = (b"RG01", b"RG03")
_FILE_HDR_LEN = 16
_WF_HDR_MIN_LEN = 140
_DATA_HDR_MIN_LEN = 16
_SHORT_HDR_LEN = 12                 # MSO5000: file header and data header, with 32-bit sizes

_Y_UNITS: dict[int, str] = {
    0: "",
    1: "V",
    2: "s",
    3: "",
    4: "A",
    5: "dB",
    6: "Hz",
}
_NOT_TIME = {1: "V", 4: "A", 5: "dB", 6: "Hz"}
_CH_RE = re.compile(r"(?<![a-z])(?:channel|chan|ch|c)\s*(\d+)", re.IGNORECASE)


def _channel_from_label(label: str, fallback: int) -> int:
    m = _CH_RE.search(label or "")
    if m and int(m.group(1)) > 0:
        return int(m.group(1))
    return fallback


def _estimate_vdiv(volts: np.ndarray) -> float:
    if len(volts) == 0:
        return 1.0
    span = float(np.nanmax(volts) - np.nanmin(volts))
    return max(span / 6.0, 1e-6) if (math.isfinite(span) and span > 0) else 1.0


def _has_short_headers(raw: bytes) -> bool:
    """The first waveform header starts with its own length, so it shows where the file header ends."""
    return raw[2:4] == b"01" and struct.unpack_from("<I", raw, _SHORT_HDR_LEN)[0] in range(_WF_HDR_MIN_LEN, 1024)


def _parse_rg01_bin(raw: bytes, path: Path, ts: datetime) -> ImportedCapture:
    if len(raw) < _FILE_HDR_LEN:
        raise ImportFormatError(f"{path.name}: Rigol RG01 file too short ({len(raw)} bytes)")
    short = _has_short_headers(raw)
    file_size, n_waveforms = struct.unpack_from("<II" if short else "<QI", raw, 4)
    data_hdr_fmt, data_hdr_min = ("<IHHI", _SHORT_HDR_LEN) if short else ("<IHHQ", _DATA_HDR_MIN_LEN)
    if file_size > len(raw):
        raise ImportFormatError(
            f"{path.name}: Rigol RG01 file truncated (header file_size={file_size}, actual={len(raw)})"
        )
    if n_waveforms <= 0 or n_waveforms > 64:
        raise ImportFormatError(f"{path.name}: invalid Rigol RG01 waveform count {n_waveforms}")

    traces: dict[int, Trace] = {}
    notes: list[str] = []
    left_out: list[str] = []
    model = ""
    cursor = _SHORT_HDR_LEN if short else _FILE_HDR_LEN
    timebase_s: float | None = None

    for wf_idx in range(n_waveforms):
        if cursor + _WF_HDR_MIN_LEN > len(raw):
            raise ImportFormatError(f"{path.name}: truncated in waveform header {wf_idx + 1}")
        (
            wf_hdr_size,
            _wf_type,
            n_buffers,
            points,
            _count,
            x_disp_range,
            _x_disp_orig,
            x_inc,
            x_orig,
            x_units,
            y_units,
        ) = struct.unpack_from("<IIIIIfdddII", raw, cursor)
        if wf_hdr_size < _WF_HDR_MIN_LEN or cursor + wf_hdr_size > len(raw):
            raise ImportFormatError(f"{path.name}: invalid RG01 waveform header size {wf_hdr_size}")
        if points <= 0 or not (math.isfinite(x_inc) and x_inc > 0 and math.isfinite(x_orig)):
            raise ImportFormatError(f"{path.name}: invalid RG01 points={points}, x_increment={x_inc}, x_origin={x_orig}")
        if x_units in _NOT_TIME:
            raise ImportFormatError(f"{path.name}: RG01 waveform {wf_idx + 1} is not over time (its X unit is "
                                    f"{_NOT_TIME[x_units]}); spectra and XY plots are not supported")
        if n_buffers <= 0:
            raise ImportFormatError(f"{path.name}: invalid RG01 n_buffers={n_buffers}")

        frame_str = raw[cursor + 88 : cursor + 112].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
        label_str = raw[cursor + 112 : cursor + 128].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
        if frame_str and not model:
            model = frame_str.split(":", 1)[0].strip()
        if math.isfinite(x_disp_range) and x_disp_range > 0 and timebase_s is None:
            timebase_s = float(x_disp_range) / 10.0

        cursor += wf_hdr_size
        normal_volts: np.ndarray | None = None
        env_min: np.ndarray | None = None
        env_max: np.ndarray | None = None

        for buf_idx in range(n_buffers):
            if cursor + data_hdr_min > len(raw):
                raise ImportFormatError(f"{path.name}: truncated in data header {buf_idx + 1} of waveform {wf_idx + 1}")
            data_hdr_size, buf_type, bpp, buf_size = struct.unpack_from(data_hdr_fmt, raw, cursor)
            if data_hdr_size < data_hdr_min or cursor + data_hdr_size + buf_size > len(raw):
                raise ImportFormatError(
                    f"{path.name}: RG01 data buffer out of bounds (hdr={data_hdr_size}, size={buf_size})"
                )
            data_off = cursor + data_hdr_size
            cursor = data_off + int(buf_size)

            if buf_type in (1, 2, 3) and bpp == 4:
                if int(buf_size) // 4 < points:
                    raise ImportFormatError(f"{path.name}: RG01 waveform {wf_idx + 1} has {int(buf_size) // 4} of "
                                            f"{points} samples")
                arr = np.frombuffer(raw, dtype="<f4", count=points, offset=data_off).astype(np.float64)
                if not np.all(np.isfinite(arr)):
                    raise ImportFormatError(f"{path.name}: Rigol RG01 waveform {wf_idx + 1} contains non-finite (NaN/Inf) samples")
                if buf_type == 1 and normal_volts is None:
                    normal_volts = arr
                elif buf_type == 2:
                    env_max = arr
                elif buf_type == 3:
                    env_min = arr

        if normal_volts is None and env_min is not None and env_max is not None:
            normal_volts = 0.5 * (env_min + env_max)
        if normal_volts is None or len(normal_volts) == 0:
            left_out.append(label_str or f"waveform {wf_idx + 1}")
            continue
        named = _channel_from_label(label_str, 0)
        ch_num = named or wf_idx + 1
        while ch_num in traces:
            ch_num += 1
        if named and named != ch_num:
            notes.append(f"CH{named} is in the file more than once: this one is imported as CH{ch_num}")

        srate = 1.0 / float(x_inc)
        trig_idx = int(round(float(x_orig) / float(x_inc)))
        vdiv = _estimate_vdiv(normal_volts)
        unit = _Y_UNITS.get(int(y_units), "") or "V"
        if int(y_units) not in _Y_UNITS or int(y_units) == 3:
            notes.append(f"the unit of CH{ch_num} is not known (number {y_units}): its values are shown in volts")
        envelope = (env_min, env_max) if (env_min is not None and env_max is not None and len(env_min) == len(normal_volts)) else None
        traces[ch_num] = Trace(
            channel=ch_num,
            volts=normal_volts,
            srate=srate,
            vdiv=vdiv,
            offset=0.0,
            trigger_offset=trig_idx,
            unit=unit,
            envelope=envelope,
        )

    if short and cursor != len(raw):
        # The MSO5000 puts raw 8-bit memory behind a header that describes 1000 voltages: those are not voltages.
        raise ImportFormatError(f"{path.name}: holds more data than its headers describe ({len(raw)} bytes, {cursor} "
                                "described); raw memory exports are not supported, export the screen or CSV instead")
    if not traces:
        raise ImportFormatError(f"{path.name}: Rigol RG01 file contained no decodable analog float32 waveforms")

    if left_out:
        notes.append(f"left out, as they hold no analog samples: {', '.join(left_out)}")
    cap = Capture(traces=traces, triggered=True, timestamp=ts, fresh=None)
    first_tr = next(iter(traces.values()))
    tb = timebase_s if timebase_s is not None else (len(first_tr.volts) / first_tr.srate) / 10.0
    settings: dict[str, str] = {
        "Vendor": "Rigol",
        "Model": model or "Rigol RG01",
        "Import format": f"rigol-wfm ({raw[:4].decode()} .bin)",
        "Source file": path.name,
        ":TIMebase:SCALe": f"{tb:.6g}",
    }
    for ch, tr in sorted(traces.items()):
        settings[f":CHANnel{ch}:DISPlay"] = "ON"
        settings[f":CHANnel{ch}:SCALe"] = f"{tr.vdiv:.6g}"
    return with_notes(ImportedCapture(capture=cap, settings=settings, format="rigol-wfm", source_path=path), notes)


def import_rigol_wfm(path: str | Path) -> ImportedCapture:
    """Import a Rigol `RG01` or `RG03` `.bin` capture (DHO800/900/1000/4000, MSO5000)."""
    p = Path(path)
    if not p.is_file():
        raise ImportFormatError(f"Rigol waveform file not found: {p}")
    raw = p.read_bytes()
    ts = datetime.fromtimestamp(p.stat().st_mtime).astimezone()
    if raw[:4] in _RG_MAGICS:
        return _parse_rg01_bin(raw, p, ts)
    if raw[:4] == _DS1000Z_MAGIC:
        raise ImportFormatError(
            f"{p.name}: Rigol DS1000Z .wfm binary format is not yet supported; "
            "export as Rigol CSV or Rigol RG01 .bin instead"
        )
    raise ImportFormatError(f"{p.name}: unrecognized Rigol binary magic {raw[:4]!r} (expected b'RG01' or b'RG03')")


def build_rigol_rg01_bin(
    channels: dict[int, np.ndarray],
    *,
    srate: float,
    x_origin: float | None = None,
    timebase: float | None = None,
    model: str = "DHO804:DHO8A0001",
    version: bytes = b"01",
) -> bytes:
    """Serialize channels into a spec-compliant Rigol `RG01` `.bin` payload (16B + 140B + 16B + f32)."""
    chans = sorted(channels)
    if not chans:
        raise ValueError("at least one channel is required")
    dt = 1.0 / float(srate)
    body = bytearray()
    for ch in chans:
        arr = np.asarray(channels[ch], dtype="<f4")
        n = len(arr)
        x_disp_range = float(timebase * 10.0) if timebase is not None else float(n * dt)
        x0 = (n / 2.0) * dt if x_origin is None else float(x_origin)
        wf_hdr = bytearray(_WF_HDR_MIN_LEN)
        struct.pack_into(
            "<IIIIIfdddII",
            wf_hdr,
            0,
            _WF_HDR_MIN_LEN,
            1,           # Normal
            1,           # 1 buffer
            n,
            1,
            x_disp_range,
            x0,
            dt,
            x0,
            2,           # Seconds
            1,           # Volts
        )
        fb = model.encode("ascii")[:23]
        wf_hdr[88 : 88 + len(fb)] = fb
        lb = f"CH{ch}".encode("ascii")[:15]
        wf_hdr[112 : 112 + len(lb)] = lb
        data_bytes = arr.tobytes()
        data_hdr = struct.pack("<IHHQ", _DATA_HDR_MIN_LEN, 1, 4, len(data_bytes))
        body.extend(wf_hdr)
        body.extend(data_hdr)
        body.extend(data_bytes)

    total_size = _FILE_HDR_LEN + len(body)
    file_hdr = struct.pack("<2s2sQI", b"RG", version, total_size, len(chans))
    return file_hdr + bytes(body)
