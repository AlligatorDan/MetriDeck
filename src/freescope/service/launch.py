"""Finding the running scope service, and starting it on demand."""
from __future__ import annotations

import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

from ..errors import DsoError
from ..instruments.registry import instruments_path
from .endpoint import Endpoint, read_endpoint, service_dir
from .protocol import raise_for, recv_msg, send_msg


def fetch_status(ep: Endpoint, timeout_s: float = 1.0) -> dict | None:
    """The service's status through a one-way subscription (not a client), or None if it does not answer."""
    try:
        with socket.create_connection(("127.0.0.1", ep.port), timeout=timeout_s) as sock:
            sock.settimeout(timeout_s)
            send_msg(sock, {"op": "subscribe", "token": ep.token, "client_id": None})
            raise_for(recv_msg(sock)[0])
            event, _ = recv_msg(sock)
            return event.get("status")
    except (OSError, ValueError, DsoError):
        return None


def find_service(directory: Path | None = None) -> Endpoint | None:
    """The running service's endpoint, or None (no file, or a stale one nobody answers on)."""
    directory = directory if directory is not None else service_dir()
    ep = read_endpoint(directory)
    if ep is None or fetch_status(ep) is None:
        return None
    return ep


def _executable() -> str:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    return str(pyw) if os.name == "nt" and pyw.exists() else str(exe)


def start_service(directory: Path | None = None, *, timeout_s: float = 10.0,
                  extra_args: list[str] = ()) -> Endpoint:
    """Start the service as a detached background process and wait until it answers.

    The environment variable FREESCOPE_SERVICE_EXTRA_ARGS (e.g. "--fake --no-tray --idle-minutes 1") is split
    and appended to the command line: a test/diagnostic hook so tests never touch USB."""
    directory = directory if directory is not None else service_dir()
    env_args = [a.strip('"') for a in shlex.split(os.environ.get("FREESCOPE_SERVICE_EXTRA_ARGS", ""), posix=False)]
    args = [_executable(), "-m", "freescope.service", *extra_args, *env_args]
    flags = 0
    if os.name == "nt":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.CREATE_NO_WINDOW)
    env = {**os.environ, "FREESCOPE_SERVICE_DIR": str(directory),
           "FREESCOPE_INSTRUMENTS": str(instruments_path())}      # resolved here, against our folder
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0) if os.name == "nt" else 0

    def spawn(creationflags: int) -> None:
        # cwd = the service dir, so the detached child never pins the caller's folder
        subprocess.Popen(args, creationflags=creationflags, env=env, cwd=str(directory),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True)
    try:
        try:
            spawn(flags | breakaway)
        except OSError:
            if not breakaway:
                raise
            spawn(flags)               # the job forbids breakaway: stay in it
    except OSError as e:
        raise DsoError(f"could not start the scope service: {e}") from e
    deadline = time.monotonic() + timeout_s
    while True:
        ep = find_service(directory)
        if ep is not None:
            return ep
        if time.monotonic() >= deadline:
            raise DsoError(f"the scope service did not start within {timeout_s:g} s; "
                           f"see {directory / 'service.log'}")
        time.sleep(0.1)


def ensure_service(directory: Path | None = None) -> Endpoint:
    return find_service(directory) or start_service(directory)
