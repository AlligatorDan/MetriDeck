"""The PC does not go to sleep by itself while a plan is carried out on real instruments: asleep, it reads no guard, and what is
on stays on. Whoever closes the lid or chooses Sleep still stops everything."""
from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Iterator

log = logging.getLogger(__name__)

_CONTINUOUS, _SYSTEM_REQUIRED = 0x80000000, 0x00000001


@contextlib.contextmanager
def awake() -> Iterator[None]:
    """For the thread that calls it. Only on Windows; the guide says what to do elsewhere."""
    if sys.platform != "win32":
        yield
        return
    import ctypes

    ask = ctypes.windll.kernel32.SetThreadExecutionState
    ask.argtypes, ask.restype = [ctypes.c_uint32], ctypes.c_uint32
    before = ask(_CONTINUOUS | _SYSTEM_REQUIRED)
    if not before:
        log.warning("Windows does not promise to stay awake during the run: do not let the PC go to sleep")
    try:
        yield
    finally:
        ask(before | _CONTINUOUS)


__all__ = ["awake"]
