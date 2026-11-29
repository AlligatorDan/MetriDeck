"""Where the running service advertises its port and token."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("hantek_dso2000.service")
_FILE = "service.json"


@dataclass(frozen=True)
class Endpoint:
    port: int
    token: str
    pid: int


def service_dir() -> Path:
    env = os.environ.get("DSO_SERVICE_DIR")
    if env:
        path = Path(env)
    else:
        local = os.environ.get("LOCALAPPDATA")
        path = (Path(local) / "hantek_dso2000" / "service") if local else Path.home() / ".hantek_dso2000" / "service"
    path = path.resolve()          # absolute: the spawned service runs with the service dir as its cwd
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_endpoint(ep: Endpoint, directory: Path | None = None) -> None:
    directory = directory if directory is not None else service_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / _FILE
    tmp = directory / f"{_FILE}.{os.getpid()}.tmp"
    tmp.write_bytes(json.dumps({"port": ep.port, "token": ep.token, "pid": ep.pid}).encode("utf-8"))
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
