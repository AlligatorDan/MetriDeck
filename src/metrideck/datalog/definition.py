"""What a log is: the readings, the cadence and the stop conditions, with one validation rule."""
from __future__ import annotations

import json
import math
import numbers
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from ..auxio.profile import CAPABILITY as IO
from ..desk.config import atomic_write_text
from ..instruments.models import MODELS, all_models
from ..instruments.registry import load_instruments

PRESET_FORMAT = 1

_TRIGGER_NUM = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_TRIGGER_OUTSIDE_RE = re.compile(rf"^(?P<ref>.+?)\s+outside\s+(?P<low>{_TRIGGER_NUM})\s*\.\.\s*(?P<high>{_TRIGGER_NUM})$")
_TRIGGER_CMP_RE = re.compile(rf"^(?P<ref>.+?)\s*(?P<op>[<>])\s*(?P<thresh>{_TRIGGER_NUM})$")
_TRIGGER_IS_RE = re.compile(r"^(?P<ref>\S+)\s+is\s+(?P<value>.+)$")
_TRIGGER_ACTION_RE = re.compile(r"(?::|->)(bookmark|capture|both)(?::([a-z0-9][a-z0-9-]{0,31}))?$")
_TRIGGER_OPS = ("gt", "lt", "outside", "is")
_TRIGGER_ACTIONS = ("bookmark", "capture", "both")


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a finite number, not {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number, not {value!r}")
    return number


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
class TriggerRule:
    """A threshold rule evaluated on each logged reading to emit a bookmark and/or waveform capture.

    `is`: a channel of an I/O board whose values have names (`value`). They are logged as numbers, and which one that is
    says the board's description file: `LogDefinition.with_places` puts it into `threshold`. Until then it matches nothing."""

    reading: ReadingRef
    op: Literal["gt", "lt", "outside", "is"]
    threshold: float | None = None
    threshold_high: float | None = None
    action: Literal["bookmark", "capture", "both"] = "both"
    capture_instrument: str | None = None
    cooldown_rows: int = 0
    label: str = ""
    value: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.reading, ReadingRef):
            raise ValueError(f"reading must be a ReadingRef, not {self.reading!r}")
        if self.op not in _TRIGGER_OPS:
            raise ValueError(f"op must be one of {_TRIGGER_OPS}, not {self.op!r}")
        if self.op == "is":
            if not isinstance(self.value, str) or not self.value.strip():
                raise ValueError(f"value must be the name of a value when op is 'is', not {self.value!r}")
        elif self.value is not None:
            raise ValueError("value must be None unless op is 'is'")
        threshold = None if self.op == "is" and self.threshold is None else _finite_number(self.threshold, "threshold")
        if self.op == "is" and threshold is not None and (threshold < 0 or not threshold.is_integer()):
            raise ValueError(f"threshold is the place of {self.value!r} when op is 'is', not {self.threshold!r}")
        if self.op == "outside":
            if self.threshold_high is None:
                raise ValueError("threshold_high is required when op is 'outside'")
            threshold_high = _finite_number(self.threshold_high, "threshold_high")
            if threshold_high <= threshold:
                raise ValueError(f"threshold_high ({threshold_high}) must be greater than threshold ({threshold})")
        else:
            if self.threshold_high is not None:
                raise ValueError("threshold_high must be None unless op is 'outside'")
            threshold_high = None
        if self.action not in _TRIGGER_ACTIONS:
            raise ValueError(f"action must be one of {_TRIGGER_ACTIONS}, not {self.action!r}")
        if self.capture_instrument is not None:
            if not isinstance(self.capture_instrument, str) or not self.capture_instrument.strip():
                raise ValueError(f"capture_instrument must be a non-empty string or None, not {self.capture_instrument!r}")
        if isinstance(self.cooldown_rows, bool) or not isinstance(self.cooldown_rows, int) or self.cooldown_rows < 0:
            raise ValueError(f"cooldown_rows must be an integer >= 0, not {self.cooldown_rows!r}")
        if not isinstance(self.label, str):
            raise ValueError(f"label must be a string, not {self.label!r}")
        object.__setattr__(self, "threshold", threshold)
        object.__setattr__(self, "threshold_high", threshold_high)

    def matches(self, value: float | None) -> bool:
        """Return True if a finite numeric `value` satisfies this rule; False for None or non-finite values."""
        if value is None or isinstance(value, bool) or not isinstance(value, numbers.Real):
            return False
        number = float(value)
        if not math.isfinite(number):
            return False
        if self.op == "is":
            return number == self.threshold
        if self.op == "gt":
            return number > self.threshold
        if self.op == "lt":
            return number < self.threshold
        return number < self.threshold or number > self.threshold_high  # type: ignore[operator]

    def describe(self) -> str:
        """Human-readable condition summary."""
        if self.op == "is":
            return f"{self.reading} is {self.value}"
        if self.op == "gt":
            return f"{self.reading} > {self.threshold:g}"
        if self.op == "lt":
            return f"{self.reading} < {self.threshold:g}"
        return f"{self.reading} outside {self.threshold:g}..{self.threshold_high:g}"

    def with_places(self, places: Mapping[str, int]) -> "TriggerRule":
        """See `LogDefinition.with_places`. `places`: of the names that its reading can have; empty for numbers."""
        if self.op != "is":
            if places:
                raise ValueError(f'{self.describe()}: its values have names: use "is" ({", ".join(places)})')
            return self
        if not places:
            raise ValueError(f"{self.describe()}: its values are numbers: use >, < or outside")
        for name, place in places.items():
            if name.casefold() == str(self.value).strip().casefold():
                return replace(self, value=name, threshold=place)
        raise ValueError(f"{self.describe()}: it can be {' or '.join(places)}")

    def to_json(self) -> dict:
        return {
            "reading": str(self.reading),
            "op": self.op,
            "threshold": self.threshold,
            "threshold_high": self.threshold_high,
            "action": self.action,
            "capture_instrument": self.capture_instrument,
            "cooldown_rows": self.cooldown_rows,
            "label": self.label,
            **({"value": self.value} if self.op == "is" else {}),       # (else as versions before 0.5 wrote it)
        }

    @classmethod
    def from_json(cls, data: dict) -> "TriggerRule":
        if not isinstance(data, dict):
            raise ValueError("a trigger rule is a JSON object")
        try:
            reading = data["reading"] if isinstance(data["reading"], ReadingRef) else ReadingRef.parse(data["reading"])
            label = data.get("label", "")
            if label is None:
                label = ""
            return cls(
                reading=reading,
                op=data["op"],
                threshold=data.get("threshold"),
                threshold_high=data.get("threshold_high"),
                action=data.get("action", "both"),
                capture_instrument=data.get("capture_instrument"),
                cooldown_rows=data.get("cooldown_rows", 0),
                label=label,
                value=data.get("value"),
            )
        except (KeyError, TypeError) as e:
            raise ValueError(f"not a trigger rule: {e}") from e

    @classmethod
    def parse(cls, expr: str) -> "TriggerRule":
        """Parse a CLI expression such as 'fluke123:A.main<3.1', 'fluke123:A.main outside 3.1..3.5' or
        'fixture:lid is open'."""
        if not isinstance(expr, str):
            raise ValueError(f"trigger expression must be a string, not {expr!r}")
        text = expr.strip()
        if not text:
            raise ValueError("trigger expression cannot be empty")
        action: Literal["bookmark", "capture", "both"] = "both"
        capture_instrument: str | None = None
        action_match = _TRIGGER_ACTION_RE.search(text)
        if action_match:
            action = action_match.group(1)  # type: ignore[assignment]
            capture_instrument = action_match.group(2)
            text = text[:action_match.start()].strip()

        is_match = _TRIGGER_IS_RE.fullmatch(text)               # (first: a name may look like one of the others)
        if is_match:
            return cls(reading=ReadingRef.parse(is_match.group("ref")), op="is", value=is_match.group("value"), action=action,
                       capture_instrument=capture_instrument)

        outside_match = _TRIGGER_OUTSIDE_RE.fullmatch(text)
        if outside_match:
            ref = ReadingRef.parse(outside_match.group("ref").strip())
            low = float(outside_match.group("low"))
            high = float(outside_match.group("high"))
            return cls(reading=ref, op="outside", threshold=low, threshold_high=high, action=action,
                       capture_instrument=capture_instrument)

        cmp_match = _TRIGGER_CMP_RE.fullmatch(text)
        if cmp_match:
            ref = ReadingRef.parse(cmp_match.group("ref").strip())
            op: Literal["gt", "lt"] = "gt" if cmp_match.group("op") == ">" else "lt"
            thresh = float(cmp_match.group("thresh"))
            return cls(reading=ref, op=op, threshold=thresh, action=action,
                       capture_instrument=capture_instrument)

        raise ValueError(f"invalid trigger expression: {expr!r}")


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
    triggers: tuple[TriggerRule, ...] = ()

    def __post_init__(self) -> None:
        """The one rule, and the one normalisation: what an accepted definition holds is a float for the
        two cadences and a plain int for the two row counts, so the runner can do arithmetic with them
        as they are."""
        if not isinstance(self.triggers, tuple):
            if isinstance(self.triggers, (str, bytes, Mapping)):
                raise ValueError(f"triggers must be a sequence of TriggerRule, not {self.triggers!r}")
            try:
                object.__setattr__(self, "triggers", tuple(self.triggers))
            except TypeError as e:
                raise ValueError(f"triggers must be a sequence of TriggerRule: {e}") from e
        interval_s, duration_s, max_rows, waveform_every = validate(self)
        object.__setattr__(self, "interval_s", interval_s)
        object.__setattr__(self, "duration_s", duration_s)
        object.__setattr__(self, "max_rows", max_rows)
        object.__setattr__(self, "waveform_every", waveform_every)

    def with_places(self, places: Mapping[ReadingRef, Mapping[str, int]]) -> "LogDefinition":
        """The same, with the number for each name that a trigger waits for. `places`: of every reading whose values have
        names, the numbers they are logged as, by the description of the board that is in use. Raises ValueError for a name
        there is not, "is" for a number, and the others for a name."""
        return replace(self, triggers=tuple(rule.with_places(places.get(rule.reading) or {}) for rule in self.triggers))

    # ---- JSON (presets, the sidecar, the runner's messages) ------------------------------------------

    def to_json(self) -> dict:
        data = {"format": PRESET_FORMAT, "name": self.name,
                "readings": [str(ref) for ref in self.readings],
                "interval_s": self.interval_s, "duration_s": self.duration_s,
                "max_rows": self.max_rows, "waveform_every": self.waveform_every}
        if self.triggers:
            data["triggers"] = [rule.to_json() for rule in self.triggers]
        return data

    @classmethod
    def from_json(cls, data: dict) -> "LogDefinition":
        if not isinstance(data, dict):
            raise ValueError("a log definition is a JSON object")
        try:
            readings = tuple(ref if isinstance(ref, ReadingRef) else ReadingRef.parse(ref)
                             for ref in data["readings"])
            triggers: tuple[TriggerRule, ...] = ()
            if "triggers" in data:
                raw_triggers = data["triggers"]
                if isinstance(raw_triggers, (str, bytes, Mapping)):
                    raise ValueError("triggers must be a list of trigger rules")
                triggers = tuple(rule if isinstance(rule, TriggerRule) else TriggerRule.from_json(rule)
                                 for rule in raw_triggers)
            return cls(name=str(data.get("name") or "log"), readings=readings,
                       interval_s=data["interval_s"], duration_s=data.get("duration_s"),
                       max_rows=data.get("max_rows"), waveform_every=data.get("waveform_every"),
                       triggers=triggers)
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
    _check_triggers(definition.triggers, seen, models=models)
    return interval_s, duration_s, definition.max_rows, definition.waveform_every


