"""The description file of an I/O board (`archetype: io`): what to send, how to read the answer, what is safe.

Parsing refuses whatever could go wrong later: an output that nobody could confirm, a value outside its limits, a
misspelt key. Only numbers within their limits and words of the file ever get into a command."""
from __future__ import annotations

import difflib
import hashlib
import itertools
import json
import math
import re
import string
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml

from ..instruments.models import ModelDescription
from .types import Reading, Value, shown

CONNECTIONS = ("serial", "tcp", "modbus-rtu", "modbus-tcp")
CAPABILITY = "aux_io"                   # what marks the model of an I/O board
MIN_TIMEOUT_S = 0.5
_RESERVED = ("value", "timeout_ms", "message")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_DECIMALS = re.compile(r"\.(\d)f")

_SETTINGS = ("baudrate", "parity", "stopbits", "dtr", "default_port", "eol", "timeout_s", "reply_timeout_ms", "pacing_ms",
             "boot_delay_ms", "poll_s", "stale_s")
_TOP = ("format", "id", "display_name", "archetype", "connection", "identify", "keepalive", "error", "safe", "outputs",
        "inputs", "reads", "actions", "notes")
_REPLY = ("reply", "regex", "example", "json", "channels")
_CHANNEL = ("unit", "min", "max", "values", "faults")
_OUTPUT = (*_CHANNEL, "safe", "when", "tolerance", "settle_ms", "readback")


