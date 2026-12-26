"""What a program is called when it does not say so itself: whoever wants an instrument sees who has it."""
from __future__ import annotations

import os
import sys
from pathlib import PureWindowsPath


def program_name() -> str:
    """`ripple_test.py`, `pytest`, `Jupyter`; `python` if there is no file."""
    first = (getattr(sys, "argv", None) or [""])[0]         # (Python inside another program may have none)
    if first in ("", "-", "-c", "-m"):          # (a worker of pytest-xdist is started with -c)
        return "pytest" if os.environ.get("PYTEST_XDIST_WORKER") else "python"
    path = PureWindowsPath(first)               # (it knows both kinds of path)
    if path.stem == "__main__":                 # python -m NAME
        return path.parent.name or "python"
    if path.stem == "ipykernel_launcher":
        return "Jupyter"
    return (path.stem if path.suffix.lower() == ".exe" else path.name).strip(".") or "python"      # (a folder: `python .`)
