"""Pure-Python binary reader for Siglent raw `WAVEDESC` (`.bin` / `.trc`) waveform captures.

Reuses the verified 346-byte `WAVEDESC` parser from `siglent_hd.py`, preserving channel number
(`wave_source` @ offset 344), probe attenuation, vertical offset, and trigger delay.

Siglent oscilloscope USB `.bin` container versions v1.0 / v2.0 / v4.0 have version-specific
header layouts that require real hardware-exported fixtures to verify; those files are
explicitly rejected with an actionable message rather than misparsed.
"""
from __future__ import annotations

import math
import struct
from datetime import datetime
from pathlib import Path

import numpy as np

from ..errors import ProtocolError
from ..instruments.scpi_scopes.siglent_hd import (WAVEDESC_LEN, decode_siglent_samples, parse_wavedesc, siglent_rails,
                                                wavedesc_endian)
from ..units import parse_unit
from ..waveform import Capture, Trace
from .lecroy_trc import is_lecroy
from .types import ImportedCapture, ImportFormatError, unit_in_file, with_notes


def _parse_wavedesc_file(raw: bytes, path: Path, ts: datetime) -> ImportedCapture:
    idx = raw.find(b"WAVEDESC")
    if idx < 0 or len(raw) - idx <= WAVEDESC_LEN:
        raise ImportFormatError(f"{path.name}: truncated WAVEDESC binary file")
    wd_block = raw[idx:]
    try:
        desc = parse_wavedesc(wd_block)
    except ProtocolError as exc:
        raise ImportFormatError(f"{path.name}: {exc}") from exc

    # WAVEDESC offset 344: wave_source (uint16: 0=CH1, 1=CH2, 2=CH3, 3=CH4)
    raw_src = struct.unpack_from(f"{wavedesc_endian(wd_block)}H", wd_block, 344)[0]
    ch_num = raw_src + 1 if raw_src <= 3 else 1

    # Other blocks may stand between the descriptor and the samples (comments, trigger times): they are no samples.
    endian = wavedesc_endian(wd_block)
    blocks = struct.unpack_from(f"{endian}6i", wd_block, 36)
    start = sum(blocks) if blocks[0] else WAVEDESC_LEN
    if min(blocks) < 0 or start < WAVEDESC_LEN or start >= len(wd_block):
        raise ImportFormatError(f"{path.name}: WAVEDESC block sizes {blocks} do not fit the file ({len(raw)} bytes)")
    data = wd_block[start:]
    in_block = struct.unpack_from(f"{endian}i", wd_block, 60)[0]
    if 0 < in_block < len(data):
        data = data[:in_block]                              # what follows is another block, and no samples of this one
    if desc.comm_type == 1:
        data = data[:len(data) // 2 * 2]                    # a line end may follow; the count is checked below
    volts = decode_siglent_samples(data, desc)
    if desc.points > 0:
        if desc.sparsing > 1:
            # Firmware may report either the full record length or the thinned count in wave_array_count.
            thinned = math.ceil(desc.points / desc.sparsing)
            if len(volts) < thinned:
                raise ImportFormatError(
                    f"{path.name}: WAVEDESC payload truncated (got {len(volts)} of {thinned} thinned samples)"
                )
            expected = thinned if len(volts) < desc.points else desc.points
        else:
            if len(volts) < desc.points:
                raise ImportFormatError(
                    f"{path.name}: WAVEDESC payload truncated (got {len(volts)} of {desc.points} samples)"
                )
            expected = desc.points
        volts = volts[:expected]
    if len(volts) == 0:
        raise ImportFormatError(f"{path.name}: WAVEDESC file contains 0 samples")
    if not np.all(np.isfinite(volts)):
        raise ImportFormatError(f"{path.name}: WAVEDESC waveform contains non-finite (NaN/Inf) samples")

    dt_eff = desc.horiz_interval * max(1, desc.sparsing)
    srate = 1.0 / dt_eff
    trig_idx = int(round((0.5 * len(volts) * dt_eff - desc.horiz_offset) / dt_eff))
    unit_text = wd_block[196:244].split(b"\x00", 1)[0].decode("ascii", "replace").strip()
    notes: list[str] = []
    unit, factor = parse_unit(unit_text) or (unit_in_file(unit_text, f"CH{ch_num}", notes), 1.0)
    if factor != 1.0:
        raise ImportFormatError(f"{path.name}: WAVEDESC with the vertical unit {unit_text!r} is not supported")
    eff_vdiv = desc.vdiv * desc.probe
    eff_voff = desc.voffset * desc.probe
    tr = Trace(
        channel=ch_num,
        volts=volts,
        srate=srate,
        vdiv=eff_vdiv,
        offset=eff_voff,
        trigger_offset=trig_idx,
        sample_resolution=eff_vdiv / desc.code_per_div,
        unit=unit,
        rails=siglent_rails(desc),
    )
    cap = Capture(traces={ch_num: tr}, triggered=True, timestamp=ts, fresh=None)
    settings = {
        "Vendor": "Siglent",
        "Import format": "siglent-bin (WAVEDESC)",
        "Source file": path.name,
        ":TIMebase:SCALe": f"{(len(volts) * dt_eff) / 10.0:.6g}",
        f":CHANnel{ch_num}:DISPlay": "ON",
        f":CHANnel{ch_num}:SCALe": f"{eff_vdiv:.6g}",
        f":CHANnel{ch_num}:OFFSet": f"{eff_voff:.6g}",
        f":CHANnel{ch_num}:PROBe": f"{desc.probe:g}",
    }
    return with_notes(ImportedCapture(capture=cap, settings=settings, format="siglent-bin", source_path=path), notes)


def import_siglent_bin(path: str | Path) -> ImportedCapture:
    """Import a Siglent raw `WAVEDESC` (`.bin` / `.trc`) waveform capture."""
    p = Path(path)
    if not p.is_file():
        raise ImportFormatError(f"Siglent .bin file not found: {p}")
    raw = p.read_bytes()
    if len(raw) < 16:
        raise ImportFormatError(f"{p.name}: Siglent .bin too short ({len(raw)} bytes)")
    ts = datetime.fromtimestamp(p.stat().st_mtime).astimezone()

    if is_lecroy(raw):
        raise ImportFormatError(f"{p.name}: this is a LeCroy .trc file, not a Siglent one (use format lecroy-trc)")
    if b"WAVEDESC" in raw[:64]:
        return _parse_wavedesc_file(raw, p, ts)

    version = struct.unpack_from("<I", raw, 0)[0]
    if version in (1, 2, 4):
        raise ImportFormatError(
            f"{p.name}: Siglent USB .bin v{version}.0 container format is not yet supported "
            "(pending hardware-verified fixtures); export as Siglent CSV or raw WAVEDESC instead"
        )
    raise ImportFormatError(f"{p.name}: unrecognized Siglent binary header (expected WAVEDESC)")
