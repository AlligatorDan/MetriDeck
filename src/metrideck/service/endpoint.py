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

import platformdirs

from ..errors import DsoError

log = logging.getLogger("metrideck.service")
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
    env = os.environ.get("METRIDECK_SERVICE_DIR")
    if env:
        path = Path(env)
    else:
        path = platformdirs.user_data_path("MetriDeck", appauthor=False) / "service"
    path = path.resolve()          # absolute: the spawned service runs with the service dir as its cwd
    path.mkdir(parents=True, exist_ok=True)
    return path


def try_lock_file(lock) -> bool:
    """Try once to acquire a non-blocking exclusive OS lock on open file handle `lock`.

    Windows uses `msvcrt.locking` on byte 0; POSIX uses `fcntl.flock` on the file descriptor (separate
    open file descriptions contend across both threads and processes).
    """
    if os.name == "nt":
        import msvcrt

        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import errno
    import fcntl

    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise


def unlock_file(lock) -> None:
    """Release an OS lock acquired by `try_lock_file`."""
    if os.name == "nt":
        import msvcrt

        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def file_lock(path: Path, wait_s: float, busy: Callable[[], Exception]) -> Iterator[None]:
    """Hold an exclusive lock on the file at `path`, between threads and processes. Not re-entrant. Raises
    `busy()` if it is not had within `wait_s`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as lock:
        deadline = time.monotonic() + wait_s
        while True:
            if try_lock_file(lock):
                break
            if time.monotonic() >= deadline:
                raise busy()
            time.sleep(0.05)
        try:
            yield
        finally:
            unlock_file(lock)


def instance_lock(directory: Path | None = None, *, wait_s: float) -> contextlib.AbstractContextManager[None]:
    """The lock of one service folder (None: `service_dir()`): who holds it may decide which serial ports that
    folder's service owns. Every program using the service shares it, whatever instrument list it reads.

    A scan holds it for its whole run; a real service while it starts, from reading its instrument list until
    its endpoint is published; a reload from reading the list until the new slots are published. So no port
    is probed that the service is about to use. Order: `ScopeService._reload_lock`, this, the instrument
    list's lock, `ScopeService._state`. Nothing waits for it while holding `_state`."""
    path = (directory if directory is not None else service_dir()) / INSTANCE_LOCK_FILE
    return file_lock(path, wait_s, lambda: InstanceLocked(
        f"could not lock {path} within {wait_s:g} s: a scan for instruments is running, or the MetriDeck "
        "service is starting or reloading its instrument list"))


def process_alive(pid: int) -> bool:
    """False only if there is certainly no running process `pid`: one that may not be looked at counts as
    running."""
    if pid <= 0:
        return False
    if os.name != "nt":
        if hasattr(os, "waitpid") and hasattr(os, "WNOHANG"):
            try:
                waited_pid, _ = os.waitpid(pid, os.WNOHANG)
                if waited_pid == pid:
                    return False
            except (ChildProcessError, OSError):
                pass
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            pass
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
            rparen = stat.rfind(")")
            if rparen != -1 and stat[rparen + 2:rparen + 3] in {"Z", "X"}:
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
    # Who can read the token can use the instruments: this user only (on Windows the folder sees to that).
    with open(tmp, "wb", opener=lambda path, flags: os.open(path, flags, 0o600)) as fh:
        fh.write(json.dumps({"port": ep.port, "token": ep.token, "pid": ep.pid}).encode("utf-8"))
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
