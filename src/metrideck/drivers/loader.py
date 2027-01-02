"""Plugin & YAML profile discovery (`metrideck.drivers` entry points + bundled/user profiles)."""
from __future__ import annotations

import importlib.metadata
import inspect
import logging
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import platformdirs
import yaml

from ..auxio.profile import IoProfile, load_io_profile
from ..errors import DsoError
from ..instruments.models import MODELS, ModelDescription
from ..transport import SerialScpiTransport, TcpSocketTransport, VisaTransport
from .scpi_profile import ScpiProfile, ScpiProfileDriver, load_profile_file, make_fake_profile_driver

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "metrideck.drivers"
_BUNDLED_PROFILES_DIR = Path(__file__).resolve().parent / "profiles"


@dataclass(frozen=True)
class DriverRegistration:
    """One registered instrument driver or declarative YAML profile."""

    model: ModelDescription
    open_link: Callable[[Any], Any] | None = None
    open_driver: Callable[..., Any] | None = None
    fake_factory: Callable[[], Any] | None = None
    profile: ScpiProfile | None = None
    source: str = "builtin"
    default_port: int | None = None
    io: IoProfile | None = None         # an I/O board (`archetype: io`), which has no `profile`


def user_profiles_dir() -> Path:
    """User-supplied custom YAML profile folder (`METRIDECK_PROFILES_DIR` or platformdirs config/profiles)."""
    env = os.environ.get("METRIDECK_PROFILES_DIR")
    if env:
        return Path(env).resolve()
    return (platformdirs.user_config_path("MetriDeck", appauthor=False, roaming=True) / "profiles").absolute()


def _open_profile_link(profile: ScpiProfile, config: Any):
    """Open the raw transport link for a YAML SCPI profile inside `InstrumentSlot`."""
    endpoint = getattr(config, "address", None) or getattr(config, "port", None)
    raw_opts = getattr(config, "options_dict", None)
    opts = dict(raw_opts if raw_opts is not None else (getattr(config, "options", None) or {}))
    timeout_ms = int(opts.get("timeout_ms", 3000))
    if profile.connection == "tcp":
        tr: Any = TcpSocketTransport.open(
            str(endpoint),
            timeout_ms=timeout_ms,
            default_port=profile.default_port or 5025,
            query_idn=True,
        )
    elif profile.connection == "serial":
        tr = SerialScpiTransport.open(
            str(endpoint),
            baudrate=int(opts.get("baudrate", profile.baudrate)),
            timeout_ms=timeout_ms,
            eol=profile.eol.encode("ascii"),
            dtr=opts.get("dtr", profile.dtr),
            query_idn=True,
        )
    else:
        tr = VisaTransport.open(
            str(endpoint),
            timeout_ms=timeout_ms,
            backend=opts.get("backend", "auto"),
            eol=profile.eol,
            query_idn=True,
        )
    if profile.idn_match and not opts.get("skip_idn_check", False):
        idn = str(getattr(tr, "identity", "") or "")
        if not re.search(profile.idn_match, idn):
            tr.close()
            raise DsoError(
                f"instrument identity {idn!r} on {endpoint} does not match {profile.display_name} "
                f"(expected /{profile.idn_match}/)"
            )
    return tr


def registration_from_profile(profile: ScpiProfile, *, source: str = "yaml") -> DriverRegistration:
    """Build a `DriverRegistration` wrapping a declarative `ScpiProfile`."""
    model = profile.to_model_description()

    def _open_driver(
        endpoint: str | None = None,
        *,
        fake: bool = False,
        timeout_ms: int = 3000,
        options: dict[str, Any] | None = None,
        instrument_id: str | None = None,
        clock: Any = None,
    ) -> ScpiProfileDriver:
        return ScpiProfileDriver.open(
            profile,
            endpoint,
            fake=fake,
            timeout_ms=timeout_ms,
            options=options,
            instrument_id=instrument_id,
            clock=clock,
        )

    return DriverRegistration(
        model=model,
        open_link=lambda cfg: _open_profile_link(profile, cfg),
        open_driver=_open_driver,
        fake_factory=lambda: make_fake_profile_driver(profile),
        profile=profile,
        source=source,
        default_port=profile.default_port,
    )


