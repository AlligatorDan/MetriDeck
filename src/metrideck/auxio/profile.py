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
from pathlib import Path
from typing import Any, Literal

import yaml

from ..instruments.models import ModelDescription
from ..yamlio import UniqueKeyLoader
from .address import AT, Address, Identity, address_of, exchange_s, frame_gap_s, holds, identity_of, device_id_of, no_modbus, no_text, stands_there
from .fields import REPLY, a_choice, a_number, a_table, a_word, alike, digits, on_the_wire, only, parsed, rounded
from .lines import check_lines
from .types import Reading, Value, shown

CONNECTIONS = ("serial", "tcp", "modbus-rtu", "modbus-tcp")
CAPABILITY = "aux_io"                   # what marks the model of an I/O board
MIN_TIMEOUT_S = 0.5
_WIDEST_TOLERANCE = 0.25        # of the range: with a wider one, an output that is half on could read as safe
_RESERVED = ("value", "timeout_ms", "message")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_DECIMALS = re.compile(r"\.(\d)f")

_SETTINGS = ("baudrate", "parity", "stopbits", "dtr", "default_port", "eol", "timeout_s", "reply_timeout_ms", "pacing_ms",
             "boot_delay_ms", "poll_s", "stale_s", "device_id", "min_poll_ms")
_TOP = ("format", "id", "display_name", "archetype", "connection", "identify", "keepalive", "error", "safe", "outputs",
        "inputs", "reads", "actions", "notes")
_CHANNEL = ("unit", "min", "max", "values", "faults")
_OUTPUT = (*_CHANNEL, "safe", "when", "tolerance", "settle_ms", "readback")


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
        return json.dumps({name: values.get(name, "0") if parsed(values.get(name, "0")) is None
                           else parsed(values.get(name, "0")) for name in self.names})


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
    data = a_table(data, where)
    only(data, ("send", *REPLY, *extra), where)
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
    modbus: Address | None = None               # then its words (`wire`, `heard`) are what stands in the register

    def takes(self) -> str:
        if self.values is not None:
            return f"one of {', '.join(self.values)}"
        return f"a number from {shown(self.min)} to {shown(self.max)}{' ' if self.unit else ''}{self.unit}"

    def wanted(self, value: object) -> Value:
        """What a program asked for, as this channel can have it. `ValueError` for anything else."""
        refused = ValueError(f"{self.name} takes {self.takes()}, not {value!r}")
        if self.values is not None:
            word = a_word(value) if isinstance(value, (str, bool)) else ""
            for name in self.values:
                if name.casefold() == word.strip().casefold():
                    return name
            raise refused
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise refused
        number = parsed(value.strip()) if isinstance(value, str) else float(value)
        if number is None or not math.isfinite(number):
            raise refused
        if self.decimals is not None and self._within(number):
            number = float(f"{number:.{self.decimals}f}")       # what the board will really be told
        if self.modbus is not None and self._within(number):
            number = self.modbus.value(self.modbus.raw(number))
        if not self._within(number):
            raise refused
        return number + 0.0                                     # (no -0)

    def _within(self, number: float) -> bool:
        least, most, at = self.min, self.max, self.modbus
        if at is not None and at.type == "float32":             # the limits, too, as near as it can hold them
            least = None if least is None else min(least, at.value(at.raw(least)))
            most = None if most is None else max(most, at.value(at.raw(most)))
        return (least is None or number >= least) and (most is None or number <= most)

    def wire(self, value: Value) -> str:
        """The board's word for it."""
        if self.values is not None:
            return self.values[str(value)]
        return digits(float(value) if self.modbus is None else self.modbus.raw(float(value)))

    def heard(self, text: str) -> Reading:
        """What the board's word for it means: a value, or a fault."""
        text = text.strip()
        for kind, word in self.faults.items():
            if alike(text, word):
                return Reading(self.name, None, self.unit, kind)
        number = parsed(text)
        if self.values is not None:
            for name, word in self.values.items():
                if alike(text, word):
                    return Reading(self.name, name, self.unit)
            return Reading(self.name, None, self.unit, "invalid")
        if number is None:
            return Reading(self.name, None, self.unit, "invalid")
        if self.modbus is not None:
            number = self.modbus.value(number)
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
    exchange: Exchange | None
    params: dict[str, Channel]
    modbus: Address | None = None
    value: str = ""                             # Modbus, without a parameter: what is written there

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
    device_id: int = 1                          # Modbus
    min_poll_ms: float = 100.0                  # Modbus: from one message to a module until the next one to it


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
    identify: Exchange | Identity | None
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

    @property
    def is_asked(self) -> bool:
        """Whether MetriDeck asks it for its values (every `poll_s`), and it does not only say them by itself."""
        return self.connection.startswith("modbus") or any(x.send is not None for x in self.reads)

    @property
    def takes_its_time_s(self) -> float:
        """What its file adds to the time in which everything is set, or read, once: the slowest output, and the pauses."""
        pauses = (len(self.outputs) + len(self.inputs)) * self.pause_s
        return pauses + max((out.settle_ms / 1000 for out in self.outputs.values()), default=0.0)

    @property
    def pause_s(self) -> float:
        """From one message until the next one, at least, to a board that is one module."""
        s, gap = self.settings, frame_gap_s(self.settings.baudrate) if self.connection == "modbus-rtu" else 0.0
        return max(s.pacing_ms / 1000, s.min_poll_ms / 1000 if self.connection.startswith("modbus") else 0.0, gap)

    @property
    def devices(self) -> tuple[int, ...]:
        """Modbus: the modules on the cable, by their device ids, in the order of the file."""
        identify = [self.identify.at] if isinstance(self.identify, Identity) else []
        places = [x.modbus for x in (*self.outputs.values(), *self.inputs.values(), *self.actions.values())] + identify
        return tuple(dict.fromkeys(at.device_id or self.settings.device_id for at in places if at is not None))

    def channel(self, name: str) -> Channel:
        return self._find("channel", name, {**self.outputs, **self.inputs})

    def places(self, channel: str) -> dict[str, int]:
        """The number that each of its named values has in a log: its place in the file, from 0. Empty for a number."""
        return {name: place for place, name in enumerate(self.channel(channel).values or ())}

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
        only(given, _SETTINGS, f"{self.id}: options")
        if not given:
            return self
        return replace(parse_io_profile({**self.data, **given}, source=self.source), fingerprint=self.fingerprint,
                       text=self.text)

    def to_model_description(self) -> ModelDescription:
        return ModelDescription(
            id=self.id, display_name=self.display_name, connection="tcp" if self.connection.endswith("tcp") else "serial",
            channels=(*self.outputs, *self.inputs), captures=frozenset(), readings=(*self.outputs, *self.inputs),
            actions=frozenset({"io"}),
            has_generator=False, decodable_setup=False, addable=True, capabilities=frozenset({CAPABILITY}))


