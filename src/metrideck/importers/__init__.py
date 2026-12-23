"""Unified pure-Python external oscilloscope capture importers (CSV, Rigol RG01/RG03, Tektronix WFM#003, Siglent
WAVEDESC, LeCroy LECROY_2_3)."""
from __future__ import annotations

import struct
from pathlib import Path

from ..errors import DsoError
from .csv_import import import_csv_capture
from .lecroy_trc import import_lecroy_trc, is_lecroy
from .rigol_wfm import build_rigol_rg01_bin, import_rigol_wfm
from .siglent_bin import import_siglent_bin
from .tek_wfm import build_tek_wfm003, import_tek_wfm
from .types import ImportedCapture, ImportFormatError

IMPORT_FORMATS: tuple[str, ...] = ("auto", "csv", "rigol-wfm", "tek-wfm", "siglent-bin", "lecroy-trc")


def detect_import_format(path: str | Path) -> str:
    """Detect external capture format from magic bytes first, then file extension."""
    p = Path(path)
    if not p.is_file():
        raise ImportFormatError(f"file not found: {p}")
    try:
        with open(p, "rb") as fh:
            head = fh.read(64)
    except OSError as exc:
        raise ImportFormatError(f"cannot read {p}: {exc}") from exc

    if len(head) >= 10 and head[0:2] in (b"\x0f\x0f", b"\xf0\xf0") and head[2:9] == b":WFM#00":
        return "tek-wfm"
    if head[:4] in (b"RG01", b"RG03", b"\x01\xff\xff\xff"):
        return "rigol-wfm"
    if is_lecroy(head):
        return "lecroy-trc"
    if b"WAVEDESC" in head:
        return "siglent-bin"

    ext = p.suffix.lower()
    if ext == ".bin" and len(head) >= 4:
        ver = struct.unpack_from("<I", head, 0)[0]
        if ver in (1, 2, 4):
            return "siglent-bin"
    if ext in (".csv", ".txt", ".tsv"):
        return "csv"
    if ext == ".wfm":
        raise ImportFormatError(f"{p.name}: unrecognized .wfm header (expected Tektronix :WFM#003)")
    if ext == ".bin":
        raise ImportFormatError(f"{p.name}: unrecognized .bin header (expected Rigol RG01/RG03 or Siglent WAVEDESC)")
    raise ImportFormatError(
        f"cannot detect capture format for {p.name}; pass format explicitly ({', '.join(IMPORT_FORMATS[1:])})"
    )


def import_capture(path: str | Path, *, format: str = "auto") -> ImportedCapture:  # noqa: A002 - public API name
    """Import an external oscilloscope capture file into a standard MetriDeck `ImportedCapture`.

    All format, I/O, struct, and protocol errors are normalized into `ImportFormatError` (H3).
    """
    p = Path(path)
    req = str(format or "auto").strip().lower()
    if req not in IMPORT_FORMATS:
        raise ImportFormatError(f"unsupported import format {format!r}; choose from {', '.join(IMPORT_FORMATS)}")
    try:
        actual = detect_import_format(p) if req == "auto" else req
        if actual == "csv":
            return import_csv_capture(p)
        if actual == "rigol-wfm":
            return import_rigol_wfm(p)
        if actual == "tek-wfm":
            return import_tek_wfm(p)
        if actual == "siglent-bin":
            return import_siglent_bin(p)
        if actual == "lecroy-trc":
            return import_lecroy_trc(p)
        raise ImportFormatError(f"unsupported import format {actual!r}")
    except ImportFormatError:
        raise
    except (DsoError, OSError, struct.error, UnicodeDecodeError, ValueError) as exc:
        raise ImportFormatError(f"{p.name}: {exc}") from exc


__all__ = [
    "IMPORT_FORMATS",
    "ImportFormatError",
    "ImportedCapture",
    "build_rigol_rg01_bin",
    "build_tek_wfm003",
    "detect_import_format",
    "import_capture",
    "import_csv_capture",
    "import_lecroy_trc",
    "import_rigol_wfm",
    "import_siglent_bin",
    "import_tek_wfm",
]