# ---- small helpers -------------------------------------------------------------------------------------------
def _table(value: object, where: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected a list of `key: value`, not {value!r}")
    return value


def _only(data: Mapping, allowed: Iterable[str], where: str) -> None:
    """Refuse a key that is not known: a misspelt `safe` must not go unnoticed."""
    allowed = list(allowed)
    for key in data:
        if key not in allowed:
            near = difflib.get_close_matches(str(key), allowed, 1, 0.5)
            raise ValueError(f"{where}: unknown key {key!r}" + (f"; did you mean {near[0]!r}?" if near else
                                                                f" (known: {', '.join(allowed)})"))


def _number(data: Mapping, key: str, where: str, default: float | None = None, *, least: float | None = None,
            most: float | None = None) -> float | None:
    value = data.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{where}: {key} must be a number, not {value!r}")
    if least is not None and value < least:
        raise ValueError(f"{where}: {key} must be at least {least:g}, not {value:g}")
    if most is not None and value > most:
        raise ValueError(f"{where}: {key} must be at most {most:g}, not {value:g}")
    return float(value)


def _choice(data: Mapping, key: str, where: str, default: Any, choices: Iterable[Any]) -> Any:
    value = data.get(key, default)
    if value not in choices or isinstance(value, bool) is not isinstance(default, bool):
        raise ValueError(f"{where}: {key} must be one of {', '.join(map(str, choices))}, not {value!r}")
    return value


def _word(key: object) -> str:
    """A name of a value. YAML reads a bare on, yes, off or no as true or false."""
    return {True: "on", False: "off"}[key] if isinstance(key, bool) else str(key)


def _on_the_wire(value: object, where: str) -> str:
    """A word or number as the board writes it."""
    if isinstance(value, bool):
        raise ValueError(f"{where}: put the board's word in quotes (YAML reads a bare on, off, yes, no, true or false "
                         "as something else)")
    if value is None or isinstance(value, (dict, list)) or not str(value).strip():
        raise ValueError(f"{where}: expected the board's word for it, not {value!r}")
    return _digits(value) if isinstance(value, float) else str(value).strip()


def _digits(value: float) -> str:
    """A number without an exponent, and without decimals if it is whole."""
    return str(int(value)) if value == int(value) else format(Decimal(repr(float(value))), "f")


def _parsed(text: str) -> float | None:
    return float(text) if _NUMBER.fullmatch(text) and math.isfinite(float(text)) else None


def _alike(a: str, b: str) -> bool:
    """Two words of a board that mean the same: 1 and 1.0, too."""
    number = _parsed(a)
    return a == b or number is not None and number == _parsed(b)


def _rounded(word: str, decimals: int) -> str:
    """As it is sent if the command says how many decimals."""
    number = _parsed(word)
    return word if number is None else f"{number:.{decimals}f}"


# ---- replies and commands ------------------------------------------------------------------------------------
class Reply:
    """How an answer looks: an example with names in it. `match` gives the text that stands at each name."""

    names: tuple[str, ...]

    def __init__(self, template: str, where: str) -> None:
        self.template = _one_line(template, where)
        parts, names, last_was_name = [], [], False
        for literal, name, spec, conversion in _parts(self.template, where):
            if literal:
                parts.append(r"\s+".join(re.escape(piece) for piece in re.split(r"\s+", literal)))
                last_was_name = False
            if name is None:
                continue
            if spec or conversion:
                raise ValueError(f"{where}: {{{name}}} in a reply takes no format")
            if last_was_name:
                raise ValueError(f"{where}: there must be something between {{{names[-1]}}} and {{{name}}}")
            if name in names:
                raise ValueError(f"{where}: {{{name}}} is there twice")
            parts.append("(.+)" if name == "message" else r"(\S+)")
            names.append(name)
            last_was_name = True
        self.names = tuple(names)
        self._pattern = re.compile("".join(parts))

    def match(self, line: str) -> dict[str, str] | None:
        m = self._pattern.fullmatch(line.strip())
        return None if m is None else dict(zip(self.names, m.groups()))

    def render(self, values: Mapping[str, str]) -> str:
        """The line a board would answer with (for the simulated one)."""
        return self.template.format(**{name: values.get(name, "0") for name in self.names})


class RegexReply(Reply):
    def __init__(self, regex: str, example: object, where: str) -> None:
        try:
            self._pattern = re.compile(str(regex))
        except re.error as exc:
            raise ValueError(f"{where}: regex cannot be read: {exc}") from None
        self.names = tuple(self._pattern.groupindex)
        self.example = _one_line(example, f"{where}: example")
        if self.match(self.example) is None:
            raise ValueError(f"{where}: the example {self.example!r} does not fit the regex")

    def match(self, line: str) -> dict[str, str] | None:
        m = self._pattern.search(line.strip())
        return None if m is None else {k: v for k, v in m.groupdict().items() if v is not None}

    def render(self, values: Mapping[str, str]) -> str:
        m = self._pattern.search(self.example)
        assert m is not None
        line = self.example
        for name in sorted(self.names, key=m.start, reverse=True):
            if name in values and m.start(name) >= 0:
                line = line[:m.start(name)] + values[name] + line[m.end(name):]
        return line


class JsonReply(Reply):
    def __init__(self, names: Iterable[str]) -> None:
        self.names = tuple(names)

    def match(self, line: str) -> dict[str, str] | None:
        try:
            data = json.loads(line)
        except ValueError:
            return None
        if not isinstance(data, dict) or not set(self.names) <= set(data):
            return None
        return {str(k): v if isinstance(v, str) else "" if v is None else json.dumps(v) for k, v in data.items()}

    def render(self, values: Mapping[str, str]) -> str:
        return json.dumps({name: values.get(name, "0") if _parsed(values.get(name, "0")) is None
                           else _parsed(values.get(name, "0")) for name in self.names})


def _one_line(text: object, where: str) -> str:
    if isinstance(text, bool) or text is None or isinstance(text, (dict, list)):
        raise ValueError(f"{where}: expected a line of text, in quotes, not {text!r}")
    text = str(text)
    if not text.strip() or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError(f"{where}: must be one line of text, not {text!r}")
    return text.strip()


def _parts(template: str, where: str) -> list[tuple[str, str | None, str | None, str | None]]:
    try:
        return list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"{where}: {template!r}: {exc} (a brace that is meant as one is written twice)") from None


@dataclass(frozen=True)
class Exchange:
    """One command and the answer it gets. `send` None: the board says it by itself. `reply` None: it does not answer."""

    send: str | None
    reply: Reply | None = None

    def render(self, values: Mapping[str, Any] = {}) -> str:  # noqa: B006 - never changed
        assert self.send is not None
        out = []
        for literal, name, spec, _conversion in string.Formatter().parse(self.send):
            out.append(literal)
            if name is not None:
                out.append(format(float(values[name]), spec) if spec else str(values[name]))
        return "".join(out)