def _check_addresses(outputs: Mapping[str, Output], actions: Mapping[str, Action], settings: Settings) -> None:
    """No two outputs in one place, and no action that changes an output behind its back."""
    places = [(name, x.modbus) for name, x in (*outputs.items(), *actions.items()) if x.modbus is not None]
    for (a, first), (b, second) in itertools.combinations(places, 2):
        if a in outputs and first.table == second.table and first.address < second.end and second.address < first.end \
                and (first.device_id or settings.device_id) == (second.device_id or settings.device_id):
            raise ValueError(f"{b}: writes where {a} is ({first if first.address >= second.address else second}): "
                             + ("each output needs a place of its own" if b in outputs else f"set {a} instead"))


# ---- the file ------------------------------------------------------------------------------------------------
def _channel(name: str, data: Mapping, where: str, *, limits: bool, decimals: int | None = None,
             at: Address | None = None) -> dict[str, Any]:
    """What every kind of channel has. `limits`: a number needs its smallest and largest value. `at`: its place, Modbus."""
    lo, hi = a_number(data, "min", where), a_number(data, "max", where)
    values = data.get("values")
    if at is not None and at.type == "bit":
        if lo is not None or hi is not None:
            raise ValueError(f"{where}: a {at.table} is on or off: it has no min and max")
        values = {"off": 0, "on": 1} if values is None else values
    if values is not None:
        values = {a_word(k): on_the_wire(v, f"{where}: values: {a_word(k)}")
                  for k, v in a_table(values, f"{where}: values").items()}
        if len(values) < 2 or len({name.casefold() for name in values}) < len(values):
            raise ValueError(f"{where}: values needs at least two names that differ in more than upper and lower case")
        if lo is not None or hi is not None:
            raise ValueError(f"{where}: either values, or min and max")
    elif limits and (lo is None or hi is None):
        raise ValueError(f"{where}: needs min and max (or values), as only what is between them is ever sent")
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError(f"{where}: min must be less than max")
    faults = {str(k): on_the_wire(v, f"{where}: faults: {k}")
              for k, v in a_table(data.get("faults", {}), f"{where}: faults").items()}
    if at is not None:
        values, faults = (words and {key: stands_there(word, f"{where}: {kind}: {key}", at) for key, word in words.items()}
                          for kind, words in (("values", values), ("faults", faults)))
    for (a, first), (b, second) in itertools.combinations([*(values or {}).items(), *faults.items()], 2):
        if alike(first, second) or decimals is not None and rounded(first, decimals) == rounded(second, decimals):
            raise ValueError(f"{where}: {a} and {b} are the same to the board ({first!r} and {second!r}): each needs a word "
                             "of its own")
    for key, word in faults.items() if lo is not None and hi is not None else ():
        number = parsed(word)
        if number is not None and lo <= (number if at is None else at.value(number)) <= hi:
            raise ValueError(f"{where}: faults: {key}: {word!r} is also a value from {lo:g} to {hi:g}: at that value "
                             "it would read as a fault (faults are what the board says, before scale and offset)")
    if at is not None:
        if values is not None and (at.scale, at.offset) != (1.0, 0.0):
            raise ValueError(f"{where}: values are what stands in the register, without scale and offset")
        for key, limit in (("min", lo), ("max", hi)) if limits and values is None else ():
            if not at.fits(raw := at.raw(limit)):
                raise ValueError(f"{where}: {key} {limit:g} would be {digits(raw)} in the {holds(at)}")
    return {"name": name, "unit": str(data.get("unit") or ""), "min": lo, "max": hi, "values": values, "faults": faults,
            "decimals": decimals, "modbus": at}


