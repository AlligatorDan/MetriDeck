"""MetriDeck settings: a small JSON file in the user config directory."""
from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import platformdirs

from ._record_lock import record_lock

log = logging.getLogger(__name__)

_READ_TRIES, _READ_WAIT_S = 5, 0.1
_BY_ENTRY = ("report_sections", "window", "math")       # two windows may have changed different entries of these


def documents_dir() -> Path:
    """The user's Documents folder (honours OneDrive redirection); Home/Documents if it can't be resolved."""
    try:
        return platformdirs.user_documents_path()
    except Exception:  # noqa: BLE001
        return Path.home() / "Documents"


def _docs(sub: str) -> Path:
    return documents_dir() / "MetriDeck" / sub


def default_config_path() -> Path:
    env = os.environ.get("METRIDECK_DESK_CONFIG")
    if env:
        return Path(env)
    return platformdirs.user_config_path("MetriDeck", appauthor=False, roaming=True) / "metrideck.json"


@dataclass
class DeskConfig:
    captures_dir: Path = field(default_factory=lambda: _docs("captures"))
    reports_dir: Path = field(default_factory=lambda: _docs("reports"))
    logs_dir: Path = field(default_factory=lambda: _docs("logs"))
    runs_dir: Path = field(default_factory=lambda: _docs("runs"))       # a folder for each run of a test plan
    theme: str = "dark"                                   # "dark" | "light"
    report_sections: dict = field(default_factory=dict)   # empty = defaults
    window: dict = field(default_factory=dict)            # geometry etc.
    math: dict[str, list[dict]] = field(default_factory=dict)   # device id -> its math-channel definitions
    meter_deck: dict = field(default_factory=dict)        # Meters tab configurable watch-deck layout
    open_port: dict = field(default_factory=dict)         # I/O tab: the port that was open last without a board
    path: Path | None = field(default=None, repr=False, compare=False)   # where save() writes; not stored
    problem: str = field(default="", repr=False, compare=False)          # why the defaults stand in for the file
    _loaded: dict | None = field(default=None, repr=False, compare=False)       # what was loaded or saved last

    @classmethod
    def load(cls, path: Path | None = None) -> "DeskConfig":
        p = Path(path) if path is not None else default_config_path()
        cfg = cls(path=p)
        try:
            raw = _read_settings(p)
        except OSError as e:
            cfg.problem = f"The settings file {p} cannot be read ({e}): the defaults are used"
            raw = {}
        except ValueError:
            cfg.problem = f"The settings file {p} is damaged: the defaults are used. It is kept as a copy at the next save"
            raw = {}
        if cfg.problem:
            log.warning(cfg.problem)
        cfg._take(raw or {})
        cfg._loaded = copy.deepcopy(cfg._data())
        return cfg

    def _take(self, raw: dict) -> None:
        cfg = self
        for key in ("captures_dir", "reports_dir", "logs_dir", "runs_dir"):
            if isinstance(raw.get(key), str) and raw[key]:
                setattr(cfg, key, Path(raw[key]))
        if raw.get("theme") in ("dark", "light"):
            cfg.theme = raw["theme"]
        if isinstance(raw.get("report_sections"), dict):
            cfg.report_sections = {str(k): bool(v) for k, v in raw["report_sections"].items()}
        if isinstance(raw.get("window"), dict):
            cfg.window = raw["window"]
        if isinstance(raw.get("math"), dict):
            cfg.math = {str(k): v for k, v in raw["math"].items() if isinstance(v, list)}
        if isinstance(raw.get("meter_deck"), dict):
            cfg.meter_deck = dict(raw["meter_deck"])
        if isinstance(raw.get("open_port"), dict):
            cfg.open_port = dict(raw["open_port"])

    def save(self) -> None:
        """Write what was changed here. What another window has changed since stays, and so does a file that cannot be
        read: a damaged one as a copy beside it, and for one that is locked this raises OSError."""
        p = self.path if self.path is not None else default_config_path()
        ours = copy.deepcopy(self._data())
        with record_lock(p):
            try:
                stored = _read_settings(p)
            except ValueError:
                _set_aside(p)
                stored = None
            data = ours if stored is None or self._loaded is None else _merged(self._loaded, ours, stored)
            atomic_write_text(p, json.dumps(data, indent=2))
        self._loaded = ours

    def _data(self) -> dict:
        return {"captures_dir": str(self.captures_dir), "reports_dir": str(self.reports_dir),
                "logs_dir": str(self.logs_dir), "runs_dir": str(self.runs_dir),
                "theme": self.theme, "report_sections": self.report_sections, "window": self.window,
                "math": self.math, "meter_deck": self.meter_deck, "open_port": self.open_port}


def _read_settings(path: Path) -> dict | None:
    """What the file holds; None if there is none. OSError: it cannot be read now. ValueError: it is damaged."""
    for left in reversed(range(_READ_TRIES)):
        try:
            raw = json.loads(path.read_bytes().decode("utf-8"))
            break
        except FileNotFoundError:
            return None
        except OSError:                                     # locked for a moment, by OneDrive or a virus scanner
            if not left:
                raise
            time.sleep(_READ_WAIT_S)
    if not isinstance(raw, dict):
        raise ValueError("it is not a JSON object")
    return raw


def _set_aside(path: Path) -> None:
    n = 1
    while (copy_to := path.with_name(f"{path.stem}.damaged{'' if n == 1 else f'-{n}'}{path.suffix}")).exists():
        n += 1
    os.replace(path, copy_to)
    log.warning("the damaged settings file was kept as %s", copy_to)


def _merged(loaded: dict, ours: dict, stored: dict) -> dict:
    """`stored` with what `ours` has changed since `loaded`."""
    out = dict(stored)
    for key, value in ours.items():
        before, there = loaded.get(key), stored.get(key)
        if value == before and key in stored:
            continue
        if key in _BY_ENTRY and isinstance(there, dict) and isinstance(before, dict):
            both = {k: v for k, v in there.items() if k in value or k not in before}
            value = both | {k: v for k, v in value.items() if k not in before or v != before[k]}
        out[key] = value
    return out


class DeviceMath:
    """The math-channel definitions kept for each device (by device id), in the desk config."""

    def __init__(self, config: DeskConfig, save: Callable[[], None] | None = None):
        self._config = config
        self._save = save if save is not None else (lambda: config.save())

    def get(self, device_id: str) -> list[dict]:
        return copy.deepcopy(self._config.math.get(device_id, []))

    def set(self, device_id: str, math: list[dict]) -> None:
        self._config.math[device_id] = copy.deepcopy(list(math))
        try:
            self._save()
        except OSError as e:
            log.warning("could not save the math channels for %s: %s", device_id, e)


_REPLACE_TRIES = 5
_REPLACE_WAIT_S = 0.02


def _replace_with_retry(src: str | Path, dst: Path) -> None:
    """`os.replace`, retrying briefly on Windows sharing violations (`WinError 5`/`32`) when a
    concurrent background reader (e.g. `CaptureLister`) holds a transient read handle on `dst`."""
    delay = _REPLACE_WAIT_S
    for attempt in range(_REPLACE_TRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == _REPLACE_TRIES - 1:
                raise
        time.sleep(delay)
        delay *= 2


def atomic_write_text(path: Path, text: str) -> None:
    """`atomic_write_bytes`, in UTF-8."""
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """To a temp file beside `path`, then os.replace (with Windows sharing-violation retry)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
