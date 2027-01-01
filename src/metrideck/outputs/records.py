"""What a restarted service must know: the outputs somebody still answered for, and on which unit.

One JSON file in the service folder, keyed by model and endpoint. It is written (atomically) before an ON goes
out; if it cannot be written, the ON does not go out. A new engine for the same model and endpoint inherits the
records, with the identity they were made on: it switches those outputs off once that unit is proven to answer,
and refuses changes until they are off. The Safe State latch is kept the same way: a restart does not lift it.

If the file is damaged, nobody knows any more what it said. It may have been that something is on, or locked, so every
listed instrument counts as locked until a person enables it again."""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

log = logging.getLogger(__name__)

OBLIGATIONS_FILE = "outputs-obligations.json"
_REPLACE_TRIES = 40
_DAMAGED = "MetriDeck (its record of what may still be on was damaged)"      # who has locked them then


def record_key(model: str, endpoint: str) -> str:
    return f"{model}@{str(endpoint).strip().casefold()}"


class ObligationStore:
    def __init__(self, directory: Path, filename: str = OBLIGATIONS_FILE,
                 listed: Callable[[], Iterable[tuple[str, str]]] = lambda: ()) -> None:
        """`listed`: model and endpoint of each instrument to lock if the file turns out to be damaged."""
        self.path, self._listed = Path(directory) / filename, listed
        self._lock = threading.Lock()

    def _bytes(self) -> bytes:
        for attempt in range(_REPLACE_TRIES):
            try:
                return self.path.read_bytes()
            except FileNotFoundError:
                return b"{}"
            except PermissionError:             # Windows: being replaced this very moment
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.05)
        raise AssertionError("unreachable")

    @staticmethod
    def _parsed(raw: bytes) -> dict:
        """`ValueError`: it is damaged."""
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("it is not a list of instruments")
        return data

    def _read(self) -> dict:
        raw = self._bytes()
        try:
            return self._parsed(raw)
        except ValueError as exc:
            return self._locked_instead(raw, exc)

    def _locked_instead(self, raw: bytes, exc: ValueError) -> dict:
        """The damaged file is kept for whoever looks into it. In its place comes one that has every listed instrument
        locked; until that can be written, the damaged one stays, so that a restart does not lift the locks either."""
        now = time.time()
        data = {record_key(model, endpoint): {
                    "model": model, "endpoint": endpoint, "identity": None, "records": [],
                    # (a number that fits no Safe State that anybody has seen)
                    "latch": {"revision": 1 + secrets.randbelow(2 ** 48), "pending": False, "by": _DAMAGED, "at": now}}
                for model, endpoint in self._listed()}
        log.error("%s is damaged (%s): what was left on before is not known. Locked until somebody enables it again: %s",
                  self.path, exc, ", ".join(f"{e['model']} on {e['endpoint']}" for e in data.values()) or "nothing")
        try:
            self.path.with_suffix(".corrupt").write_bytes(raw)
            self._write(data)
        except OSError as failed:
            log.error("%s cannot be replaced: %s", self.path, failed)
        return data

    def load(self, key: str) -> dict | None:
        """`{"model", "endpoint", "identity", "records", "latch"}` for `key`, or None."""
        with self._lock:
            entry = self._read().get(key)
        if not isinstance(entry, dict) or not (entry.get("records") or entry.get("latch")):
            return None
        entry.setdefault("records", [])
        return entry

    def entries(self) -> dict[str, dict]:
        """Everything on record, by key."""
        with self._lock:
            return {key: entry for key, entry in self._read().items() if isinstance(entry, dict)}

    def look(self) -> dict[str, dict]:
        """As `entries`, for whoever is not the service: nothing is changed. `OSError`: it cannot be read, or is damaged."""
        try:
            return {key: entry for key, entry in self._parsed(self._bytes()).items() if isinstance(entry, dict)}
        except ValueError as exc:
            raise OSError(f"{self.path} is damaged: {exc}") from exc

    def save_state(self, key: str, *, model: str, endpoint: str, identity: str | None, records: list[dict],
                   latch: dict | None) -> None:
        """Replace `key`'s records (none: forget them) and its Safe State latch (None: enabled again) in one write, so
        that neither is ever on record without the other. Raises `OSError` if it cannot be written."""
        with self._lock:
            data = self._read()
            old = data.get(key) if isinstance(data.get(key), dict) else {}
            new = {"model": model, "endpoint": endpoint, "identity": identity or old.get("identity"),
                   "records": records, "latch": latch}
            if new["records"] or new["latch"]:
                if data.get(key) == new:
                    return
                data[key] = new
            elif key in data:
                del data[key]
            else:
                return
            self._write(data)

    def _write(self, data: dict) -> None:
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
            except PermissionError:             # Windows: somebody is reading it this very moment
                if attempt == _REPLACE_TRIES - 1:
                    raise
                time.sleep(0.05)
