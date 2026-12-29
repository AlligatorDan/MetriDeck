"""Pure-Python binary reader for Tektronix `WFM#003` `.wfm` captures (Tektronix 077-0220-xx).

Strictly validates `:WFM#003` (earlier `:WFM#001`/`:WFM#002` files use shifted header offsets
and are explicitly rejected with `ImportFormatError`). Reads:
- Static file info (byte order mark `0x0F0F` LE / `0xF0F0` BE, `:WFM#003`, `num_bytes_per_point` @ 15,
  `byte_offset_to_curve_buffer` @ 16, `waveform_label` @ 40, `num_fast_frames_minus_1` @ 72)
- Explicit dimension 1 (vertical `dim_scale` @ 168, `dim_offset` @ 176, `dim_units` @ 188, `data_type` @ 240)
- Implicit dimension 1 (horizontal `dim_scale` @ 488, `dim_offset` @ 496, `dim_size` @ 504)
- Sub-sample trigger fraction `tfrac` @ 788
- Curve buffer offsets (`data_start_offset` @ 822, `postcharge_start_offset` @ 826)
"""
from __future__ import annotations

import math
import re
import struct
from datetime import datetime
from pathlib import Path

import numpy as np

from ..waveform import Capture, Trace
from .types import ImportedCapture, ImportFormatError, unit_in_file, with_notes

_MIN_HEADER_LEN = 838

# Tektronix WFM#003 explicit dimension 1 `data_type` enum -> (numpy dtype char, bytes per point)
_TEK_DTYPES: dict[int, tuple[str, int]] = {
    0: ("i2", 2),   # EXPLICIT_INT16
    1: ("i4", 4),   # EXPLICIT_INT32
    2: ("u4", 4),   # EXPLICIT_UINT32
    3: ("u8", 8),   # EXPLICIT_UINT64
    4: ("f4", 4),   # EXPLICIT_FP32
    5: ("f8", 8),   # EXPLICIT_FP64
    6: ("u1", 1),   # EXPLICIT_UINT8
    7: ("i1", 1),   # EXPLICIT_INT8
}
_CH_RE = re.compile(r"(?<![a-z])(?:channel|chan|ch|c)\s*([1-9]\d*)", re.IGNORECASE)