def _decimals(send: str | None, name: str) -> int | None:
    for _literal, field_name, spec, _conversion in string.Formatter().parse(send or ""):
        if field_name == name and spec:
            return int(_DECIMALS.fullmatch(spec).group(1))      # type: ignore[union-attr]
    return None


def _output(name: str, data: object, channels: list[str], connection: str) -> Output:
    data, exchange, at = a_table(data, name), None, None
    if connection.startswith("modbus"):
        only(no_text(data, name), (*AT, *_OUTPUT), name)
        at = address_of(data, name, connection, writes=True)
    else:
        no_modbus(data, name)
        only(data, ("send", *REPLY, *_OUTPUT), name)
        exchange = _exchange({k: v for k, v in data.items() if k in ("send", *REPLY)}, name, fields={"value": ""},
                             names=channels)
    common = _channel(name, data, name, limits=True, at=at,
                      decimals=None if exchange is None else _decimals(exchange.send, "value"))
    if common["decimals"] is not None and any(parsed(word) is None for word in (common["values"] or {}).values()):
        raise ValueError(f"{name}: send can only say how many decimals {{value}} has if every one of its values is a number")
    if data.get("safe") is None:
        raise ValueError(f"{name}: `safe` is missing: the value it is to have when something fails")
    span = 0.0 if common["values"] is not None else common["max"] - common["min"]
    tolerance = a_number(data, "tolerance", name, 0.005 * span, least=0) or 0.0
    if span and tolerance > (widest := _WIDEST_TOLERANCE * span):
        raise ValueError(f"{name}: tolerance must be at most {widest:g} here, a quarter of the range from {common['min']:g} to "
                         f"{common['max']:g}, not {tolerance:g}: an output that is far from its safe value would count as safe")
    readback = data.get("readback", True)
    if readback not in (True, False, "none"):
        raise ValueError(f"{name}: readback can only be none")
    out = Output(**common, when=a_choice(data, "when", name, "after_power", ("now", "after_power")),
                 tolerance=tolerance,
                 settle_ms=int(a_number(data, "settle_ms", name, 0, least=0, most=60_000) or 0),
                 readback=readback is True, exchange=exchange)
    try:
        return replace(out, safe=out.wanted(data["safe"]))
    except ValueError as exc:
        raise ValueError(f"{name}: safe: {exc}") from None


