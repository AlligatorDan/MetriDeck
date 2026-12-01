"""The configured instruments: the Hantek, plus the meters listed in `instruments.json`; and the scan that
finds meters."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..errors import DsoError
from .models import MODELS

log = logging.getLogger(__name__)

_FORMAT = 1
_PORT = re.compile(r"COM[1-9][0-9]{0,2}")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_CHANGE_WAIT_S = 60.0          # an add, a remove or a scan waits this long for the lock, which a scan holds
# What a reload that cannot have the lock soon says (the service waits much less long: its client is waiting).
RELOAD_LOCKED = ("the instrument list is locked by another FreeScope program (a scan?); "
                 "try again when it has finished")
_SHARING_TRIES = 10            # Windows refuses a file another program has open for a moment (a reader, a
_SHARING_PAUSE_S = 0.1         # virus scanner, OneDrive): try again for up to a second before giving up


def _retry_sharing(action):
    for attempt in range(_SHARING_TRIES):
        try:
            return action()
        except PermissionError:
            if attempt == _SHARING_TRIES - 1:
                raise
            time.sleep(_SHARING_PAUSE_S)


class RegistryLocked(DsoError):
    """The registry's lock stayed taken for as long as the caller would wait."""


@dataclass(frozen=True)
class InstrumentConfig:
    id: str
    model: str
    port: str | None


HANTEK = InstrumentConfig("hantek", "dso2d15", None)     # always there, and never in the file


def normalize_port(port: str) -> str:
    """`com6` and `\\\\.\\COM6` are both `COM6`."""
    return port.removeprefix("\\\\.\\").upper()


def instruments_path() -> Path:
    """The registry file: FREESCOPE_INSTRUMENTS, else %APPDATA%\\freescope\\instruments.json."""
    env = os.environ.get("FREESCOPE_INSTRUMENTS")
    if env:
        return Path(env).resolve()       # absolute: the spawned service runs in another folder
    appdata = os.environ.get("APPDATA")
    path = (Path(appdata) / "freescope") if appdata else Path.home() / ".freescope"
    return (path / "instruments.json").absolute()


def _validate(entry: object, others: list[InstrumentConfig]) -> InstrumentConfig:
    """The one rule for an entry, loaded or about to be added. `others` are the entries already accepted."""
    if not isinstance(entry, dict):
        raise ValueError("not an object")
    model, port, ident = entry.get("model"), entry.get("port"), entry.get("id")
    if not isinstance(model, str) or model not in MODELS or not MODELS[model].addable:
        addable = ", ".join(m.id for m in MODELS.values() if m.addable)
        raise ValueError(f"unknown model {model!r}; choose from {addable}")
    if not isinstance(port, str) or not _PORT.fullmatch(normalize_port(port)):
        raise ValueError(f"invalid port {port!r}; expected a COM port such as COM6")
    port = normalize_port(port)
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise ValueError(f"invalid id {ident!r}; use up to 32 of a-z, 0-9 and '-', not starting with '-'")
    if ident == HANTEK.id:
        raise ValueError(f"the id {ident!r} is reserved")
    for other in others:
        if other.id == ident:
            raise ValueError(f"the id {ident!r} is already used")
        if other.port == port:
            raise ValueError(f"port {port} is already used by {other.id!r}")
    return InstrumentConfig(ident, model, port)


def load_instruments(path: Path | None = None, *, strict: bool = False) -> list[InstrumentConfig]:
    """The Hantek followed by the configured instruments; just the Hantek if there is no file.

    An invalid file or entry raises ValueError if `strict`; otherwise it is logged and the invalid entries
    alone are skipped (of two entries with the same id or port, the first is kept)."""
    path = Path(path) if path is not None else instruments_path()

    def invalid(message: str, cause: Exception | None = None) -> None:
        if strict:
            raise ValueError(f"{path}: {message}") from cause
        log.warning("%s: %s; ignored", path, message)

    try:
        data = json.loads(_retry_sharing(path.read_bytes).decode("utf-8-sig"))
    except FileNotFoundError:
        return [HANTEK]
    except (OSError, ValueError) as e:
        invalid(f"cannot read the instrument list: {e}", e)
        return [HANTEK]
    if not (isinstance(data, dict) and type(data.get("format")) is int and data["format"] == _FORMAT
            and isinstance(data.get("instruments"), list)):
        invalid(f"not an instrument list of format {_FORMAT}")
        return [HANTEK]
    configured: list[InstrumentConfig] = []
    for number, entry in enumerate(data["instruments"], 1):
        try:
            configured.append(_validate(entry, configured))
        except ValueError as e:
            invalid(f"entry {number} ({entry!r}): {e}", e)
    return [HANTEK, *configured]


