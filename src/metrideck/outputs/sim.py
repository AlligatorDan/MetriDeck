"""A simulated power supply or electronic load, built from its SCPI profile.

Its physical state belongs to it alone: nothing the engine records can change what it reports. Commands
arrive over `SimConnection`s (ordinary `Transport`s), and every fault the output-safety design names can be
injected: ignored and delayed commands (which may run after their connection has closed), failures before,
after or instead of a reply, garbage or stale replies, a slow relay, front-panel changes and a different unit
answering at the same address. `trace` records the conversation and, separately, every physical change.

Used by the tests and by `--fake` supplies and loads.
"""
from __future__ import annotations

import itertools
import re
import string
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from ..drivers.scpi_profile import LOAD_INPUT, CommandSpec, ScpiProfile
from ..errors import DsoError, ScopeTimeout

_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_LOAD_LEVELS = {"CC": 0.5, "CV": 12.0, "CR": 100.0, "CP": 6.0}
_LOAD_WORDS = {"CC": "CURRent", "CV": "VOLTage", "CR": "RESistance", "CP": "POWer"}


def _normal(cmd: str) -> str:
    return " ".join(cmd.split()).upper()


@dataclass(frozen=True)
class Event:
    """One entry of `SimInstrument.trace`. `kind`: recv, exec, ignored, delayed, reply, physical, front."""

    seq: int
    kind: str
    detail: str
    connection: int | None = None
    channel: str | None = None
    on: bool | None = None


@dataclass
class _Fault:
    kind: str
    pattern: str
    count: int
    when: str = ""
    exc: BaseException | None = None
    text: str = ""

    def matches(self, cmd: str) -> bool:
        return self.count > 0 and _normal(self.pattern) == _normal(cmd)


@dataclass
class _Supply:
    on: bool = False
    v_set: float = 5.0
    i_set: float = 1.0


@dataclass
class _Template:
    """A profile command template turned into a pattern for incoming commands."""

    name: str
    kind: Literal["write", "query"]
    regex: re.Pattern
    spec: CommandSpec


def _compile(name: str, kind: Literal["write", "query"], template: str, spec: CommandSpec,
             channels: tuple[str, ...]) -> _Template:
    parts = []
    for literal, field_name, _fmt, _conv in string.Formatter().parse(template):
        parts.append(r"\s*".join(re.escape(word) for word in literal.split()) if literal.strip() else
                     (r"\s+" if literal else ""))
        if literal and literal[-1].isspace() and literal.strip():
            parts.append(r"\s+")
        if field_name is None:
            continue
        parts.append({
            "ch": "(?P<ch>" + "|".join(re.escape(c) for c in channels) + ")" if channels else r"(?P<ch>\w+)",
            "value": f"(?P<value>{_NUMBER})",
            "on_off": "(?P<on_off>ON|OFF)",
            "on_10": "(?P<on_10>[01])",
            "mode": r"(?P<mode>\w+)",
            "cmd": r"(?P<cmd>.+)",
        }[field_name])
    return _Template(name, kind, re.compile("^" + "".join(parts) + "$", re.IGNORECASE), spec)


class SimConnection:
    """One connection to the simulator: a `Transport`. Replies queue per connection, as on a socket."""

    def __init__(self, sim: "SimInstrument", number: int, timeout_ms: int = 3000) -> None:
        self._sim = sim
        self.number = number
        self.resource_name = f"sim://{sim.profile.id}/{number}"
        self.timeout_ms = timeout_ms
        self.identity: str | None = None
        self.lost = False
        self.closed = False
        self.replies: deque[str] = deque()

    def _check(self) -> None:
        if self.closed or self.lost:
            raise DsoError(f"{self.resource_name} is {'closed' if self.closed else 'lost'}")

    def write(self, cmd: str) -> None:
        self._check()
        self._sim._receive(self, cmd.strip())

    def write_raw(self, data: bytes) -> None:
        self.write(data.decode("ascii", errors="replace"))

    def read_raw(self) -> bytes:
        return (self._read() + "\n").encode("ascii", errors="replace")

    def _read(self) -> str:
        self._check()
        if not self.replies:
            raise ScopeTimeout(f"{self.resource_name} did not answer within {self.timeout_ms} ms")
        return self.replies.popleft()

    def query(self, cmd: str) -> str:
        self.write(cmd)
        fault = self._sim._take_fault("reply", cmd)
        if fault is not None:
            raise fault.exc if fault.exc is not None else ScopeTimeout(f"{self.resource_name}: interrupted")
        return self._read()

    def query_binary(self, cmd: str) -> bytes:
        raise DsoError(f"{self.resource_name}: no binary queries")

    def close(self) -> None:
        self.closed = True