def import_tek_wfm(path: str | Path) -> ImportedCapture:
    """Parse a Tektronix `WFM#003` `.wfm` binary waveform file."""
    p = Path(path)
    if not p.is_file():
        raise ImportFormatError(f"Tektronix WFM file not found: {p}")
    raw = p.read_bytes()
    if len(raw) < _MIN_HEADER_LEN:
        raise ImportFormatError(f"{p.name}: Tektronix WFM too short ({len(raw)} bytes, need >= {_MIN_HEADER_LEN})")

    bom = raw[0:2]
    if bom == b"\x0f\x0f":
        endian = "<"
    elif bom == b"\xf0\xf0":
        endian = ">"
    else:
        raise ImportFormatError(f"{p.name}: invalid Tektronix byte order mark {bom!r}")

    version = raw[2:10].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    if version != ":WFM#003":
        if version.startswith(":WFM#00"):
            raise ImportFormatError(
                f"{p.name}: Tektronix {version} uses legacy header offsets and is not yet supported; "
                "only :WFM#003 is supported"
            )
        raise ImportFormatError(f"{p.name}: unsupported Tektronix WFM version {version!r}")

    hdr_bpp = raw[15]
    curve_buf_off = struct.unpack_from(f"{endian}I", raw, 16)[0]
    if curve_buf_off < _MIN_HEADER_LEN or curve_buf_off > len(raw):
        raise ImportFormatError(f"{p.name}: invalid curve buffer offset {curve_buf_off} (file size {len(raw)})")

    wf_label = raw[40:72].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    fast_frames_minus_1 = struct.unpack_from(f"{endian}I", raw, 72)[0]

    # Explicit dimension 1 (vertical)
    v_scale, v_offset = struct.unpack_from(f"{endian}dd", raw, 168)
    if not (math.isfinite(v_scale) and math.isfinite(v_offset)):
        raise ImportFormatError(f"{p.name}: invalid Tektronix vertical scale/offset ({v_scale!r}, {v_offset!r})")
    v_units = raw[188:208].split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()
    data_type = struct.unpack_from(f"{endian}i", raw, 240)[0]
    if data_type not in _TEK_DTYPES:
        raise ImportFormatError(f"{p.name}: unsupported Tektronix WFM data_type={data_type}")
    dtype_code, itemsize = _TEK_DTYPES[data_type]
    if hdr_bpp not in (0, itemsize):
        raise ImportFormatError(
            f"{p.name}: Tektronix num_bytes_per_point ({hdr_bpp}) disagrees with data_type {data_type} ({itemsize} B)"
        )

    # Implicit dimension 1 (horizontal)
    h_scale, h_offset = struct.unpack_from(f"{endian}dd", raw, 488)
    h_size = struct.unpack_from(f"{endian}I", raw, 504)[0]
    if not (math.isfinite(h_scale) and h_scale > 0 and math.isfinite(h_offset)):
        raise ImportFormatError(f"{p.name}: invalid Tektronix horizontal dim_scale/dim_offset ({h_scale!r}, {h_offset!r})")

    # Sub-sample trigger fraction (offset 788, double) — recorded in settings only
    tfrac = struct.unpack_from(f"{endian}d", raw, 788)[0]
    if not (math.isfinite(tfrac) and abs(tfrac) <= 1.0):
        tfrac = 0.0

    # Curve object byte offsets relative to curve buffer start
    data_start_bytes, postcharge_start_bytes = struct.unpack_from(f"{endian}II", raw, 822)
    abs_start = curve_buf_off + data_start_bytes
    if postcharge_start_bytes > data_start_bytes:
        abs_end = curve_buf_off + postcharge_start_bytes
        n_points = (abs_end - abs_start) // itemsize
    else:
        n_points = int(h_size)
        abs_end = abs_start + n_points * itemsize

    if n_points <= 0 or abs_end > len(raw):
        raise ImportFormatError(
            f"{p.name}: Tektronix curve buffer out of bounds (start={abs_start}, end={abs_end}, size={len(raw)})"
        )

    np_dtype = np.dtype(f"{endian}{dtype_code}") if itemsize > 1 else np.dtype(dtype_code)
    samples = np.frombuffer(raw, dtype=np_dtype, count=n_points, offset=abs_start).astype(np.float64)
    with np.errstate(over="ignore", invalid="ignore"):
        volts = samples * v_scale + v_offset
    if not np.all(np.isfinite(volts)):
        raise ImportFormatError(f"{p.name}: Tektronix waveform contains non-finite (NaN/Inf) samples")

    srate = 1.0 / h_scale
    # Per Tektronix 077-0220-xx & RigolWFM reference reader: implicit dim_offset already
    # refers to the first valid (post-precharge) sample, so do NOT add precharge_pts.
    t0 = float(h_offset)
    trig_idx = int(round(-t0 / h_scale))

    m_ch = _CH_RE.search(wf_label)
    ch_num = int(m_ch.group(1)) if m_ch else 1

    span_v = float(np.nanmax(volts) - np.nanmin(volts)) if len(volts) else 0.0
    vdiv = max(span_v / 6.0, 1e-6) if (math.isfinite(span_v) and span_v > 0) else 1.0

    notes: list[str] = []
    tr = Trace(
        channel=ch_num,
        volts=volts,
        srate=float(srate),
        vdiv=vdiv,
        offset=0.0,
        trigger_offset=trig_idx,
        sample_resolution=abs(v_scale) if data_type in (0, 1, 2, 6, 7) else None,
        unit=unit_in_file(v_units, f"CH{ch_num}", notes),
    )
    ts = datetime.fromtimestamp(p.stat().st_mtime).astimezone()
    cap = Capture(traces={ch_num: tr}, triggered=True, timestamp=ts, fresh=None)
    settings: dict[str, str] = {
        "Vendor": "Tektronix",
        "Import format": f"tek-wfm ({version})",
        "Source file": p.name,
        ":TIMebase:SCALe": f"{(n_points * h_scale) / 10.0:.6g}",
        f":CHANnel{ch_num}:DISPlay": "ON",
        f":CHANnel{ch_num}:SCALe": f"{vdiv:.6g}",
    }
    if wf_label:
        settings["Waveform label"] = wf_label
    if tfrac != 0.0:
        settings["Trigger fraction"] = f"{tfrac:.6g}"
    if fast_frames_minus_1 > 0:
        settings["FastFrame count"] = f"{fast_frames_minus_1 + 1} (frame 1 imported)"
        notes.append(f"the file holds {fast_frames_minus_1 + 1} frames: only the first is imported")
    return with_notes(ImportedCapture(capture=cap, settings=settings, format="tek-wfm", source_path=p), notes)