@contextlib.contextmanager
def _locked(path: Path, wait_s: float) -> Iterator[None]:
    """Hold the registry's exclusive lock (a lock on `<file>.lock`, between threads and processes). Not
    re-entrant. Raises RegistryLocked after `wait_s`.

    It is held by an add or a remove, by a scan for its whole run, and by a running service's reload from
    reading the list until the new slots are published. The reload takes it before `ScopeService._state`;
    nothing takes it while holding that, so `status`, which a scan asks for, never waits for it."""
    import msvcrt

    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    with open(lock_path, "a+b") as lock:
        deadline = time.monotonic() + wait_s
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise RegistryLocked(f"could not lock {lock_path} within {wait_s:g} s: another program "
                                         "is changing the instrument list or scanning for instruments") from e
                time.sleep(0.05)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def registry_lock(path: Path | None = None, *, wait_s: float) -> contextlib.AbstractContextManager[None]:
    """The lock of the registry at `path` (default: `instruments_path()`): see `_locked`."""
    return _locked(Path(path) if path is not None else instruments_path(), wait_s)


def _save(path: Path, configured: list[InstrumentConfig]) -> None:
    data = {"format": _FORMAT, "instruments": [asdict(c) for c in configured]}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")       # only the lock holder writes
    try:
        tmp.write_bytes(json.dumps(data, indent=2).encode("utf-8"))
        _retry_sharing(lambda: os.replace(tmp, path))
    finally:
        tmp.unlink(missing_ok=True)


def add_instrument(model: str, port: str, *, id: str | None = None,  # noqa: A002
                   path: Path | None = None) -> InstrumentConfig:
    """Add an instrument. The default id is the model id, then `<model>-2`, `<model>-3`, ...
    Raises ValueError, and changes nothing, if the new entry or the present file is invalid."""
    path = Path(path) if path is not None else instruments_path()
    with _locked(path, _CHANGE_WAIT_S):
        configs = load_instruments(path, strict=True)
        if id is None:
            taken = {c.id for c in configs}
            id, number = model, 2  # noqa: A001
            while id in taken:
                id, number = f"{model}-{number}", number + 1  # noqa: A001
        new = _validate({"id": id, "model": model, "port": port}, configs[1:])
        _save(path, [*configs[1:], new])
    return new


def remove_instrument(id: str, path: Path | None = None) -> None:  # noqa: A002
    """Remove a configured instrument. Raises ValueError for the Hantek or an id that is not configured."""
    if id == HANTEK.id:
        raise ValueError(f"{id!r} is built in and cannot be removed")
    path = Path(path) if path is not None else instruments_path()
    with _locked(path, _CHANGE_WAIT_S):
        configured = load_instruments(path, strict=True)[1:]
        kept = [c for c in configured if c.id != id]
        if len(kept) == len(configured):
            raise ValueError(f"no instrument {id!r} in {path}")
        _save(path, kept)


# ---- finding meters ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Found:
    """A meter a scan found."""

    model: str
    port: str
    identity: str


def _computer_ports() -> list[str]:
    try:
        from serial.tools import list_ports
    except ImportError as e:
        raise DsoError("scanning needs pyserial. Install freescope[fluke] and check that the unrelated "
                       "'serial' package is not shadowing pyserial.") from e
    return [port.device for port in list_ports.comports()]


def _reserved_ports() -> set[str]:
    """The ports the running service has, or is about to have, a slot on (none if no service is running). A
    slot being removed keeps its port until it has closed it, though the registry no longer lists it."""
    from ..service import launch                    # launch imports this module

    ep = launch.find_service()                      # never starts one
    if ep is None:
        return set()
    status = launch.fetch_status(ep, protocol=2)    # the service answers without the registry lock
    if status is None:
        raise DsoError("the running FreeScope service did not say which ports it is using, so no port was "
                       "scanned; try again")
    # an older service has no such field: it knows only the scope, which is on no serial port
    return {normalize_port(port) for port in status.get("reserved_ports", ())}


def scan(*, list_ports: Callable[[], list[str]] | None = None, open_port: Callable[..., Any] | None = None,
         timeout_s: float = 1.5) -> list[Found]:
    """Look for meters on the serial ports that are neither configured nor reserved by the running service.
    Nothing is added, and no meter's state is changed.

    The registry lock is held throughout, so neither the list nor the service's slots can gain a port
    meanwhile: the scan never speaks on a port the service may use. A port that cannot be opened, or that
    does not answer (each of two speeds has `timeout_s`), is logged and skipped. Raises, with no port opened,
    if the list cannot be read in full or a running service does not say which ports it has."""
    from .fluke.link import SerialLink

    path = instruments_path()
    with _locked(path, _CHANGE_WAIT_S):
        taken = {config.port for config in load_instruments(path, strict=True)} | _reserved_ports()
        found = []
        for port in dict.fromkeys(map(normalize_port, (list_ports or _computer_ports)())):
            if port in taken:
                continue
            try:
                identity = SerialLink(port, open_port=open_port).identify_only(timeout_s)
            except Exception as e:  # noqa: BLE001 - whatever is wrong with one port, the others are scanned
                log.warning("scan: %s skipped: %s", port, e)
                continue
            if identity is None:
                log.info("scan: nothing answers on %s", port)
            elif identity.split(";")[0].strip().upper() == "FLUKE 123":
                found.append(Found("fluke123", port, identity))
            else:
                log.info("scan: %s is not a supported meter: %r", port, identity)
    return found
