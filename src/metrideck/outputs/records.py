"""What a restarted service must know: the outputs somebody still answered for, and on which unit.

One JSON file in the service folder, keyed by model and endpoint. It is written (atomically) before an ON goes
out; if it cannot be written, the ON does not go out. A new engine for the same model and endpoint inherits the
records, with the identity they were made on: it switches those outputs off once that unit is proven to answer,
and refuses changes until they are off. The Safe State latch is kept the same way: a restart does not lift it."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

OBLIGATIONS_FILE = "outputs-obligations.json"
_REPLACE_TRIES = 40


def record_key(model: str, endpoint: str) -> str:
    return f"{model}@{str(endpoint).strip().casefold()}"


class ObligationStore:
    def __init__(self, directory: Path) -> None:
        self.path = Path(directory) / OBLIGATIONS_FILE
        self._lock = threading.Lock()

    def _read(self) -> dict:
        for attempt in range(_REPLACE_TRIES):
            try:
                text = self.path.read_text("utf-8")
                break
            except FileNotFoundError:
                return {}
            except PermissionError:             # Windows: being replaced this very moment
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.05)
        try:
            data = json.loads(text)
        except ValueError as exc:
            # kept for whoever looks into it; what it said can no longer be acted on
            log.error("%s cannot be read (%s): outputs left on before a restart are not known", self.path, exc)
            try:
                os.replace(self.path, self.path.with_suffix(".corrupt"))
            except OSError:
                pass
            return {}
        return data if isinstance(data, dict) else {}

    def load(self, key: str) -> dict | None:
        """`{"model", "endpoint", "identity", "records", "latch"}` for `key`, or None."""
        with self._lock:
            entry = self._read().get(key)
        if not isinstance(entry, dict) or not (entry.get("records") or entry.get("latch")):
            return None
        entry.setdefault("records", [])
        return entry

    def save(self, key: str, *, model: str, endpoint: str, identity: str | None, records: list[dict]) -> None:
        """Replace `key`'s records (none: forget them). Raises `OSError` if it cannot be written."""
        self._update(key, model=model, endpoint=endpoint, identity=identity, records=records)

    def save_latch(self, key: str, *, model: str, endpoint: str, identity: str | None, latch: dict | None) -> None:
        """Replace `key`'s Safe State latch (None: enabled again). Raises `OSError` if it cannot be written."""
        self._update(key, model=model, endpoint=endpoint, identity=identity, latch=latch)

    def save_state(self, key: str, *, model: str, endpoint: str, identity: str | None, records: list[dict],
                   latch: dict | None) -> None:
        """Replace both in one write, so that neither is ever on record without the other. Raises `OSError` if
        it cannot be written."""
        self._update(key, model=model, endpoint=endpoint, identity=identity, records=records, latch=latch)

    _UNSET = object()

    def _update(self, key: str, *, model: str, endpoint: str, identity: str | None, records: Any = _UNSET,
                latch: Any = _UNSET) -> None:
        with self._lock:
            data = self._read()
            old = data.get(key) if isinstance(data.get(key), dict) else {}
            new = {"model": model, "endpoint": endpoint, "identity": identity or old.get("identity"),
                   "records": (old.get("records") or []) if records is self._UNSET else (records or []),
                   "latch": old.get("latch") if latch is self._UNSET else latch}
            if new["records"] or new["latch"]:
                if data.get(key) == new:
                    return
                data[key] = new
            elif key in data:
                del data[key]
            else:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            for attempt in range(_REPLACE_TRIES):
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:         # Windows: somebody is reading it this very moment
                    if attempt == _REPLACE_TRIES - 1:
                        raise
                    time.sleep(0.05)
