"""Send files to the OS Trash / Recycle Bin via `send2trash` (cross-platform)."""
from __future__ import annotations

import os
from pathlib import Path

import send2trash


def to_recycle_bin(paths: list[Path]) -> None:
    """Move `paths` to the OS Trash / Recycle Bin. Raises OSError on failure."""
    if not paths:
        return
    resolved = [os.path.abspath(p) for p in paths]
    try:
        send2trash.send2trash(resolved)
    except OSError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalize platform backend errors to OSError
        raise OSError(f"could not move to Trash: {exc}: " + ", ".join(resolved)) from exc
