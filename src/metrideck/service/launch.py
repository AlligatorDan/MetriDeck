"""Finding the running scope service, and starting it on demand."""
from __future__ import annotations

import logging
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..errors import DsoError, InstrumentMismatch, ServiceGone
from ..instruments.registry import instruments_path
from .endpoint import Endpoint, process_alive, read_endpoint, service_dir
from .protocol import check_cancel, raise_for, recv_msg, register_socket, send_msg

log = logging.getLogger("metrideck.service")

_SLOW_ANSWER_S = 5.0            # a service that is there gets this long to say what it has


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


def cannot_be_used(instrument_id: str, why: str) -> str:
    return f"{instrument_id} cannot be used: {why}. Correct its description file, or remove it and add it again with other " \
           "options"


def service_entry(instrument_id: str, *, model: str | None = None, endpoint: str | None = None,
                  leaving: bool = False, cancel: threading.Event | None = None,
                  on_socket: Callable[[socket.socket], None] | None = None) -> tuple[Endpoint, dict] | None:
    """The running service and what it says about this instrument. None: no service runs, or it does not have
    the instrument, so whoever wants it connects to it directly.

    Going past a service that does have it would put two programs on one instrument without either knowing. So a
    service that is there but does not answer is an error, and so is one that is just letting go of it.
    `model` and `endpoint` are what the caller takes the instrument for: another one by the same name (the registry
    was changed since the service read it) raises `InstrumentMismatch`. `leaving`: one that the service is letting go
    of will do, too. An I/O board that the service cannot use, because its options do not fit its file, is an error.
    `cancel`, `on_socket`: to give it up."""
    watched = _watched(cancel, on_socket)
    ep = find_service(**watched)
    if ep is None:
        ep = read_endpoint()                        # it may only be slow to answer
        if not somebody_listens(ep):
            return None
    status = fetch_status(ep, _SLOW_ANSWER_S, protocol=2, **watched)
    if status is None:
        raise ServiceGone(f"the MetriDeck service is running but does not answer, and it may be using {instrument_id}: "
                          "try again, or stop it with: metrideck service --stop")
    entry = (status.get("instruments") or {}).get(instrument_id)
    if not entry:
        if why := (status.get("unusable") or {}).get(instrument_id):
            raise DsoError(cannot_be_used(instrument_id, why))
        return None
    if entry.get("retiring") and not leaving:
        raise DsoError(f"the MetriDeck service is just letting go of {instrument_id}: try again in a moment")
    here, there = entry.get("port"), endpoint
    if (model not in (None, entry.get("model", model))
            or (there is not None and here is not None and here.casefold() != there.casefold())):
        raise InstrumentMismatch(
            f"instrument '{instrument_id}' is {entry.get('model')} on {here} in the running service, not "
            f"{model or entry.get('model')} on {there or here} (the registry changed; restart the service)")
    return ep, entry


@dataclass(frozen=True)
class LogConnection:
    """A registered instrument that must be used through the service, also when it is connected again: by a log, or a test
    plan."""
    name: str
    kind: str = "client"
    share: bool = True
    cancel: threading.Event | None = None
    on_socket: Callable[[socket.socket], None] | None = None
    wait_s: float | None = None                     # for another program to let go of it. None: without end
    on_wait: Callable[[dict | None], None] | None = None

    def tracking(self) -> dict:
        return _watched(self.cancel, self.on_socket)

    def require(self, ident: str, expect: dict) -> Endpoint:
        ensure_service(**self.tracking())
        found = service_entry(ident, **expect, **self.tracking())
        if found is None:
            raise DsoError(f"the running MetriDeck service does not have {ident!r}: check the instrument list")
        return found[0]

    def scpi(self, ident: str, expect: dict, timeout_ms: int):
        from .client import RemoteScpiTransport

        return RemoteScpiTransport.connect(self.require(ident, expect), ident, expect=expect, timeout_ms=timeout_ms,
                                           name=self.name, kind=self.kind, share=self.share, wait_s=self.wait_s,
                                           on_wait=self.on_wait, **self.tracking())


class ServiceWatch:
    """For a program that talks to an instrument directly because no service had it: `appeared()` once one does.

    Two programs on one instrument without either knowing is what the service is there to prevent, and it may be
    started at any time. Cheap enough to ask before every operation: without a service it reads one small file."""

    _AGAIN_S = 5.0                                  # the same service may get the instrument later

    def __init__(self, instrument_id: str, *, model: str | None = None, endpoint: str | None = None) -> None:
        self._asks = {"instrument_id": instrument_id, "model": model, "endpoint": endpoint}
        self._seen: tuple[Endpoint, float] | None = None

    def appeared(self, must_answer: bool = False) -> bool:
        """`must_answer`: a service that is there but does not answer, and so may have the instrument, raises
        `ServiceGone`."""
        ep = read_endpoint()
        if ep is None:
            return False
        now = time.monotonic()
        if self._seen is not None and self._seen[0] == ep and now - self._seen[1] < self._AGAIN_S:
            return False
        try:
            found = service_entry(**self._asks) is not None
        except DsoError as e:                       # it does not answer, or means another instrument
            if must_answer and isinstance(e, ServiceGone):
                raise
            log.info("%s stays on its own connection: %s", self._asks["instrument_id"], e)
            found = False
        self._seen = None if found else (ep, time.monotonic())
        return found


def somebody_listens(ep: Endpoint | None) -> bool:
    """A live process has this endpoint open. (A crashed service leaves its file behind.)"""
    if ep is None or not process_alive(ep.pid):
        return False
    try:
        socket.create_connection(("127.0.0.1", ep.port), timeout=5.0).close()
    except OSError:
        return False
    return True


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