def _check_triggers(triggers: tuple[TriggerRule, ...], readings: set[ReadingRef], *,
                    models: Mapping[str, str] | None = None) -> None:
    """Validate every trigger rule against logged readings and capturable target instruments."""
    for rule in triggers:
        if not isinstance(rule, TriggerRule):
            raise ValueError(f"triggers entries must be TriggerRule instances, not {rule!r}")
        if rule.reading not in readings:
            raise ValueError(f"trigger reading {rule.reading} is not among the logged readings")
        if models is not None and rule.capture_instrument is not None and rule.capture_instrument in models:
            model_id = models[rule.capture_instrument]
            description = MODELS.get(model_id) or all_models().get(model_id)
            if description is not None and not description.captures:
                raise ValueError(f"instrument {rule.capture_instrument!r} ({model_id}) cannot capture waveforms")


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

    The channels of an I/O board are not looked at here: its file may have changed since this program has read it. They are
    checked by the description that is in force, as soon as the board is open (`runner.with_the_names_known`).

    `models` is the answer to "which model is this instrument?" from a caller that has just resolved it - the
    instrument list first, then what the running service reports. An instrument it names is checked against
    that model and guessed at in no way at all, which is how a service slot whose id is not its model id
    (`bench190`, say, served as a Fluke 190) is still checked.

    Without it, the registry is read here, and an instrument the registry does not name is checked against the
    model its own id happens to spell - a guess, right for `fluke123:A.main` and wrong for an id that only the
    service knows. That is why an entry point that can resolve its instruments passes `models`."""
    known_models = {**all_models(), **MODELS}
    registry: dict[str, str] | None = None
    for ref in readings:
        model = None if models is None else models.get(ref.instrument)
        if model is None:
            if registry is None:
                try:
                    registry = {config.id: config.model for config in load_instruments()}
                except Exception:             # noqa: BLE001 - an unreadable registry checks no one
                    registry = {}
            model = registry.get(ref.instrument) or (ref.instrument if ref.instrument in known_models else None)
        if model is None or model not in known_models:
            continue                              # nothing known about this instrument: nothing to check
        if IO in known_models[model].capabilities:
            continue
        if ref.reading not in known_models[model].readings:
            raise ValueError(f"{ref.reading!r} is not a reading of {model} "
                             f"({known_models[model].display_name}); its readings are: "
                             f"{', '.join(known_models[model].readings)}")