def _action(name: str, data: object, connection: str) -> Action:
    data, exchange, at, value = a_table(data, name), None, None, ""
    given = a_table(data.get("params", {}), f"{name}: params")
    if connection.startswith("modbus"):
        only(no_text(data, name), (*AT, "value", "params"), name)
        at = address_of(data, name, connection, writes=True)
        if len(given) > 1 or given and "value" in data:
            raise ValueError(f"{name}: one coil or register is written: either `value`, or one parameter")
        if not given:
            if data.get("value") is None and at.type != "bit":
                raise ValueError(f"{name}: what is written there? `value` is missing, or `params` with one parameter")
            if (at.scale, at.offset) != (1.0, 0.0):
                raise ValueError(f"{name}: value is what is written into the register, without scale and offset")
            value = stands_there(data.get("value", 1), f"{name}: value", at)
    else:
        no_modbus(data, name)
        only(data, ("send", *REPLY, "params"), name)
        exchange = _exchange({k: v for k, v in data.items() if k != "params"}, name, fields=dict.fromkeys(given, ""))
    params = {}
    for key, spec in given.items():
        where = f"{name}: {key}"
        spec = a_table(spec, where)
        only(spec, _CHANNEL, where)
        _check_name(key, where, reserved=())
        params[key] = Channel(**_channel(key, spec, where, limits=True, at=at,
                                         decimals=None if exchange is None else _decimals(exchange.send, key)))
    return Action(name, exchange, params, at, value)


def _check_name(name: object, where: str, reserved: Iterable[str] = _RESERVED) -> None:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name in reserved:
        raise ValueError(f"{where}: {name!r} cannot be used as a name: a letter, then up to 31 letters, digits or _"
                         f"{'' if not reserved else ' (and not ' + ', '.join(reserved) + ')'}")


def _settings(data: Mapping, where: str, connection: str) -> Settings:
    timeout = a_number(data, "timeout_s", where, 2.0, least=MIN_TIMEOUT_S)
    longest = timeout * 1000 / 4            # one lost message must not use up the time
    dtr = data.get("dtr")
    if dtr not in (None, True, False):
        raise ValueError(f"{where}: dtr must be true or false")
    port = a_number(data, "default_port", where, 502 if connection == "modbus-tcp" else None, least=1, most=65535)
    eol = data.get("eol", "\n")
    if eol not in ("\n", "\r\n", "\r"):
        raise ValueError(f'{where}: eol must be "\\n", "\\r\\n" or "\\r"')
    pause = a_number(data, "min_poll_ms", where, 100, least=0)
    if pause > longest:
        raise ValueError(f"{where}: min_poll_ms must be at most a quarter of timeout_s, which is {longest:g} here, not "
                         f"{pause:g}: for that, timeout_s has to be {pause * 4 / 1000:g} or more")
    return Settings(
        baudrate=int(a_number(data, "baudrate", where, 9600, least=50)),
        parity=a_choice(data, "parity", where, "none", ("none", "even", "odd")),
        stopbits=a_choice(data, "stopbits", where, 1, (1, 2)), dtr=dtr, default_port=None if port is None else int(port),
        eol=eol, timeout_s=timeout,
        reply_timeout_ms=int(a_number(data, "reply_timeout_ms", where, min(500.0, longest), least=1, most=longest)),
        pacing_ms=int(a_number(data, "pacing_ms", where, 0, least=0)),
        boot_delay_ms=int(a_number(data, "boot_delay_ms", where, 0, least=0, most=30_000)),
        poll_s=a_number(data, "poll_s", where, 1.0, least=0.05), stale_s=a_number(data, "stale_s", where, 5.0, least=0.1),
        device_id=device_id_of(data, where, connection) or 1, min_poll_ms=pause)


