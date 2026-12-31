"""The configured instruments: the Hantek, plus the meters listed in `instruments.json`; and the scan that
finds meters."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import platformdirs

from ..errors import DsoError
from ..service.endpoint import file_lock, instance_lock, process_alive, read_endpoint, service_dir
from ..transport import format_tcp_address, parse_tcp_address
from .fluke.profiles import PROFILES
from .models import MODELS, all_models

log = logging.getLogger(__name__)

_FORMAT = 1
_WIN_PORT = re.compile(r"COM[1-9][0-9]{0,2}")
_POSIX_PORT = re.compile(r"/dev/(?:(?:tty|cu\.|serial/)[A-Za-z0-9._/-]+|(?:serial|rfcomm|pts/)[0-9]+)")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_CHANGE_WAIT_S = 60.0          # an add, a remove or a scan waits this long for a lock, which a scan holds
_SERVICE_ANSWER_S = 5.0         # a scan waits this long for a running service to say which ports it has
# What a reload that cannot have the lock soon says (the service waits much less long: its client is waiting).
RELOAD_LOCKED = ("the instrument list is locked by another MetriDeck program (a scan?); "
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


def _freeze_option(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_freeze_option(v) for v in value)
    if isinstance(value, dict):
        return tuple(sorted((str(k), _freeze_option(v)) for k, v in value.items()))
    return value


def _thaw_option(value: Any) -> Any:
    if isinstance(value, tuple):
        if value and all(isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str) for item in value):
            return {k: _thaw_option(v) for k, v in value}
        return [_thaw_option(v) for v in value]
    return value


@dataclass(frozen=True)
class InstrumentConfig:
    id: str
    model: str
    port: str | None = None
    address: str | None = None
    options: tuple[tuple[str, Any], ...] = ()

    @property
    def endpoint(self) -> str:
        return self.port or self.address or "usb"

    @property
    def options_dict(self) -> dict[str, Any]:
        return {k: _thaw_option(v) for k, v in self.options}


HANTEK = InstrumentConfig("hantek", "dso2d15", None)     # always there, and never in the file


def normalize_port(port: str) -> str:
    """`com6` and `\\\\.\\COM6` are both `COM6`; POSIX device paths like `/dev/ttyACM0` preserve case."""
    stripped = port.removeprefix("\\\\.\\")
    if stripped.startswith("/"):
        return stripped
    return stripped.upper()


def _valid_port(port: str) -> bool:
    if _WIN_PORT.fullmatch(port):
        return True
    return bool(_POSIX_PORT.fullmatch(port) and ".." not in port.split("/") and not port.endswith("/"))


def instruments_path() -> Path:
    """The registry file: METRIDECK_INSTRUMENTS, else platformdirs user config / instruments.json."""
    env = os.environ.get("METRIDECK_INSTRUMENTS")
    if env:
        return Path(env).resolve()       # absolute: the spawned service runs in another folder
    path = platformdirs.user_config_path("MetriDeck", appauthor=False, roaming=True)
    return (path / "instruments.json").absolute()


def _normalize_address(address: str, *, connection: str, default_port: int | None = None) -> str:
    raw = str(address or "").strip()
    if connection == "tcp":
        host, port = parse_tcp_address(raw, default_port=default_port or 5025)
        return format_tcp_address(host, port)
    if connection == "visa":
        if not raw or "::" not in raw:
            raise ValueError(f"invalid VISA resource {address!r}; expected e.g. USB0::0x...::INSTR")
        return raw
    raise ValueError(f"unsupported address connection {connection!r}")


def normal_endpoint(endpoint: str | None, *, connection: str, default_port: int | None = None) -> str | None:
    """An address or port as the registry would write it, so that two ways of writing one compare equal."""
    if not endpoint:
        return None
    if connection == "serial":
        return normalize_port(str(endpoint))
    kind = "visa" if "::" in str(endpoint) and "://" not in str(endpoint) else "tcp"
    return _normalize_address(str(endpoint), connection=kind, default_port=default_port)


def _validate(entry: object, others: list[InstrumentConfig]) -> InstrumentConfig:
    """The one rule for an entry, loaded or about to be added. `others` are the entries already accepted."""
    if not isinstance(entry, dict):
        raise ValueError("not an object")
    known_models = all_models()
    model, port, address, ident = entry.get("model"), entry.get("port"), entry.get("address"), entry.get("id")
    if not isinstance(model, str) or model not in known_models or not known_models[model].addable:
        addable = ", ".join(m.id for m in known_models.values() if m.addable)
        raise ValueError(f"unknown model {model!r}; choose from {addable}")
    desc = known_models[model]
    norm_port: str | None = None
    norm_addr: str | None = None
    if desc.connection == "serial":
        if not isinstance(port, str) or not _valid_port(normalize_port(port)):
            raise ValueError(f"invalid port {port!r}; expected a serial port such as COM6 or /dev/ttyACM0")
        norm_port = normalize_port(port)
    elif desc.connection in ("tcp", "visa"):
        raw_addr = address if address is not None else port
        if not isinstance(raw_addr, str) or not raw_addr.strip():
            expected = "tcp://192.168.1.50:5025" if desc.connection == "tcp" else "USB0::...::INSTR"
            raise ValueError(f"invalid address {raw_addr!r}; expected {expected}")
        from ..drivers.loader import REGISTRY

        reg = REGISTRY.get(model)
        default_port = (
            reg.default_port
            if (reg is not None and reg.default_port is not None)
            else (reg.profile.default_port if (reg is not None and reg.profile is not None) else None)
        )
        norm_addr = _normalize_address(raw_addr, connection=desc.connection, default_port=default_port)
    else:
        raise ValueError(f"model {model!r} uses unsupported connection {desc.connection!r}")

    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise ValueError(f"invalid id {ident!r}; use up to 32 of a-z, 0-9 and '-', not starting with '-'")
    if ident == HANTEK.id:
        raise ValueError(f"the id {ident!r} is reserved")
    raw_opts = entry.get("options")
    opts_tuple: tuple[tuple[str, Any], ...] = ()
    if raw_opts is not None:
        if not isinstance(raw_opts, dict):
            raise ValueError("options must be an object")
        opts_tuple = tuple(sorted((str(k), _freeze_option(v)) for k, v in raw_opts.items()))
    for other in others:
        if other.id == ident:
            raise ValueError(f"the id {ident!r} is already used")
        if norm_port is not None and other.port == norm_port:
            raise ValueError(f"port {norm_port} is already used by {other.id!r}")
        if norm_addr is not None and other.address == norm_addr:
            raise ValueError(f"address {norm_addr} is already used by {other.id!r}")
    return InstrumentConfig(ident, model, norm_port, norm_addr, opts_tuple)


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


def entries_of_unknown_models(path: Path | None = None) -> list[tuple[str, str, str]]:
    """`(id, model, port or address)` of the entries that `load_instruments` leaves out because nobody knows their model: the
    file that describes it is gone or has a mistake."""
    path = Path(path) if path is not None else instruments_path()
    try:
        entries = json.loads(_retry_sharing(path.read_bytes).decode("utf-8-sig"))["instruments"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    known, found = all_models(), []
    for entry in entries if isinstance(entries, list) else ():
        ident, model = (entry.get("id"), entry.get("model")) if isinstance(entry, dict) else (None, None)
        if isinstance(ident, str) and isinstance(model, str) and model not in known:
            found.append((ident, model, str(entry.get("port") or entry.get("address") or "")))
    return found


def service_reported(*, configured: Iterable[InstrumentConfig] | None = None) -> dict[str, InstrumentConfig]:
    """Every instrument the running v2 service has that the instrument list does not name, keyed by id.

    This is how a model the registry refuses to hold is still reachable: the Fluke 190 is `addable=False`, so
    the only 190 there is before the bench is the simulated slot of a fake service
    (`METRIDECK_FAKE_FLUKE190`), and what that service reports is the only place its id, model and port are
    written down. Nothing is started here: it asks the service that is already running, if there is one, and a
    service that does not answer or speaks only protocol 1 reports nothing, which leaves the registry alone.

    `configured` is the list to compare against (read when not given), so a caller that has just read it does
    not read the file twice."""
    from ..service import launch                    # launch imports this module

    configured = load_instruments() if configured is None else list(configured)
    known = {config.id for config in configured}
    ep = read_endpoint()
    if ep is None or not process_alive(ep.pid):
        return {}
    status = launch.fetch_status(ep, _SERVICE_ANSWER_S, protocol=2)
    # a status is another program's bytes. Anything that is not an instrument list reports nothing at all, and
    # one entry that is not an entry skips only itself: a command line never sees an exception from here.
    entries = status.get("instruments") if isinstance(status, dict) else None
    if not isinstance(entries, dict):
        return {}
    reported: dict[str, InstrumentConfig] = {}
    for ident, entry in entries.items():
        if not isinstance(ident, str) or ident in known:
            continue                                # the registry already says what it says
        if not isinstance(entry, dict) or not isinstance(entry.get("model"), str):
            continue
        port = entry.get("port")
        reported[ident] = InstrumentConfig(ident, entry["model"], port if isinstance(port, str) else None)
    return reported


def find_instrument(name: str, *, configs: list[InstrumentConfig] | None = None) -> InstrumentConfig | None:
    """The instrument `name`, as the instrument list says it is, or as the running v2 service reports it when
    the list does not name it. The one lookup every entry point resolves a name through - `-i`, the `fluke`
    group, a log's readings - so an instrument only the service knows about is found the same way everywhere.
    None when neither has it, which is for the caller to say in its own words."""
    configs = load_instruments() if configs is None else configs
    for config in configs:
        if config.id == name:
            return config
    return service_reported(configured=configs).get(name)


def _locked(path: Path, wait_s: float) -> contextlib.AbstractContextManager[None]:
    """Hold the registry's exclusive lock (a lock on `<file>.lock`, between threads and processes). Not
    re-entrant. Raises RegistryLocked after `wait_s`.

    It is held by an add or a remove, by a scan for its whole run, and by a running service's reload from
    reading the list until the new slots are published. A scan and a reload take the service folder's lock
    (`instance_lock`) first. The reload takes both before `ScopeService._state`; nothing takes them while
    holding that, so `status`, which a scan asks for, never waits for them."""
    lock_path = path.with_name(f"{path.name}.lock")
    return file_lock(lock_path, wait_s, lambda: RegistryLocked(
        f"could not lock {lock_path} within {wait_s:g} s: another program is changing the instrument list or "
        "scanning for instruments"))


def registry_lock(path: Path | None = None, *, wait_s: float) -> contextlib.AbstractContextManager[None]:
    """The lock of the registry at `path` (default: `instruments_path()`): see `_locked`."""
    return _locked(Path(path) if path is not None else instruments_path(), wait_s)


def _serialize_config(c: InstrumentConfig) -> dict[str, Any]:
    out: dict[str, Any] = {"id": c.id, "model": c.model}
    if c.port is not None:
        out["port"] = c.port
    if c.address is not None:
        out["address"] = c.address
    if c.options:
        out["options"] = dict(c.options)
    return out


def _save(path: Path, configured: list[InstrumentConfig]) -> None:
    data = {"format": _FORMAT, "instruments": [_serialize_config(c) for c in configured]}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")       # only the lock holder writes
    try:
        tmp.write_bytes(json.dumps(data, indent=2).encode("utf-8"))
        _retry_sharing(lambda: os.replace(tmp, path))
    finally:
        tmp.unlink(missing_ok=True)


def free_id(model: str, configs: Iterable[InstrumentConfig]) -> str:
    """The id of one more instrument of this model, if nobody gives it another: `<model>`, `<model>-2`, `<model>-3`, ..."""
    taken, ident, number = {c.id for c in configs}, model, 2
    while ident in taken:
        ident, number = f"{model}-{number}", number + 1
    return ident


def add_instrument(model: str, port: str | None = None, *, id: str | None = None,  # noqa: A002
                   address: str | None = None, options: dict[str, Any] | None = None,
                   path: Path | None = None) -> InstrumentConfig:
    """Add an instrument. The default id is the model id, then `<model>-2`, `<model>-3`, ...
    Raises ValueError, and changes nothing, if the new entry or the present file is invalid."""
    path = Path(path) if path is not None else instruments_path()
    with _locked(path, _CHANGE_WAIT_S):
        configs = load_instruments(path, strict=True)
        if id is None:
            id = free_id(model, configs)  # noqa: A001
        raw: dict[str, Any] = {"id": id, "model": model}
        if port is not None:
            raw["port"] = port
        if address is not None:
            raw["address"] = address
        if options:
            raw["options"] = dict(options)
        new = _validate(raw, configs[1:])
        _check_options(new)
        _save(path, [*configs[1:], new])
    return new


def _check_options(config: InstrumentConfig) -> None:
    """The options of an I/O board are settings of its description file, and have to fit it."""
    from ..drivers.loader import REGISTRY

    registration = REGISTRY.get(config.model)
    if registration is not None and registration.io is not None:
        registration.io.with_options(config.options_dict)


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
        raise DsoError("scanning needs pyserial. Install metrideck[fluke] and check that the unrelated "
                       "'serial' package is not shadowing pyserial.") from e
    return [port.device for port in list_ports.comports()]


def free_ports(found: Iterable[str], configured: Iterable[InstrumentConfig]) -> list[str]:
    """Those of `found` that no instrument of the list has, each once."""
    taken = {normalize_port(c.port) for c in configured if c.port}
    return [port for port in dict.fromkeys(map(normalize_port, found)) if port not in taken]


def _service_endpoint():
    """The running service's endpoint, or None if there is no endpoint file. A file that exists but cannot be
    read (its writer holds it for a moment, or it is damaged) is read again for up to a second, then is an
    error: it may belong to a live service, whose ports must not be probed."""
    path = service_dir() / "service.json"
    for attempt in range(_SHARING_TRIES):
        ep = read_endpoint()
        if ep is not None or not path.exists():
            return ep
        if attempt < _SHARING_TRIES - 1:
            time.sleep(_SHARING_PAUSE_S)
    raise DsoError(f"{path} cannot be read, so the scan cannot tell whether a MetriDeck service owns a port; "
                   "no port was scanned. Try again (if no MetriDeck service is running, delete that file)")


def _reserved_ports() -> set[str]:
    """The ports the running service has, or is about to have, a slot on (none if no service is running). A
    slot being removed keeps its port until it has closed it, though the registry no longer lists it.

    A service is running if the endpoint file names a live process. One that then does not answer, a stopping
    one included, may own any port: DsoError."""
    from ..service import launch                    # launch imports this module

    ep = _service_endpoint()
    if ep is None or not process_alive(ep.pid):
        return set()
    # the service answers without either lock
    status = launch.fetch_status(ep, _SERVICE_ANSWER_S, protocol=2)
    if status is None:
        raise DsoError(f"the running MetriDeck service (PID {ep.pid}) did not answer, so the scan cannot tell "
                       "which ports it owns; no port was scanned. Try again (if no MetriDeck service is "
                       f"running, delete {service_dir() / 'service.json'})")
    # an older service has no such field: it knows only the scope, which is on no serial port
    return {normalize_port(port) for port in status.get("reserved_ports", ())}


def _is_openlcr_identity(line: str) -> bool:
    """True when an `*IDN?` reply identifies an OpenLCR device (e.g. `FNIRSI,LC1020E,0,OpenLCR v1.0.0`)."""
    parts = [part.strip() for part in line.split(",")]
    if len(parts) < 4:
        return False
    upper = line.upper()
    return "OPENLCR" in upper or (parts[0].upper() == "FNIRSI" and parts[1].upper() == "LC1020E")


def _probe_openlcr(port: str, timeout_s: float, open_port: Callable[..., Any] | None = None) -> str | None:
    """Non-destructive OpenLCR `*IDN?` probe at 115200 8N1 (DTR=True).

    Only called on a port that did not answer Fluke `ID`. Clears any partial line left by the Fluke probe
    with an LF + `*CLS` before querying `*IDN?`, and closes the port in all cases.
    """
    from .fluke import link as fluke_link

    opener = open_port or fluke_link._open_serial
    read_timeout = min(max(timeout_s, 0.05), 0.5)
    ser = opener(port, 115200, timeout=read_timeout, write_timeout=1)
    try:
        if hasattr(ser, "dtr"):
            with contextlib.suppress(OSError, ValueError):
                ser.dtr = True
        if hasattr(ser, "reset_input_buffer"):
            with contextlib.suppress(OSError):
                ser.reset_input_buffer()
        # Flush any partial line left by the Fluke `\x1b\x11ID\r` probe, clear the resulting parse error,
        # then ask `*IDN?`. None of these alter measurement settings.
        ser.write(b"\n*CLS\n*IDN?\n")
        deadline = time.monotonic() + max(timeout_s, 0.1)
        buf = bytearray()
        while time.monotonic() < deadline:
            chunk = ser.read(1)
            if not chunk:
                break
            if chunk == b"\n":
                line = buf.decode("ascii", "replace").strip()
                buf.clear()
                if not line or line.upper().startswith("ERR "):
                    continue
                return line
            if len(buf) < 512:
                buf.extend(chunk)
        if buf:
            line = buf.decode("ascii", "replace").strip()
            if line and not line.upper().startswith("ERR "):
                return line
        return None
    finally:
        try:
            ser.close()
        except OSError as e:
            log.warning("closing %s failed: %s", port, e)


def _addable_model_for(identity: str) -> str | None:
    """The addable model whose profile's `id_match` takes this `ID` reply, or None. Only addable models are
    offered: a 190 answers a scan too, and is left alone (`MODELS[...].addable` is False for it)."""
    for model_id, profile in PROFILES.items():
        if MODELS[model_id].addable and profile.id_match(identity):
            return model_id
    if MODELS["openlcr"].addable and _is_openlcr_identity(identity):
        return "openlcr"
    if identity.startswith("hantek2xx2-fw,"):           # a handheld scope: it answers the `*IDN?` for an OpenLCR
        return "hantek-2xx2"
    return None


def scan(*, list_ports: Callable[[], list[str]] | None = None, open_port: Callable[..., Any] | None = None,
         timeout_s: float = 1.5) -> list[Found]:
    """Look for meters on the serial ports that are neither configured nor reserved by the running service.
    Nothing is added, and no meter's state is changed.

    The service folder's lock and the registry's are held throughout, so neither the list nor the service's
    slots can gain a port meanwhile (whatever list the service reads, and while one is starting): the scan
    never speaks on a port the service may use. A port that cannot be opened, or that does not answer (each of
    two Fluke speeds and an OpenLCR fallback has `timeout_s`), is logged and skipped. Raises, with no port
    opened, if the list cannot be read in full or a running service does not say which ports it has."""
    from .fluke.link import SerialLink

    path = instruments_path()
    with instance_lock(wait_s=_CHANGE_WAIT_S), _locked(path, _CHANGE_WAIT_S):
        taken = {config.port for config in load_instruments(path, strict=True)} | _reserved_ports()
        found = []
        for port in dict.fromkeys(map(normalize_port, (list_ports or _computer_ports)())):
            if port in taken:
                continue
            try:
                identity = SerialLink(port, open_port=open_port).identify_only(timeout_s)
                if identity is None:
                    identity = _probe_openlcr(port, timeout_s, open_port=open_port)
            except Exception as e:  # noqa: BLE001 - whatever is wrong with one port, the others are scanned
                log.warning("scan: %s skipped: %s", port, e)
                continue
            if identity is None:
                log.info("scan: nothing answers on %s", port)
            elif (model := _addable_model_for(identity)) is not None:
                found.append(Found(model, port, identity))
            else:
                log.info("scan: %s is not a supported meter: %r", port, identity)
    return found
