"""The configured instruments: the Hantek, plus the meters listed in `instruments.json`."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from ..errors import DsoError
from .models import MODELS

log = logging.getLogger(__name__)

_FORMAT = 1
_PORT = re.compile(r"COM[1-9][0-9]{0,2}")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_LOCK_WAIT_S = 5.0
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
def _locked(path: Path) -> Iterator[None]:
    """Hold the registry's exclusive lock (a lock on `<file>.lock`, between threads and processes)."""
    import msvcrt

    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    with open(lock_path, "a+b") as lock:
        deadline = time.monotonic() + _LOCK_WAIT_S
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise DsoError(f"could not lock {lock_path} within {_LOCK_WAIT_S:g} s: "
                                   "another program is changing the instrument list") from e
                time.sleep(0.05)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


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
    with _locked(path):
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
    with _locked(path):
        configured = load_instruments(path, strict=True)[1:]
        kept = [c for c in configured if c.id != id]
        if len(kept) == len(configured):
            raise ValueError(f"no instrument {id!r} in {path}")
        _save(path, kept)
