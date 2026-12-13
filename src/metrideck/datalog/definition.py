"""What a log is: the readings, the cadence and the stop conditions, with one validation rule."""
from __future__ import annotations

import json
import math
import numbers
from collections.abc import Mapping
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
        """The one rule, and the one normalisation: what an accepted definition holds is a float for the
        two cadences and a plain int for the two row counts, so the runner can do arithmetic with them
        as they are."""
        interval_s, duration_s, max_rows, waveform_every = validate(self)
        object.__setattr__(self, "interval_s", interval_s)
        object.__setattr__(self, "duration_s", duration_s)
        object.__setattr__(self, "max_rows", max_rows)
        object.__setattr__(self, "waveform_every", waveform_every)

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


def validate(definition: LogDefinition,
             models: Mapping[str, str] | None = None) -> tuple[float, float | None, int | None, int | None]:
    """The one rule a definition must pass, shared by the CLI, the Log tab and every preset.

    `models` is what the caller resolved each instrument to - the instrument list first, then what the running
    service reports - and an instrument it names is checked against that model. An entry point that can resolve
    its instruments should pass it: see `_check_readings_against_models`.

    Returns the cadence as the numbers the definition now holds: `interval_s` and `duration_s` are
    floats, `max_rows` and `waveform_every` plain ints, so whatever a caller accepts it can do
    arithmetic with. Anything that is not really a number - a quoted `"0.5"`, a `True`, a NaN, an
    out-of-range cadence - is refused here rather than reaching the runner."""
    interval_s = _seconds(definition.interval_s, "the interval",
                         "a finite number of seconds, at least 0.2", lambda v: v < 0.2)
    duration_s = None
    if definition.duration_s is not None:
        duration_s = _seconds(definition.duration_s, "the duration",
                              "a finite number of seconds greater than 0", lambda v: v <= 0)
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
    _check_readings_against_models(definition.readings, models=models)
    return interval_s, duration_s, definition.max_rows, definition.waveform_every


def _seconds(value, name: str, rule: str, too_small) -> float:
    """One cadence as a real number: no strings, no flags, no complex, finite and in range."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be {rule}, not {value!r}")
    seconds = float(value)
    if not math.isfinite(seconds) or too_small(seconds):
        raise ValueError(f"{name} must be {rule}, not {value!r}")
    return seconds


def _check_readings_against_models(readings: tuple[ReadingRef, ...],
                                   models: Mapping[str, str] | None = None) -> None:
    """Each reading must be one its instrument's model offers (`MODELS[...].readings`).

    `models` is the answer to "which model is this instrument?" from a caller that has just resolved it - the
    instrument list first, then what the running service reports. An instrument it names is checked against
    that model and guessed at in no way at all, which is how a service slot whose id is not its model id
    (`bench190`, say, served as a Fluke 190) is still checked.

    Without it, the registry is read here, and an instrument the registry does not name is checked against the
    model its own id happens to spell - a guess, right for `fluke123:A.main` and wrong for an id that only the
    service knows. That is why an entry point that can resolve its instruments passes `models`."""
    registry: dict[str, str] | None = None
    for ref in readings:
        model = None if models is None else models.get(ref.instrument)
        if model is None:
            if registry is None:
                try:
                    registry = {config.id: config.model for config in load_instruments()}
                except Exception:             # noqa: BLE001 - an unreadable registry checks no one
                    registry = {}
            model = registry.get(ref.instrument) or (ref.instrument if ref.instrument in MODELS else None)
        if model is None or model not in MODELS:
            continue                              # nothing known about this instrument: nothing to check
        if ref.reading not in MODELS[model].readings:
            raise ValueError(f"{ref.reading!r} is not a reading of {model} "
                             f"({MODELS[model].display_name}); its readings are: "
                             f"{', '.join(MODELS[model].readings)}")