def build_tek_wfm003(
    volts: np.ndarray,
    *,
    srate: float,
    t0: float | None = None,
    endian: str = "<",
    data_type: int = 0,
    unit: str = "V",
    label: str = "CH1",
    version: bytes = b":WFM#003",
    precharge_points: int = 0,
    postcharge_points: int = 0,
    tfrac: float = 0.0,
) -> bytes:
    """Build a Tektronix `WFM#003` binary file payload matching Tektronix 077-0220-xx."""
    arr = np.asarray(volts, dtype=np.float64)
    n = len(arr)
    if n <= 0:
        raise ValueError("volts must not be empty")
    dtype_code, itemsize = _TEK_DTYPES[data_type]
    curve_buf_off = _MIN_HEADER_LEN

    hdr = bytearray(curve_buf_off)
    hdr[0:2] = b"\x0f\x0f" if endian == "<" else b"\xf0\xf0"
    hdr[2 : 2 + len(version)] = version[:8]
    hdr[15] = itemsize
    struct.pack_into(f"{endian}I", hdr, 16, curve_buf_off)
    lb = label.encode("ascii")[:31]
    hdr[40 : 40 + len(lb)] = lb

    if data_type == 4:
        v_scale, v_offset = 1.0, 0.0
        payload = arr.astype(f"{endian}f4").tobytes()
    elif data_type == 5:
        v_scale, v_offset = 1.0, 0.0
        payload = arr.astype(f"{endian}f8").tobytes()
    else:
        vmin, vmax = float(arr.min()), float(arr.max())
        v_offset = 0.5 * (vmin + vmax)
        half = max(0.5 * (vmax - vmin), 1e-6)
        v_scale = half / 20000.0
        codes = np.round((arr - v_offset) / v_scale)
        payload = np.clip(codes, -32768, 32767).astype(f"{endian}{dtype_code}").tobytes()

    pre_bytes = b"\x00" * (max(0, int(precharge_points)) * itemsize)
    post_bytes = b"\x00" * (max(0, int(postcharge_points)) * itemsize)
    data_start_off = len(pre_bytes)
    post_start_off = data_start_off + len(payload)

    struct.pack_into(f"{endian}dd", hdr, 168, float(v_scale), float(v_offset))
    ub = unit.encode("ascii")[:19]
    hdr[188 : 188 + len(ub)] = ub
    struct.pack_into(f"{endian}i", hdr, 240, int(data_type))

    dt = 1.0 / float(srate)
    t_start = -(n / 2.0) * dt if t0 is None else float(t0)
    struct.pack_into(f"{endian}dd", hdr, 488, dt, t_start)
    struct.pack_into(f"{endian}I", hdr, 504, n + max(0, int(precharge_points)) + max(0, int(postcharge_points)))
    struct.pack_into(f"{endian}d", hdr, 788, float(tfrac))
    struct.pack_into(f"{endian}II", hdr, 822, data_start_off, post_start_off)
    return bytes(hdr) + pre_bytes + payload + post_bytes