def parse_io_profile(data: object, *, source: str) -> IoProfile:
    """The board that `data` (the file as YAML gives it) describes. `ValueError` says what is wrong, and where."""
    data = dict(a_table(data, "the file"))
    ident = data.get("id")
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise ValueError(f"id: {ident!r}: up to 32 of a-z, 0-9 and '-', not starting with '-'")
    only(data, (*_TOP, *_SETTINGS), ident)
    if data.get("format", 1) != 1:
        raise ValueError(f"{ident}: format {data['format']!r} is not known; this version reads format: 1")
    if data.get("archetype") != "io":
        raise ValueError(f"{ident}: archetype must be io")
    connection = a_choice(data, "connection", ident, "", CONNECTIONS)
    modbus = connection.startswith("modbus")
    if modbus:
        for key in ("reads", "safe", "error", "eol"):
            if key in data:
                raise ValueError(f"{key}: only for boards that speak text"
                                 + (". With Modbus, every channel is read at its address" if key == "reads" else ""))
    else:
        no_modbus(data, ident)
    settings = _settings(data, ident, connection)

    given = {kind: a_table(data.get(kind) or {}, kind) for kind in ("outputs", "inputs", "actions")}
    channels = [*given["outputs"], *given["inputs"]]
    for name in (*channels, *given["actions"]):
        _check_name(name, "name")
        if (*channels, *given["actions"]).count(name) > 1:
            raise ValueError(f"{name}: there twice (as an output, an input or an action)")
    outputs = {name: _output(name, spec, channels, connection) for name, spec in given["outputs"].items()}
    inputs = {}
    for name, spec in given["inputs"].items():
        spec, at = a_table(spec or {}, name), None
        if modbus:
            only(no_text(spec, name), (*AT, *_CHANNEL), name)
            at = address_of(spec, name, connection, writes=False)
        else:
            no_modbus(spec, name)
            only(spec, _CHANNEL, name)
        inputs[name] = Channel(**_channel(name, spec, name, limits=False, at=at))
    actions = {name: _action(name, spec, connection) for name, spec in given["actions"].items()}
    _check_addresses(outputs, actions, settings)

    if not outputs and not inputs and not actions:
        raise ValueError(f"{ident}: there is nothing in it: no outputs, no inputs and no actions")

    listed = data.get("reads") or []
    if not isinstance(listed, list):
        raise ValueError("reads: expected a list, each entry starting with `- `")
    reads = tuple(_exchange(spec, f"reads, entry {n}", names=channels, sends=False, answers=True)
                  for n, spec in enumerate(listed, 1))
    read = {*outputs, *inputs} if modbus else {
        name for exchange in reads for name in (exchange.reply.names if exchange.reply else ())}
    for name, out in outputs.items():
        if out.readback and name not in read:
            raise ValueError(f"{name}: in none of the reads, so nobody could confirm it: add it to one, or say "
                             "`readback: none` if the board cannot report it")
    for name in inputs:
        if name not in read:
            raise ValueError(f"{name}: in none of the reads, so it would never have a value")

    identify: Exchange | Identity | None = None
    if data.get("identify") is not None:
        identify = identity_of(data["identify"], connection) if modbus else \
            _exchange(data["identify"], "identify", answers=True)
    elif modbus and not inputs and not any(out.readback for out in outputs.values()):
        raise ValueError(f"{ident}: `identify` is missing: this file has nothing that can be read, so nobody could tell "
                         "whether the module is there")
    elif outputs and not modbus:
        raise ValueError(f"{ident}: `identify` is missing: with outputs, MetriDeck has to be able to ask whether this is "
                         "the right board, as COM numbers change places")
    keepalive: Exchange | Literal["any"] | None = data.get("keepalive")     # type: ignore[assignment]
    if keepalive not in (None, "any"):
        if modbus:
            raise ValueError("keepalive: with Modbus it can only be `any`: the module has a timer of its own, which any "
                             "message starts again")
        if not {"reply", "regex", "json"} & set(a_table(keepalive, "keepalive")):
            raise ValueError("keepalive: `reply` is missing: without an answer nobody would notice that the board no longer hears "
                             "it. Let the firmware answer that line, with OK for example")
        keepalive = _exchange(keepalive, "keepalive", fields={"timeout_ms": ""}, answers=True)
    error = None if data.get("error") is None else Reply(data["error"], "error")
    safe = None if data.get("safe") is None else _exchange(data["safe"], "safe")
    if safe is not None and safe.reply is None and (blind := [name for name, out in outputs.items() if not out.readback]):
        raise ValueError(f"safe: `reply` is missing: {blind[0]} cannot report itself, so nobody would notice if the board did not "
                         "take this line. Let the firmware answer it, or leave `safe` out: then each output is set by itself")
    if not modbus:
        said = [(f"reads, entry {n}", exchange) for n, exchange in enumerate(reads, 1)]
        asked = [*((where, exchange) for where, exchange in said if exchange.send is not None),
                 *((name, x.exchange) for name, x in (*outputs.items(), *actions.items())), ("keepalive", keepalive), ("safe", safe)]
        check_lines([(where, x.reply) for where, x in said if x.send is None and x.reply is not None],
                    [(where, x.reply) for where, x in asked if isinstance(x, Exchange) and x.reply is not None],
                    identify.reply if isinstance(identify, Exchange) else None, error, {**inputs, **outputs})
    return _with_enough_time(IoProfile(
        id=ident, display_name=str(data.get("display_name") or ident), connection=connection, settings=settings,
        outputs=outputs, inputs=inputs, reads=reads, actions=actions, identify=identify, keepalive=keepalive,
        error=error, safe=safe, source=source, fingerprint=hashlib.sha256(repr(data).encode()).hexdigest(), data=data))