def _exchange(data: object, where: str, *, fields: Mapping[str, str] | None = None, names: Iterable[str] | None = None,
              extra: Iterable[str] = (), sends: bool = True, answers: bool = False) -> Exchange:
    """`fields`: what `send` may name (and must). `names`: what the reply may name (None: anything).
    `sends`: it needs a `send`. `answers`: it needs a reply."""
    data = _table(data, where)
    _only(data, ("send", *_REPLY, *extra), where)
    send = None
    if data.get("send") is not None:
        send = _one_line(data["send"], f"{where}: send")
        named = []
        for _literal, name, spec, conversion in _parts(send, where):
            if name is None:
                continue
            if name not in (fields or {}):
                raise ValueError(f"{where}: send names {{{name}}}, which is not known here (known: "
                                 f"{', '.join(fields or {}) or 'nothing'})")
            if conversion or (spec and not _DECIMALS.fullmatch(spec)):
                raise ValueError(f"{where}: the format of {{{name}}} can only say how many decimals, such as "
                                 f"{{{name}:.1f}}")
            named.append(name)
        for name in fields or {}:
            if name not in named and name != "timeout_ms":
                raise ValueError(f"{where}: send does not say where {{{name}}} goes")
    elif sends:
        raise ValueError(f"{where}: `send` is missing")
    reply = _reply(data, where, None if names is None else list(names))
    if reply is None and answers:
        raise ValueError(f"{where}: `reply` is missing")
    return Exchange(send, reply)


def _reply(data: Mapping, where: str, names: list[str] | None) -> Reply | None:
    kinds = [k for k in ("reply", "regex", "json") if data.get(k) not in (None, False)]
    if len(kinds) > 1:
        raise ValueError(f"{where}: only one of {', '.join(kinds)} can describe the answer")
    if not kinds:
        return None
    if kinds == ["json"]:
        wanted = data.get("channels", names or [])
        if not isinstance(wanted, list):
            raise ValueError(f"{where}: channels must be a list of names")
        reply: Reply = JsonReply(map(str, wanted))
    elif kinds == ["regex"]:
        reply = RegexReply(data["regex"], data.get("example"), where)
    else:
        reply = Reply(data["reply"], f"{where}: reply")
    if names is not None:
        for name in reply.names:
            if name not in names:
                near = difflib.get_close_matches(name, names, 1, 0.5)
                raise ValueError(f"{where}: the reply names {{{name}}}, which is no channel of this file"
                                 + (f"; did you mean {{{near[0]}}}?" if near else ""))
    return reply


# ---- channels ------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Channel:
    name: str
    unit: str = ""
    min: float | None = None
    max: float | None = None
    values: dict[str, str] | None = None        # its names, and what the board calls them
    faults: dict[str, str] = field(default_factory=dict)
    decimals: int | None = None                 # how many of them its command carries

    def takes(self) -> str:
        if self.values is not None:
            return f"one of {', '.join(self.values)}"
        return f"a number from {shown(self.min)} to {shown(self.max)}{' ' if self.unit else ''}{self.unit}"

    def wanted(self, value: object) -> Value:
        """What a program asked for, as this channel can have it. `ValueError` for anything else."""
        refused = ValueError(f"{self.name} takes {self.takes()}, not {value!r}")
        if self.values is not None:
            word = _word(value) if isinstance(value, (str, bool)) else ""
            for name in self.values:
                if name.casefold() == word.strip().casefold():
                    return name
            raise refused
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise refused
        number = _parsed(value.strip()) if isinstance(value, str) else float(value)
        if number is None or not math.isfinite(number):
            raise refused
        if self.decimals is not None and self._within(number):
            number = float(f"{number:.{self.decimals}f}")       # what the board will really be told
        if not self._within(number):
            raise refused
        return number + 0.0                                     # (no -0)

    def _within(self, number: float) -> bool:
        return (self.min is None or number >= self.min) and (self.max is None or number <= self.max)

    def wire(self, value: Value) -> str:
        """The board's word for it."""
        if self.values is not None:
            return self.values[str(value)]
        return _digits(float(value))

    def heard(self, text: str) -> Reading:
        """What the board's word for it means: a value, or a fault."""
        text = text.strip()
        for kind, word in self.faults.items():
            if _alike(text, word):
                return Reading(self.name, None, self.unit, kind)
        number = _parsed(text)
        if self.values is not None:
            for name, word in self.values.items():
                if _alike(text, word):
                    return Reading(self.name, name, self.unit)
            return Reading(self.name, None, self.unit, "invalid")
        if number is None:
            return Reading(self.name, None, self.unit, "invalid")
        if not self._within(number):
            return Reading(self.name, None, self.unit, "range")
        return Reading(self.name, number, self.unit)


