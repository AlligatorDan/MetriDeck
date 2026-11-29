"""Coordinate readers that modify a capture's sidecar on the same machine."""
from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path

WAIT_S = 2.0


def _timeout(name: str) -> TimeoutError:
    return TimeoutError(f"Capture {name!r} is locked. Wait for the other Scope Desk operation "
                        "to finish, then try again.")


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create = _kernel32.CreateMutexW
    _create.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    _create.restype = wintypes.HANDLE
    _wait = _kernel32.WaitForSingleObject
    _wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    _wait.restype = wintypes.DWORD
    _release = _kernel32.ReleaseMutex
    _release.argtypes = (wintypes.HANDLE,)
    _release.restype = wintypes.BOOL
    _close = _kernel32.CloseHandle
    _close.argtypes = (wintypes.HANDLE,)
    _close.restype = wintypes.BOOL

    @contextmanager
    def _hold(key: str, name: str):
        mutex = _create(None, False, f"Local\\ScopeDeskCapture-{key}")
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            result = _wait(mutex, int(WAIT_S * 1000))
            if result == 0x102:              # WAIT_TIMEOUT
                raise _timeout(name)
            if result not in (0, 0x80):     # WAIT_OBJECT_0 or WAIT_ABANDONED: we own the mutex
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                _release(mutex)
        finally:
            _close(mutex)

else:
    import errno
    import fcntl
    import tempfile
    import time

    @contextmanager
    def _hold(key: str, name: str):
        directory = Path(tempfile.gettempdir()) / f"scope-desk-locks-{os.getuid()}"
        directory.mkdir(mode=0o700, exist_ok=True)
        # Keep the lock inode stable across waiters. Closing the file releases the lock.
        with (directory / key).open("ab") as marker:
            deadline = time.monotonic() + WAIT_S
            while True:
                try:
                    fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _timeout(name) from exc
                    time.sleep(min(remaining, 0.05))
            yield


def record_lock(sidecar: Path):
    """Lock by canonical path while the sidecar or its capture is changed."""
    path = Path(os.path.realpath(sidecar.parent)) / sidecar.name
    key = hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()
    return _hold(key, sidecar.stem)
