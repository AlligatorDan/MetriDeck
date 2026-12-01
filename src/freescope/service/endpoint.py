"""Where the running service advertises its port and token, whether its process is there, and the lock that
everything using one service folder shares."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ..errors import DsoError

log = logging.getLogger("freescope.service")
_FILE = "service.json"
INSTANCE_LOCK_FILE = "ports.lock"       # not service.lock, which the running service holds all its life


class InstanceLocked(DsoError):
    """The service folder's lock stayed taken for as long as the caller would wait."""


@dataclass(frozen=True)
class Endpoint:
    port: int
    token: str
    pid: int


def service_dir() -> Path:
    env = os.environ.get("FREESCOPE_SERVICE_DIR")
    if env:
        path = Path(env)
    else:
        local = os.environ.get("LOCALAPPDATA")
        path = (Path(local) / "freescope" / "service") if local else Path.home() / ".freescope" / "service"
    path = path.resolve()          # absolute: the spawned service runs with the service dir as its cwd
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextlib.contextmanager
def file_lock(path: Path, wait_s: float, busy: Callable[[], Exception]) -> Iterator[None]:
    """Hold an exclusive lock on the file at `path`, between threads and processes. Not re-entrant. Raises
    `busy()` if it is not had within `wait_s`."""
    import msvcrt

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as lock:
        deadline = time.monotonic() + wait_s
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise busy() from e
                time.sleep(0.05)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def instance_lock(directory: Path | None = None, *, wait_s: float) -> contextlib.AbstractContextManager[None]:
    """The lock of one service folder (None: `service_dir()`): who holds it may decide which serial ports that
    folder's service owns. Every program using the service shares it, whatever instrument list it reads.

    A scan holds it for its whole run; a real service while it starts, from reading its instrument list until
    its endpoint is published; a reload from reading the list until the new slots are published. So no port
    is probed that the service is about to use. Order: `ScopeService._reload_lock`, this, the instrument
    list's lock, `ScopeService._state`. Nothing waits for it while holding `_state`."""
    path = (directory if directory is not None else service_dir()) / INSTANCE_LOCK_FILE
    return file_lock(path, wait_s, lambda: InstanceLocked(
        f"could not lock {path} within {wait_s:g} s: a scan for instruments is running, or the FreeScope "
        "service is starting or reloading its instrument list"))


def process_alive(pid: int) -> bool:
    """False only if there is certainly no running process `pid`: one that may not be looked at counts as
    running."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)       # (os.kill(pid, 0) is a Ctrl-C here)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x00100000, False, pid)           # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87                        # ERROR_INVALID_PARAMETER: no such process
    try:
        return kernel32.WaitForSingleObject(handle, 0) != 0         # 0: the process has ended
    finally:
        kernel32.CloseHandle(handle)


def write_endpoint(ep: Endpoint, directory: Path | None = None) -> None:
    directory = directory if directory is not None else service_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / _FILE
    tmp = directory / f"{_FILE}.{os.getpid()}.tmp"
    tmp.write_bytes(json.dumps({"port": ep.port, "token": ep.token, "pid": ep.pid}).encode("utf-8"))
    os.replace(tmp, target)


def read_endpoint(directory: Path | None = None) -> Endpoint | None:
    directory = directory if directory is not None else service_dir()
    try:
        data = json.loads((directory / _FILE).read_bytes().decode("utf-8"))
        return Endpoint(port=int(data["port"]), token=str(data["token"]), pid=int(data["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remove_endpoint(directory: Path | None = None, *, pid: int) -> None:
    """Delete our endpoint file. Another process may have it open (Windows refuses the delete): retry briefly,
    then log and give up rather than raise."""
    directory = directory if directory is not None else service_dir()
    ep = read_endpoint(directory)
    if ep is None or ep.pid != pid:
        return
    for attempt in range(5):
        try:
            (directory / _FILE).unlink()
            return
        except FileNotFoundError:
            return
        except OSError as e:
            if attempt == 4:
                log.warning("could not remove %s: %s", directory / _FILE, e)
            else:
                time.sleep(0.1)