def registration_from_io_profile(profile: IoProfile, *, source: str = "yaml") -> DriverRegistration:
    """Build a `DriverRegistration` for an I/O board from its description file."""

    def _only_its_controller(_config: Any):
        raise DsoError(f"{profile.display_name} is an I/O board: only its controller in the MetriDeck service talks to it")

    def _open_driver(endpoint: str | None = None, **kwargs: Any):
        from ..auxio.driver import open_io_driver       # (which needs the service, and that the drivers)

        return open_io_driver(profile, endpoint, **kwargs)

    return DriverRegistration(model=profile.to_model_description(), open_link=_only_its_controller, open_driver=_open_driver,
                              io=profile, source=source, default_port=profile.settings.default_port)


def _registration_from_file(path: Path, *, source: str) -> DriverRegistration:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and raw.get("archetype") == "io":
        return registration_from_io_profile(load_io_profile(path), source=source)
    return registration_from_profile(load_profile_file(path), source=source)


class DriverRegistry:
    """Thread-safe central registry of YAML-profile and entry-point instrument drivers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._registrations: dict[str, DriverRegistration] = {}
        self._manual: dict[str, DriverRegistration] = {}
        self._reloading = False
        self._loaded = False
        self._generation = 0

    @property
    def generation(self) -> int:
        return self._generation

    def register(self, reg: DriverRegistration, *, sync_models: bool = False) -> None:
        if reg.model.id in MODELS:
            raise ValueError(
                f"cannot register driver {reg.model.id!r} ({reg.source}): "
                "model id is reserved by a built-in instrument"
            )
        with self._lock:
            prev = self._registrations.get(reg.model.id)
            if prev is not None and prev.source != reg.source:
                log.info("Driver %r (%s) overrides previous registration (%s)", reg.model.id, reg.source, prev.source)
            self._registrations[reg.model.id] = reg
            if not self._reloading:
                self._manual[reg.model.id] = reg
            self._generation += 1
            if sync_models:
                MODELS[reg.model.id] = reg.model

    def unregister(self, model_id: str) -> None:
        with self._lock:
            self._manual.pop(model_id, None)
            if model_id in self._registrations:
                self._registrations.pop(model_id, None)
                self._generation += 1

    def get(self, model_id: str) -> DriverRegistration | None:
        self.ensure_loaded()
        with self._lock:
            return self._registrations.get(model_id)

    def all(self) -> dict[str, DriverRegistration]:
        self.ensure_loaded()
        with self._lock:
            return dict(self._registrations)

    def profiles(self) -> dict[str, ScpiProfile]:
        self.ensure_loaded()
        with self._lock:
            return {
                ident: reg.profile
                for ident, reg in self._registrations.items()
                if reg.profile is not None
            }

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if not self._loaded:
                self.reload()

    def reload(
        self,
        *,
        include_user_profiles: bool = True,
        include_entry_points: bool = True,
        extra_profile_dirs: tuple[Path, ...] = (),
    ) -> None:
        with self._lock:
            self._reloading = True
            try:
                self._registrations.clear()
                from ..instruments.scpi_scopes import scpi_scope_registrations

                for scope_reg in scpi_scope_registrations():
                    self.register(scope_reg)
                self.load_profile_dir(_BUNDLED_PROFILES_DIR, source="bundled-yaml")
                for directory in extra_profile_dirs:
                    self.load_profile_dir(directory, source=f"yaml:{directory}")
                if include_user_profiles:
                    udir = user_profiles_dir()
                    if udir.is_dir():
                        self.load_profile_dir(udir, source="user-yaml")
                if include_entry_points:
                    self.load_entry_points()
                for ident, reg in self._manual.items():
                    self._registrations[ident] = reg
                self._generation += 1
                self._loaded = True
            finally:
                self._reloading = False

    def load_profile_dir(self, directory: Path, *, source: str = "yaml") -> list[ScpiProfile | IoProfile]:
        loaded: list[ScpiProfile | IoProfile] = []
        if not directory.is_dir():
            return loaded
        # Match the import dialog on case-sensitive filesystems, preserving .yaml before .yml.
        paths = [p for p in directory.iterdir() if p.suffix.lower() in (".yaml", ".yml")]
        for path in sorted(paths, key=lambda p: (p.suffix.lower(), p)):
            try:
                reg = _registration_from_file(path, source=f"{source}:{path.name}")
                self.register(reg)
            except Exception as e:  # noqa: BLE001 - malformed or reserved-id profile never crashes startup
                log.warning("Skipping invalid profile %s: %s", path, e)
                continue
            loaded.append(reg.profile or reg.io)
        return loaded

    def load_entry_points(self, eps: Any = None) -> list[str]:
        """Discover plugins declared under `[project.entry-points."metrideck.drivers"]`."""
        names: list[str] = []
        if eps is None:
            try:
                eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
            except Exception as e:  # noqa: BLE001
                log.warning("Failed to query %s entry points: %s", ENTRY_POINT_GROUP, e)
                return names
        for ep in eps:
            try:
                obj = ep.load()
                result = obj() if callable(obj) else obj
                regs = result if isinstance(result, (list, tuple)) else [result]
                for reg in regs:
                    if isinstance(reg, ScpiProfile):
                        reg = registration_from_profile(reg, source=f"entry_point:{ep.name}")
                    if not isinstance(reg, DriverRegistration):
                        raise TypeError(f"expected DriverRegistration or ScpiProfile, got {type(reg).__name__}")
                    self.register(reg)
                    names.append(reg.model.id)
            except Exception as e:  # noqa: BLE001 - isolate broken external plugins
                log.warning("Skipping driver plugin %r: %s", getattr(ep, "name", ep), e)
        return names

    def open_driver(
        self,
        model_id: str,
        endpoint: str | None = None,
        *,
        fake: bool = False,
        timeout_ms: int = 3000,
        options: dict[str, Any] | None = None,
        instrument_id: str | None = None,
        clock: Any = None,
    ):
        """`clock`: for a simulated instrument that shares its time with others. One that has no use for it does not get it."""
        reg = self.get(model_id)
        if reg is None or reg.open_driver is None:
            raise ValueError(f"no driver registered for model {model_id!r}")
        kwargs: dict[str, Any] = {"fake": fake, "timeout_ms": timeout_ms, "options": options}
        try:
            params = inspect.signature(reg.open_driver).parameters
            takes_any = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            accepts_inst_id = "instrument_id" in params or takes_any
            accepts_clock = "clock" in params or reg.io is not None
        except (TypeError, ValueError):
            accepts_inst_id = accepts_clock = False
        if accepts_inst_id:
            kwargs["instrument_id"] = instrument_id
        if accepts_clock and clock is not None:
            kwargs["clock"] = clock
        return reg.open_driver(endpoint, **kwargs)

    def open_for_log(self, model: str, endpoint: str | None, *, instrument_id: str, options: dict, fake: bool,
                     name: str, kind: str = "client", share: bool = True, cancel=None, on_socket=None, wait_s: float | None = None,
                     on_wait=None):
        """Only through the service, for a log or a test plan: carry the connection through built-in factories. Plugins keep
        their own options contract. `share` False: nobody else gets the instrument until it is closed. `wait_s`, `on_wait`: for
        another program to finish with it."""
        from ..service.launch import LogConnection

        reg = self.get(model)
        if not fake and reg and (reg.profile is not None or reg.source == "builtin-scpi-scope"):
            if options.get("direct"):
                raise DsoError(f"{instrument_id}: {name} needs a service connection, and its entry in the instrument list says direct")
            options = {**options, "_log_connection": LogConnection(name, kind, share, cancel, on_socket, wait_s, on_wait)}
        return self.open_driver(model, endpoint, instrument_id=instrument_id, options=options, fake=fake)

    def open_link(self, config: Any):
        reg = self.get(config.model)
        if reg is None or reg.open_link is None:
            return None
        return reg.open_link(config)


REGISTRY = DriverRegistry()