@dataclass(frozen=True)
class Output(Channel):
    safe: Value = ""
    when: Literal["now", "after_power"] = "after_power"
    tolerance: float = 0.0
    settle_ms: int = 0
    readback: bool = True
    exchange: Exchange | None = None

    def same(self, heard: Value | None, asked: Value | None) -> bool:
        """Does the board say what was asked of it?"""
        if heard is None or asked is None or isinstance(heard, str) or isinstance(asked, str):
            return heard is not None and heard == asked
        return abs(heard - asked) <= self.tolerance + 1e-9


@dataclass(frozen=True)
class Action:
    name: str
    exchange: Exchange
    params: dict[str, Channel]

    def wanted(self, params: Mapping[str, object]) -> dict[str, Value]:
        for name in params:
            if name not in self.params:
                raise ValueError(f"{self.name} has no parameter {name!r} (it takes: {', '.join(self.params) or 'none'})")
        for name, channel in self.params.items():
            if name not in params:
                raise ValueError(f"{self.name} needs {name}: {channel.takes()}")
        return {name: channel.wanted(params[name]) for name, channel in self.params.items()}

    def wire(self, params: Mapping[str, Value]) -> dict[str, str]:
        return {name: self.params[name].wire(value) for name, value in params.items()}


@dataclass(frozen=True)
class Settings:
    baudrate: int = 9600
    parity: Literal["none", "even", "odd"] = "none"
    stopbits: int = 1
    dtr: bool | None = None                     # None: as the system does it
    default_port: int | None = None
    eol: str = "\n"
    timeout_s: float = 2.0                      # without contact for this long: everything safe
    reply_timeout_ms: int = 500
    pacing_ms: int = 0
    boot_delay_ms: int = 0
    poll_s: float = 1.0
    stale_s: float = 5.0


@dataclass(frozen=True)
class IoProfile:
    id: str
    display_name: str
    connection: str
    settings: Settings
    outputs: dict[str, Output]
    inputs: dict[str, Channel]
    reads: tuple[Exchange, ...]
    actions: dict[str, Action]
    identify: Exchange | None
    keepalive: Exchange | Literal["any"] | None
    error: Reply | None
    safe: Exchange | None
    source: str
    fingerprint: str
    text: str = field(repr=False, compare=False, default="")                # the file, word for word
    data: dict = field(repr=False, compare=False, default_factory=dict)      # the file as it was read

    @property
    def goes_safe_by_itself(self) -> bool:
        """Whether the board does so when it hears nothing for `timeout_s` (its file says so)."""
        return self.keepalive is not None

    def channel(self, name: str) -> Channel:
        return self._find("channel", name, {**self.outputs, **self.inputs})

    def action(self, name: str) -> Action:
        return self._find("action", name, self.actions)

    def _find(self, kind: str, name: str, known: Mapping[str, Any]) -> Any:
        if name in known:
            return known[name]
        near = difflib.get_close_matches(name, known, 1, 0.5)
        raise ValueError(f"{self.id} has no {kind} {name!r}" + (f"; did you mean {near[0]!r}?" if near else
                                                                f" (it has: {', '.join(known) or 'none'})"))

    def with_options(self, options: Mapping[str, Any]) -> IoProfile:
        """The same board with other settings, as they are given when one is added (`--option KEY=VAL`)."""
        given = {k: v for k, v in options.items() if k != "keep_outputs_on"}
        _only(given, _SETTINGS, f"{self.id}: options")
        if not given:
            return self
        return replace(parse_io_profile({**self.data, **given}, source=self.source), fingerprint=self.fingerprint,
                       text=self.text)

    def to_model_description(self) -> ModelDescription:
        return ModelDescription(
            id=self.id, display_name=self.display_name, connection="tcp" if self.connection.endswith("tcp") else "serial",
            channels=(*self.outputs, *self.inputs), captures=frozenset(), readings=(), actions=frozenset({"io"}),
            has_generator=False, decodable_setup=False, addable=True, capabilities=frozenset({CAPABILITY}))


