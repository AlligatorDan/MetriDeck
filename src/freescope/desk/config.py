"""FreeScope settings: a small JSON file in %APPDATA%."""
from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)


def documents_dir() -> Path:
    """The user's Documents folder (honours OneDrive redirection); Home/Documents if it can't be resolved."""
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [("d1", wintypes.DWORD), ("d2", wintypes.WORD), ("d3", wintypes.WORD),
                        ("d4", ctypes.c_ubyte * 8)]

        g = uuid.UUID("FDD39AD0-238F-46AF-ADB4-6C85480369C7")      # FOLDERID_Documents
        guid = _GUID(g.time_low, g.time_mid, g.time_hi_version, (ctypes.c_ubyte * 8)(*g.bytes[8:]))
        out = ctypes.c_wchar_p()
        fn = ctypes.windll.shell32.SHGetKnownFolderPath
        fn.argtypes = [ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
        fn.restype = ctypes.c_long
        try:
            if fn(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0 and out.value:
                return Path(out.value)
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception:
        pass
    return Path.home() / "Documents"


def _docs(sub: str) -> Path:
    return documents_dir() / "FreeScope" / sub


def default_config_path() -> Path:
    env = os.environ.get("FREESCOPE_DESK_CONFIG")
    if env:
        return Path(env)
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "freescope" / "freescope.json"


@dataclass
class DeskConfig:
    captures_dir: Path = field(default_factory=lambda: _docs("captures"))
    reports_dir: Path = field(default_factory=lambda: _docs("reports"))
    logs_dir: Path = field(default_factory=lambda: _docs("logs"))
    theme: str = "dark"                                   # "dark" | "light"
    report_sections: dict = field(default_factory=dict)   # empty = defaults
    window: dict = field(default_factory=dict)            # geometry etc.
    math: dict[str, list[dict]] = field(default_factory=dict)   # device id -> its math-channel definitions
    path: Path | None = field(default=None, repr=False, compare=False)   # where save() writes; not stored

    @classmethod
    def load(cls, path: Path | None = None) -> "DeskConfig":
        p = Path(path) if path is not None else default_config_path()
        cfg = cls(path=p)
        try:
            raw = json.loads(p.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            return cfg
        if not isinstance(raw, dict):
            return cfg
        for key in ("captures_dir", "reports_dir", "logs_dir"):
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
        return cfg

    def save(self) -> None:
        p = self.path if self.path is not None else default_config_path()
        data = {"captures_dir": str(self.captures_dir), "reports_dir": str(self.reports_dir),
                "logs_dir": str(self.logs_dir),
                "theme": self.theme, "report_sections": self.report_sections, "window": self.window,
                "math": self.math}
        atomic_write_text(p, json.dumps(data, indent=2))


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


def atomic_write_text(path: Path, text: str) -> None:
    """UTF-8 bytes to a temp file beside `path`, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
