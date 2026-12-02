"""What a log is: the readings, the cadence and the stop conditions, with one validation rule."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from ..desk.config import atomic_write_text
from ..instruments.models import MODELS
from ..instruments.registry import load_instruments

PRESET_FORMAT = 1


@dataclass(frozen=True)
class ReadingRef:
    """One reading of one instrument, named `<instrument>:<reading>`: "hantek:ch1.freq",
    "fluke123:A.main". Only the first colon splits: a reading may hold more."""

    instrument: str
    reading: str

    @classmethod
    def parse(cls, text: str) -> "ReadingRef":
        instrument, sep, reading = str(text).partition(":")
        if not sep or not instrument or not reading:
            raise ValueError(f"a reading is '<instrument>:<reading>', not {text!r}")
        return cls(instrument, reading)

    @property
    def column(self) -> str:
        """Its CSV column: "hantek.ch1.freq"."""
        return f"{self.instrument}.{self.reading}"

    def __str__(self) -> str:
        return f"{self.instrument}:{self.reading}"


@dataclass(frozen=True)
class LogDefinition:
    """What to log, how often, and when to stop. With both `duration_s` and `max_rows` the log stops
    at whichever comes first. Every entry point (CLI, Log tab, presets) validates through the ctor."""

    name: str
    readings: tuple[ReadingRef, ...]
    interval_s: float
    duration_s: float | None = None
    max_rows: int | None = None
    waveform_every: int | None = None

    def __post_init__(self) -> None:
        validate(self)

    # ---- JSON (presets, the sidecar, the runner's messages) ------------------------------------------

    def to_json(self) -> dict:
        return {"format": PRESET_FORMAT, "name": self.name,
                "readings": [str(ref) for ref in self.readings],
                "interval_s": self.interval_s, "duration_s": self.duration_s,
                "max_rows": self.max_rows, "waveform_every": self.waveform_every}

    @classmethod
    def from_json(cls, data: dict) -> "LogDefinition":
        if not isinstance(data, dict):
            raise ValueError("a log definition is a JSON object")
        try:
            readings = tuple(ref if isinstance(ref, ReadingRef) else ReadingRef.parse(ref)
                             for ref in data["readings"])
            return cls(name=str(data.get("name") or "log"), readings=readings,
                       interval_s=data["interval_s"], duration_s=data.get("duration_s"),
                       max_rows=data.get("max_rows"), waveform_every=data.get("waveform_every"))
        except (KeyError, TypeError) as e:
            raise ValueError(f"not a log definition: {e}") from e

    def save_preset(self, path: str | Path) -> None:
        atomic_write_text(Path(path), json.dumps(self.to_json(), indent=2))

    @classmethod
    def load_preset(cls, path: str | Path) -> "LogDefinition":
        return cls.from_json(json.loads(Path(path).read_bytes().decode("utf-8")))


def validate(definition: LogDefinition) -> None:
    """The one rule a definition must pass, shared by the CLI, the Log tab and every preset."""
    try:
        interval = float(definition.interval_s)
    except (TypeError, ValueError):
        interval = math.nan
    if not math.isfinite(interval) or interval < 0.2:
        raise ValueError(f"the interval must be a finite number of seconds, at least 0.2, "
                         f"not {definition.interval_s!r}")
    if definition.duration_s is not None:
        try:
            duration = float(definition.duration_s)
        except (TypeError, ValueError):
            duration = math.nan
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError(f"the duration must be a finite number of seconds greater than 0, "
                             f"not {definition.duration_s!r}")
    for field in ("max_rows", "waveform_every"):
        value = getattr(definition, field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            raise ValueError(f"{field} must be a whole number of rows, at least 1, not {value!r}")
    if not definition.readings:
        raise ValueError("a log needs at least one reading")
    seen: set[ReadingRef] = set()
    for ref in definition.readings:
        if ref in seen:
            raise ValueError(f"reading {ref} is listed twice")
        seen.add(ref)
    _check_readings_against_models(definition.readings)


def _check_readings_against_models(readings: tuple[ReadingRef, ...]) -> None:
    """Each reading must be one its instrument's model offers (`MODELS[...].readings`) - when the
    instrument registry, or the model id itself, says which model that instrument is."""
    registry: dict[str, str] | None = None
    for ref in readings:
        if registry is None:
            try:
                registry = {config.id: config.model for config in load_instruments()}
            except Exception:                     # noqa: BLE001 - an unreadable registry checks no one
                registry = {}
        model = registry.get(ref.instrument) or (ref.instrument if ref.instrument in MODELS else None)
        if model is None or model not in MODELS:
            continue                              # nothing known about this instrument: nothing to check
        if ref.reading not in MODELS[model].readings:
            raise ValueError(f"{ref.reading!r} is not a reading of {model} "
                             f"({MODELS[model].display_name}); its readings are: "
                             f"{', '.join(MODELS[model].readings)}")
