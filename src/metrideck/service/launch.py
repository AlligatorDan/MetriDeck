"""Finding the running scope service, and starting it on demand."""
from __future__ import annotations

import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from ..errors import DsoError
from ..instruments.registry import instruments_path
from .endpoint import Endpoint, read_endpoint, service_dir
from .protocol import check_cancel, raise_for, recv_msg, register_socket, send_msg


# Throughout, `cancel` and `on_socket` are those of `RemoteTransport.connect`: a cancelled call raises
# `DsoError("cancelled")`, never "no service", so nothing is started or asked again on its account.

def _watched(cancel: threading.Event | None, on_socket: Callable[[socket.socket], None] | None) -> dict:
    """`cancel` and `on_socket` as arguments to pass on: none at all when neither was given."""
    if cancel is None and on_socket is None:
        return {}
    return {"cancel": cancel, "on_socket": on_socket}


def fetch_status(ep: Endpoint, timeout_s: float = 1.0, *, protocol: int = 1,
                 cancel: threading.Event | None = None,
                 on_socket: Callable[[socket.socket], None] | None = None) -> dict | None:
    """The service's status through a one-way subscription (not a client: it never takes a lock), or None
    if it does not answer. With `protocol` 2 a service that speaks it shows every instrument; an older one
    answers with its protocol-1 status."""
    check_cancel(cancel)
    request = {"op": "subscribe", "token": ep.token, "client_id": None}
    if protocol >= 2:
        request["protocol"] = protocol
    status = None
    try:
        with socket.create_connection(("127.0.0.1", ep.port), timeout=timeout_s) as sock:
            register_socket(sock, cancel, on_socket)
            sock.settimeout(timeout_s)
            send_msg(sock, request)
            raise_for(recv_msg(sock)[0])
            event, _ = recv_msg(sock)
            status = event.get("status")
    except (OSError, ValueError, DsoError):
        pass
    check_cancel(cancel)
    return status


def find_service(directory: Path | None = None, *, cancel: threading.Event | None = None,
                 on_socket: Callable[[socket.socket], None] | None = None) -> Endpoint | None:
    """The running service's endpoint, or None (no file, or a stale one nobody answers on)."""
    check_cancel(cancel)
    directory = directory if directory is not None else service_dir()
    ep = read_endpoint(directory)
    if ep is None or fetch_status(ep, **_watched(cancel, on_socket)) is None:
        check_cancel(cancel)
        return None
    return ep


def _executable() -> str:
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    return str(pyw) if os.name == "nt" and pyw.exists() else str(exe)


def _service_command(extra_args: list[str] | tuple[str, ...], env_args: list[str]) -> list[str]:
    """Command line to spawn the background service in both Python and frozen standalone bundles."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "service", *extra_args, *env_args]
    return [_executable(), "-m", "metrideck.service", *extra_args, *env_args]


def start_service(directory: Path | None = None, *, timeout_s: float = 10.0,
                  extra_args: list[str] = (), cancel: threading.Event | None = None,
                  on_socket: Callable[[socket.socket], None] | None = None) -> Endpoint:
    """Start the service as a detached background process and wait until it answers.

    The environment variable METRIDECK_SERVICE_EXTRA_ARGS (e.g. "--fake --no-tray --idle-minutes 1") is split
    and appended to the command line: a test/diagnostic hook so tests never touch USB."""
    directory = directory if directory is not None else service_dir()
    env_args = [a.strip('"') for a in shlex.split(os.environ.get("METRIDECK_SERVICE_EXTRA_ARGS", ""),
                                                  posix=(os.name != "nt"))]
    args = _service_command(extra_args, env_args)
    flags = 0
    if os.name == "nt":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.CREATE_NO_WINDOW)
    env = {**os.environ, "METRIDECK_SERVICE_DIR": str(directory),
           "METRIDECK_INSTRUMENTS": str(instruments_path())}      # resolved here, against our folder
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0) if os.name == "nt" else 0

    def spawn(creationflags: int) -> None:
        # cwd = the service dir, so the detached child never pins the caller's folder
        kwargs: dict = {
            "env": env,
            "cwd": str(directory),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = creationflags
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(args, **kwargs)
    check_cancel(cancel)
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
        check_cancel(cancel)
        ep = find_service(directory, **_watched(cancel, on_socket))
        if ep is not None:
            return ep
        if time.monotonic() >= deadline:
            raise DsoError(f"the scope service did not start within {timeout_s:g} s; "
                           f"see {directory / 'service.log'}")
        if cancel is None:
            time.sleep(0.1)
        else:
            cancel.wait(0.1)


def ensure_service(directory: Path | None = None, *, cancel: threading.Event | None = None,
                   on_socket: Callable[[socket.socket], None] | None = None) -> Endpoint:
    watched = _watched(cancel, on_socket)
    return find_service(directory, **watched) or start_service(directory, **watched)
