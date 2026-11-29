"""Send files to the Windows Recycle Bin (SHFileOperationW via ctypes)."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from pathlib import Path

FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOF_WANTNUKEWARNING = 0x4000   # ask before permanently deleting what can't be recycled

_FLAGS = (FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING)


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _pack_ = 1 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def _shfileop(op: _SHFILEOPSTRUCTW) -> int:
    return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))


def to_recycle_bin(paths: list[Path]) -> None:
    """Move `paths` to the Recycle Bin. Raises OSError if Windows reports a failure."""
    if not paths:
        return
    # pFrom is a list of paths, each NUL-terminated, with an extra NUL at the end.
    buf = ctypes.create_unicode_buffer("\0".join(os.path.abspath(p) for p in paths) + "\0\0")
    op = _SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = ctypes.cast(buf, wintypes.LPCWSTR)
    op.fFlags = _FLAGS
    rc = _shfileop(op)
    if rc != 0 or op.fAnyOperationsAborted:
        raise OSError(f"could not move to the Recycle Bin (SHFileOperation code {rc:#x}): "
                      + ", ".join(str(p) for p in paths))