# ---- the file ------------------------------------------------------------------------------------------------
def _channel(name: str, data: Mapping, where: str, *, limits: bool, decimals: int | None = None) -> dict[str, Any]:
    """What every kind of channel has. `limits`: a number needs its smallest and largest value."""
    lo, hi = _number(data, "min", where), _number(data, "max", where)
    values = data.get("values")
    if values is not None:
        values = {_word(k): _on_the_wire(v, f"{where}: values: {_word(k)}")
                  for k, v in _table(values, f"{where}: values").items()}
        if len(values) < 2 or len({name.casefold() for name in values}) < len(values):
            raise ValueError(f"{where}: values needs at least two names that differ in more than upper and lower case")
        if lo is not None or hi is not None:
            raise ValueError(f"{where}: either values, or min and max")
    elif limits and (lo is None or hi is None):
        raise ValueError(f"{where}: needs min and max (or values), as only what is between them is ever sent")
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError(f"{where}: min must be less than max")
    faults = {str(k): _on_the_wire(v, f"{where}: faults: {k}")
              for k, v in _table(data.get("faults", {}), f"{where}: faults").items()}
    for (a, first), (b, second) in itertools.combinations([*(values or {}).items(), *faults.items()], 2):
        if _alike(first, second) or decimals is not None and _rounded(first, decimals) == _rounded(second, decimals):
            raise ValueError(f"{where}: {a} and {b} are the same to the board ({first!r} and {second!r}): each needs a word "
                             "of its own")
    return {"name": name, "unit": str(data.get("unit") or ""), "min": lo, "max": hi, "values": values, "faults": faults,
            "decimals": decimals}


def _decimals(send: str | None, name: str) -> int | None:
    for _literal, field_name, spec, _conversion in string.Formatter().parse(send or ""):
        if field_name == name and spec:
            return int(_DECIMALS.fullmatch(spec).group(1))      # type: ignore[union-attr]
    return None


def _output(name: str, data: object, channels: list[str]) -> Output:
    data = _table(data, name)
    _only(data, ("send", *_REPLY, *_OUTPUT), name)
    exchange = _exchange({k: v for k, v in data.items() if k in ("send", *_REPLY)}, name, fields={"value": ""},
                         names=channels)
    common = _channel(name, data, name, limits=True, decimals=_decimals(exchange.send, "value"))
    if common["decimals"] is not None and any(_parsed(word) is None for word in (common["values"] or {}).values()):
        raise ValueError(f"{name}: send can only say how many decimals {{value}} has if every one of its values is a number")
    if data.get("safe") is None:
        raise ValueError(f"{name}: `safe` is missing: the value it is to have when something fails")
    span = 0.0 if common["values"] is not None else common["max"] - common["min"]
    readback = data.get("readback", True)
    if readback not in (True, False, "none"):
        raise ValueError(f"{name}: readback can only be none")
    out = Output(**common, when=_choice(data, "when", name, "after_power", ("now", "after_power")),
                 tolerance=_number(data, "tolerance", name, 0.005 * span, least=0) or 0.0,
                 settle_ms=int(_number(data, "settle_ms", name, 0, least=0, most=60_000) or 0),
                 readback=readback is True, exchange=exchange)
    try:
        return replace(out, safe=out.wanted(data["safe"]))
    except ValueError as exc:
        raise ValueError(f"{name}: safe: {exc}") from None


def _action(name: str, data: object) -> Action:
    data = _table(data, name)
    _only(data, ("send", *_REPLY, "params"), name)
    given = _table(data.get("params", {}), f"{name}: params")
    exchange = _exchange({k: v for k, v in data.items() if k != "params"}, name, fields=dict.fromkeys(given, ""))
    params = {}
    for key, spec in given.items():
        where = f"{name}: {key}"
        spec = _table(spec, where)
        _only(spec, _CHANNEL, where)
        _check_name(key, where, reserved=())
        params[key] = Channel(**_channel(key, spec, where, limits=True, decimals=_decimals(exchange.send, key)))
    return Action(name, exchange, params)


def _check_name(name: object, where: str, reserved: Iterable[str] = _RESERVED) -> None:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name in reserved:
        raise ValueError(f"{where}: {name!r} cannot be used as a name: a letter, then up to 31 letters, digits or _"
                         f"{'' if not reserved else ' (and not ' + ', '.join(reserved) + ')'}")


def _settings(data: Mapping, where: str) -> Settings:
    timeout = _number(data, "timeout_s", where, 2.0, least=MIN_TIMEOUT_S)
    longest = timeout * 1000 / 4            # one lost message must not use up the time
    dtr = data.get("dtr")
    if dtr not in (None, True, False):
        raise ValueError(f"{where}: dtr must be true or false")
    port = _number(data, "default_port", where, least=1, most=65535)
    eol = data.get("eol", "\n")
    if eol not in ("\n", "\r\n", "\r"):
        raise ValueError(f'{where}: eol must be "\\n", "\\r\\n" or "\\r"')
    return Settings(
        baudrate=int(_number(data, "baudrate", where, 9600, least=50)),
        parity=_choice(data, "parity", where, "none", ("none", "even", "odd")),
        stopbits=_choice(data, "stopbits", where, 1, (1, 2)), dtr=dtr, default_port=None if port is None else int(port),
        eol=eol, timeout_s=timeout,
        reply_timeout_ms=int(_number(data, "reply_timeout_ms", where, min(500.0, longest), least=1, most=longest)),
        pacing_ms=int(_number(data, "pacing_ms", where, 0, least=0, most=longest)),
        boot_delay_ms=int(_number(data, "boot_delay_ms", where, 0, least=0, most=30_000)),
        poll_s=_number(data, "poll_s", where, 1.0, least=0.05), stale_s=_number(data, "stale_s", where, 5.0, least=0.1))