def _with_enough_time(profile: IoProfile) -> IoProfile:
    """Every module has to hear something four times in `timeout_s`, and that may take up half of the line at most. And what a
    board prints by itself has to wait while an answer is awaited."""
    s, modules, own_line = profile.settings, len(profile.devices) or 1, isinstance(profile.keepalive, Exchange)
    if s.pacing_ms > (most := s.timeout_s * 1000 / 4 / (2 * modules if modules > 1 or own_line else 1)):
        why = f" ({modules} modules on one cable)" if modules > 1 else " (`keepalive` is a line of its own)" if own_line else ""
        raise ValueError(f"{profile.id}: pacing_ms must be at most {most:g} here{why}, not {s.pacing_ms}: for that, timeout_s "
                         f"has to be {s.pacing_ms * s.timeout_s / most:g} or more")
    if modules > 1 and profile.connection == "modbus-rtu" and (takes := 1000 * exchange_s(s.baudrate)) > most:
        raise ValueError(f"{profile.id}: {modules} modules at {s.baudrate} baud cannot all be asked four times in timeout_s = "
                         f"{s.timeout_s:g} s and leave time for anything else: timeout_s has to be "
                         f"{math.ceil(10 * takes * s.timeout_s / most) / 10:g} or more, or the baudrate higher")
    least = 2 * (s.reply_timeout_ms + s.pacing_ms) / 1000
    if s.stale_s < least and any(x.send is None for x in profile.reads):
        raise ValueError(f"{profile.id}: stale_s must be at least {least:g} here, not {s.stale_s:g}: what the board prints by "
                         "itself has to wait while an answer is awaited (twice reply_timeout_ms and pacing_ms)")
    return profile


class _Loader(UniqueKeyLoader):
    """YAML without one surprise: to it, 00010 is 8. Manuals write addresses like that."""


def _whole_number(loader: _Loader, node: yaml.ScalarNode) -> int:
    if ":" in node.value:
        raise ValueError(f"line {node.start_mark.line + 1}: YAML reads {node.value} as a number to the base of 60. Put it "
                         "in quotes if it is a word of the board")
    if re.fullmatch(r"[+-]?0[0-9_]+", node.value):
        raise ValueError(f"line {node.start_mark.line + 1}: {node.value} has a leading zero, which YAML reads as something "
                         f"else. Write {int(node.value)}, or put it in quotes if it is a word of the board")
    return loader.construct_yaml_int(node)


_Loader.add_constructor("tag:yaml.org,2002:int", _whole_number)


def io_profile_from_text(text: str, *, source: str) -> IoProfile:
    try:
        data = yaml.load(text, _Loader)  # noqa: S506 (it is a SafeLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"the file is not valid YAML: {exc}") from None
    return replace(parse_io_profile(data, source=source), fingerprint=fingerprint(text), text=text)


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_io_profile(path: Path) -> IoProfile:
    return io_profile_from_text(Path(path).read_text(encoding="utf-8"), source=str(path))