class SimInstrument:
    """A supply or load that behaves as its profile says. Thread-safe: one lock around everything."""

    def __init__(self, profile: ScpiProfile, *, idn: str | None = None, serial: str = "SIM-001") -> None:
        if profile.archetype not in ("power_stimulus", "electronic_load"):
            raise ValueError(f"{profile.id} is not a supply or load")
        self.profile = profile
        self.supply = profile.archetype == "power_stimulus"
        self._idn_base = idn or self._default_idn(profile)
        self.serial = serial
        self._lock = threading.RLock()
        self._seq = itertools.count(1)
        self._numbers = itertools.count(1)
        self.trace: list[Event] = []
        self._faults: list[_Fault] = []
        self._lag: dict[str, int] = {}
        self._reported: dict[str, tuple[bool, int]] = {}   # the old state a slow relay still reports, how often
        self._delayed: list[tuple[SimConnection, str]] = []
        self.connections: list[SimConnection] = []
        self.outputs: dict[str, _Supply] = {ch: _Supply() for ch in profile.switches} if self.supply else {}
        self.load_on = False
        self.load_mode = "CC"
        self.levels = dict(_LOAD_LEVELS)
        self.hook: Callable[[str, SimConnection], None] | None = None    # called on every received command
        self.tripped: set[str] = set()          # outputs whose own protection (OVP, OCP) holds them off
        self.silent = False                     # it takes no command and answers nothing, on a connection that is fine
        self.deaf = False                       # it answers every question, and does nothing that it is told
        self.unplugged = False                  # no connection to it
        names = profile.switches if self.supply else ()
        self._templates: list[_Template] = []
        for name, spec in profile.commands.items():
            if spec.write:
                self._templates.append(_compile(name, "write", spec.write, spec, names))
            if spec.query:
                self._templates.append(_compile(name, "query", spec.query, spec, names))

    @staticmethod
    def _default_idn(profile: ScpiProfile) -> str:
        from ..drivers.scpi_profile import _fake_idn_for_profile

        return _fake_idn_for_profile(profile)

    # ---- the outside world ------------------------------------------------------------------------
    @property
    def idn(self) -> str:
        parts = self._idn_base.split(",")
        if len(parts) >= 3:
            parts[2] = self.serial
        return ",".join(parts)

    def connect(self, timeout_ms: int = 3000) -> SimConnection:
        with self._lock:
            if self.unplugged:
                raise DsoError(f"sim://{self.profile.id}: no connection")
            conn = SimConnection(self, next(self._numbers), timeout_ms)
            self.connections.append(conn)
            return conn

    def is_on(self, channel: str) -> bool:
        with self._lock:
            return self.load_on if channel == LOAD_INPUT else self.outputs[channel].on

    def on_history(self, channel: str) -> list[bool]:
        return [e.on for e in self.trace if e.kind in ("physical", "front") and e.channel == channel]

    def setting(self, channel: str) -> tuple[float, float]:
        with self._lock:
            out = self.outputs[channel]
            return out.v_set, out.i_set

    def level(self, mode: str) -> float:
        with self._lock:
            return self.levels[mode]

    def press(self, channel: str, on: bool) -> None:
        """Somebody switches the output on the front panel."""
        with self._lock:
            self._physical(channel, on, kind="front")

    def trip(self, channel: str) -> None:
        """Its own protection switches the output off, and holds it off whatever it is told."""
        with self._lock:
            self.tripped.add(channel)
            self._physical(channel, False, kind="front")

    def unplug(self) -> None:
        with self._lock:
            self.unplugged = True
            for conn in self.connections:
                conn.lost = True

    def plug_in(self) -> None:
        self.unplugged = False

    def replace_unit(self, *, serial: str) -> None:
        """Another unit of the same model now answers at this address."""
        with self._lock:
            self.serial = serial

    def run_delayed(self, which: int | None = None) -> None:
        """Execute every delayed command now, in the order received, whatever became of its connection. `which`: only
        that one of them."""
        with self._lock:
            delayed = self._delayed if which is None else [self._delayed[which]]
            self._delayed = [] if which is None else [*self._delayed[:which], *self._delayed[which + 1:]]
            for conn, cmd in delayed:
                self._execute(conn, cmd, reply=False)

    # ---- faults -----------------------------------------------------------------------------------
    def ignore(self, cmd: str, count: int = 1) -> None:
        self._faults.append(_Fault("ignore", cmd, count))

    def delay(self, cmd: str, count: int = 1) -> None:
        self._faults.append(_Fault("delay", cmd, count))

    def fail(self, cmd: str, *, when: Literal["before", "after", "reply"], exc: BaseException,
             count: int = 1) -> None:
        """`before`: nothing reached the instrument. `after`: it did and was executed, then the link failed.
        `reply`: the query was executed and answered, but reading the answer was interrupted (it stays queued)."""
        self._faults.append(_Fault(when if when == "reply" else "fail", cmd, count, when=when, exc=exc))

    def reply(self, cmd: str, text: str, count: int = 1) -> None:
        self._faults.append(_Fault("text", cmd, count, text=text))

    def lag(self, channel: str, *, reads: int) -> None:
        """The next `reads` state reports of `channel` after a switch still give the old state."""
        self._lag[channel] = reads

    def _take_fault(self, kind: str, cmd: str) -> _Fault | None:
        with self._lock:
            for f in self._faults:
                if f.kind == kind and f.matches(cmd):
                    f.count -= 1
                    return f
            return None

    # ---- the instrument ---------------------------------------------------------------------------
    def _event(self, kind: str, detail: str, conn: SimConnection | None = None, **kw: Any) -> None:
        self.trace.append(Event(next(self._seq), kind, detail, None if conn is None else conn.number, **kw))

    def _receive(self, conn: SimConnection, cmd: str) -> None:
        with self._lock:
            fault = self._take_fault("fail", cmd)
            if fault is not None and fault.when == "before":
                conn.lost = True
                raise fault.exc
            self._event("recv", cmd, conn)
            if self.hook is not None:
                self.hook(cmd, conn)
            if self.silent or self.deaf and not cmd.split(" ")[0].endswith("?") or self._take_fault("ignore", cmd) is not None:
                self._event("ignored", cmd, conn)
            elif self._take_fault("delay", cmd) is not None:
                self._event("delayed", cmd, conn)
                self._delayed.append((conn, cmd))
            else:
                self._execute(conn, cmd, reply=True)
            if fault is not None:
                conn.lost = True
                raise fault.exc

    def _execute(self, conn: SimConnection, cmd: str, *, reply: bool) -> None:
        self._event("exec", cmd, conn)
        answer = self._interpret(cmd)
        text = self._take_fault("text", cmd)
        if text is not None:
            answer = text.text
        if answer is not None and reply and not conn.closed:
            conn.replies.append(answer)
            self._event("reply", answer, conn)

    def _physical(self, channel: str, on: bool, *, kind: str = "physical") -> None:
        if channel == LOAD_INPUT:
            changed, self.load_on = self.load_on != on, on
        else:
            changed, self.outputs[channel].on = self.outputs[channel].on != on, on
        if changed:
            self._lag.setdefault(channel, 0)
            self._event(kind, f"{channel} {'ON' if on else 'OFF'}", channel=channel, on=on)
            self._reported[channel] = (not on, self._lag.pop(channel, 0))

    def _state_seen(self, channel: str) -> bool:
        old, reads = self._reported.get(channel, (False, 0))
        if reads > 0:
            self._reported[channel] = (old, reads - 1)
            return old
        return self.is_on(channel)

    def _interpret(self, cmd: str) -> str | None:
        if _normal(cmd) == "*IDN?" or (self.profile.commands.get("identify") and _normal(cmd) == _normal(
                self.profile.commands["identify"].query or "*IDN?")):
            return self.idn
        is_query = cmd.split()[0].endswith("?") if cmd.split() else False
        for t in self._templates:
            if (t.kind == "query") != is_query:
                continue
            m = t.regex.match(cmd.strip())
            if m is None:
                continue
            return self._command(t, m.groupdict())
        return None                             # an unknown query is never answered

    def _command(self, t: _Template, g: dict[str, str]) -> str | None:
        ch = g.get("ch") or (self.profile.channels[0] if self.supply and self.profile.channels else LOAD_INPUT)
        if t.name in ("set_output", "set_input", "read_output_state", "read_input_state"):
            if t.kind == "write":
                on = (g.get("on_off") or "").upper() == "ON" or g.get("on_10") == "1"
                self._physical(ch, on and ch not in self.tripped)
                return None
            if t.spec.bitmask:
                reg = sum(1 << bit for c, bit in t.spec.bitmask.items() if self._state_seen(c))
                return f"0x{reg:04X}"
            on = self._state_seen(ch)
            return ("1" if on else "0") if self._reports_10(t) else ("ON" if on else "OFF")
        if self.supply:
            return self._supply_command(t, ch, g)
        return self._load_command(t, g)

    def _reports_10(self, t: _Template) -> bool:
        write = self.profile.commands.get(t.name.replace("read_", "set_").replace("_state", ""))
        write = write or self.profile.commands.get("set_input" if not self.supply else "set_output")
        return bool(write and write.write and "{on_10}" in write.write)

    def _supply_command(self, t: _Template, ch: str, g: dict[str, str]) -> str | None:
        out = self.outputs.get(ch)
        if out is None:
            return None
        if t.name == "set_voltage":
            if t.kind == "write":
                out.v_set = float(g["value"])
                return None
            return f"{out.v_set:.4f}"
        if t.name == "set_current":
            if t.kind == "write":
                out.i_set = float(g["value"])
                return None
            return f"{out.i_set:.4f}"
        if t.name == "read_voltage":
            return f"{(out.v_set if out.on else 0.0):.4f}"
        if t.name == "read_current":
            return f"{(min(out.i_set, out.v_set / 10.0) if out.on else 0.0):.4f}"
        return None

    def _load_command(self, t: _Template, g: dict[str, str]) -> str | None:
        words = {canon: word for canon, word in (self.profile.modes or _LOAD_WORDS).items()}
        if t.name == "set_mode":
            if t.kind == "query":
                return words.get(self.load_mode, self.load_mode)
            raw = g["mode"].upper()
            for canon, word in words.items():
                if raw in (canon.upper(), word.upper()):
                    self.load_mode = canon
            return None
        if t.name.startswith("set_level"):
            mode = t.name.removeprefix("set_level_").upper() if t.name != "set_level" else self.load_mode
            if t.kind == "write":
                self.levels[mode] = float(g["value"])
                return None
            return f"{self.levels[mode]:.4f}"
        on, level, mode = self.load_on, self.levels[self.load_mode], self.load_mode
        volts = (level if mode == "CV" else 12.0) if on else 12.05
        amps = ({"CC": level, "CR": volts / max(level, 0.1), "CP": level / max(volts, 0.1)}.get(mode, 0.5)
                if on else 0.0)
        return {"read_voltage": f"{volts:.4f}", "read_current": f"{amps:.4f}",
                "read_power": f"{volts * amps:.4f}"}.get(t.name)


__all__ = ["Event", "SimConnection", "SimInstrument"]