def parse_io_profile(data: object, *, source: str) -> IoProfile:
    """The board that `data` (the file as YAML gives it) describes. `ValueError` says what is wrong, and where."""
    data = dict(_table(data, "the file"))
    ident = data.get("id")
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise ValueError(f"id: {ident!r}: up to 32 of a-z, 0-9 and '-', not starting with '-'")
    _only(data, (*_TOP, *_SETTINGS), ident)
    if data.get("format", 1) != 1:
        raise ValueError(f"{ident}: format {data['format']!r} is not known; this version reads format: 1")
    if data.get("archetype") != "io":
        raise ValueError(f"{ident}: archetype must be io")
    connection = _choice(data, "connection", ident, "", CONNECTIONS)
    if connection.startswith("modbus"):
        raise ValueError(f"{ident}: Modbus comes with Task 11")
    settings = _settings(data, ident)

    given = {kind: _table(data.get(kind) or {}, kind) for kind in ("outputs", "inputs", "actions")}
    channels = [*given["outputs"], *given["inputs"]]
    for name in (*channels, *given["actions"]):
        _check_name(name, "name")
        if (*channels, *given["actions"]).count(name) > 1:
            raise ValueError(f"{name}: there twice (as an output, an input or an action)")
    outputs = {name: _output(name, spec, channels) for name, spec in given["outputs"].items()}
    inputs = {}
    for name, spec in given["inputs"].items():
        spec = _table(spec or {}, name)
        _only(spec, _CHANNEL, name)
        inputs[name] = Channel(**_channel(name, spec, name, limits=False))
    actions = {name: _action(name, spec) for name, spec in given["actions"].items()}

    listed = data.get("reads") or []
    if not isinstance(listed, list):
        raise ValueError("reads: expected a list, each entry starting with `- `")
    reads = tuple(_exchange(spec, f"reads, entry {n}", names=channels, sends=False, answers=True)
                  for n, spec in enumerate(listed, 1))
    read = {name for exchange in reads for name in (exchange.reply.names if exchange.reply else ())}
    for name, out in outputs.items():
        if out.readback and name not in read:
            raise ValueError(f"{name}: in none of the reads, so nobody could confirm it: add it to one, or say "
                             "`readback: none` if the board cannot report it")
    for name in inputs:
        if name not in read:
            raise ValueError(f"{name}: in none of the reads, so it would never have a value")

    identify = None if data.get("identify") is None else _exchange(data["identify"], "identify", answers=True)
    if outputs and identify is None:
        raise ValueError(f"{ident}: `identify` is missing: with outputs, MetriDeck has to be able to ask whether this is "
                         "the right board, as COM numbers change places")
    keepalive: Exchange | Literal["any"] | None = data.get("keepalive")     # type: ignore[assignment]
    if keepalive not in (None, "any"):
        keepalive = _exchange(keepalive, "keepalive", fields={"timeout_ms": ""})
    error = data.get("error")
    return IoProfile(
        id=ident, display_name=str(data.get("display_name") or ident), connection=connection, settings=settings,
        outputs=outputs, inputs=inputs, reads=reads, actions=actions, identify=identify, keepalive=keepalive,
        error=None if error is None else Reply(error, "error"),
        safe=None if data.get("safe") is None else _exchange(data["safe"], "safe"), source=source,
        fingerprint=hashlib.sha256(repr(data).encode()).hexdigest(), data=data)


def io_profile_from_text(text: str, *, source: str) -> IoProfile:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"the file is not valid YAML: {exc}") from None
    return replace(parse_io_profile(data, source=source), fingerprint=fingerprint(text), text=text)


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_io_profile(path: Path) -> IoProfile:
    return io_profile_from_text(Path(path).read_text(encoding="utf-8"), source=str(path))
