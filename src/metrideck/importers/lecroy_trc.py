"""Pure-Python binary reader for Teledyne LeCroy `.trc` captures (template `LECROY_2_3`).

Siglent's `WAVEDESC` descends from this one and has the same name, but not the same meaning: here `VERTICAL_GAIN` is
volts per count (Siglent: per division), `HORIZ_OFFSET` is the time of the first sample (Siglent: the trigger delay),
and byte order 1 is little-endian.
"""
from __future__ import annotations

import math
import struct
from datetime import datetime
from pathlib import Path

import numpy as np

from ..waveform import Capture, Trace
from .types import ImportedCapture, ImportFormatError, unit_in_file, with_notes

TEMPLATE = b"LECROY_2_3"
_DESCRIPTOR_LEN = 346
_PLAIN_RECORDS = (0, 1, 8)          # single sweep, interleaved, centered RIS: one voltage per sample


def is_lecroy(raw: bytes) -> bool:
    at = raw.find(b"WAVEDESC", 0, 64)
    return at >= 0 and raw[at + 16:at + 22] == b"LECROY"


def import_lecroy_trc(path: str | Path) -> ImportedCapture:
    p = Path(path)
    if not p.is_file():
        raise ImportFormatError(f"LeCroy .trc file not found: {p}")
    raw = p.read_bytes()
    if not is_lecroy(raw):
        raise ImportFormatError(f"{p.name}: not a LeCroy .trc file")
    raw = raw[raw.find(b"WAVEDESC"):]
    if len(raw) < _DESCRIPTOR_LEN:
        raise ImportFormatError(f"{p.name}: truncated LeCroy descriptor")
    template = raw[16:32].split(b"\x00", 1)[0]
    if template != TEMPLATE:
        raise ImportFormatError(f"{p.name}: LeCroy template {template.decode('ascii', 'replace')} is not supported "
                                f"(only {TEMPLATE.decode()})")
    endian = "<" if raw[34:36] == b"\x01\x00" else ">"

    def get(fmt: str, at: int) -> float:
        return struct.unpack_from(endian + fmt, raw, at)[0]

    segments, record = get("i", 144), get("H", 316)
    if segments > 1:
        raise ImportFormatError(f"{p.name}: LeCroy sequence of {segments} segments; save one segment at a time")
    if record not in _PLAIN_RECORDS or raw[244:245].upper() not in (b"S", b"\x00"):
        raise ImportFormatError(f"{p.name}: not a plain waveform over time (LeCroy record type {record})")

    if get("H", 32) not in (0, 1):
        raise ImportFormatError(f"{p.name}: unknown LeCroy sample type {get('H', 32)} (only 8 and 16 bit)")
    word, points = get("H", 32) == 1, int(get("i", 116))
    gain, offset = get("f", 156), get("f", 160)
    dt, t_first = get("f", 176) * max(1, get("i", 136)), get("d", 180)
    if points <= 0 or not (math.isfinite(dt) and dt > 0 and math.isfinite(t_first) and math.isfinite(gain)
                           and gain != 0 and math.isfinite(offset)):
        raise ImportFormatError(f"{p.name}: invalid LeCroy descriptor (points={points}, interval={dt!r}, gain={gain!r})")
    start = sum(int(get("i", at)) for at in (36, 40, 44, 48, 52, 56))      # the blocks before the samples
    dtype = np.dtype(f"{endian}i2" if word else "i1")
    if start < _DESCRIPTOR_LEN or len(raw) - start < points * dtype.itemsize:
        raise ImportFormatError(f"{p.name}: LeCroy samples truncated ({max(0, len(raw) - start) // dtype.itemsize} of "
                                f"{points})")
    if 0 < get("i", 60) < points * dtype.itemsize:
        raise ImportFormatError(f"{p.name}: LeCroy sample block of {get('i', 60)} bytes is too short for {points} points")
    volts = np.frombuffer(raw, dtype=dtype, count=points, offset=start).astype(np.float64) * gain - offset

    source = int(get("H", 344))
    ch = source + 1 if source <= 3 else 1
    span = float(volts.max() - volts.min())
    notes: list[str] = []
    trace = Trace(
        channel=ch, volts=volts, srate=1.0 / dt, vdiv=max(span / 6.0, abs(gain)), offset=0.0,
        trigger_offset=int(round(-t_first / dt)), sample_resolution=abs(gain),
        unit=unit_in_file(raw[196:244].split(b"\x00", 1)[0].decode("ascii", "replace").strip(), f"CH{ch}", notes))
    model = raw[76:92].split(b"\x00", 1)[0].decode("ascii", "replace").strip()
    settings = {
        "Vendor": "LeCroy",
        "Model": model or "LeCroy",
        "Import format": "lecroy-trc (LECROY_2_3)",
        "Source file": p.name,
        ":TIMebase:SCALe": f"{points * dt / 10.0:.6g}",
        f":CHANnel{ch}:DISPlay": "ON",
        f":CHANnel{ch}:SCALe": f"{trace.vdiv:.6g}",
    }
    ts = datetime.fromtimestamp(p.stat().st_mtime).astimezone()
    return with_notes(ImportedCapture(capture=Capture(traces={ch: trace}, triggered=True, timestamp=ts, fresh=None),
                                      settings=settings, format="lecroy-trc", source_path=p), notes)
