"""A simulated board from any description file: for `--fake`, and for tests, where it can also fail.

It works on bytes, as a real one does, and through its commands one after the other, a late answer included."""
from __future__ import annotations

import re
import string
import threading
from collections.abc import Callable
from typing import Any

from ..errors import ExchangeFailed
from .profile import Channel, Exchange, IoProfile, Output
from .types import Value

FAULTS = ("lost_command", "lost_reply", "late_reply", "garbled_reply", "wrong_reply", "ignored", "restart", "hang",
          "cable")
_RESTART_S = 1.0
_PRINTS_EVERY_S = 1.0


class VirtualClock:
    """Time that passes only when somebody waits."""

    def __init__(self) -> None:
        self.now = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.now += max(0.0, float(seconds))


class SimBoard:
    """`outputs` is what its pins really do. `faults`: the number of an exchange (its index in `received`), or the text
    of a command (the next time it comes, once), to one of `FAULTS`:

    `lost_command` never arrives; `lost_reply` is done, but not answered; `late_reply` is answered after the reply
    timeout; `garbled_reply` is answered with something unreadable; `wrong_reply` is one believable wrong value of an
    output in a read; `ignored` is answered and not done; `restart` starts the firmware anew; `hang` stops it for
    good, its timer included; `cable` breaks the connection."""

    def __init__(self, profile: IoProfile, *, clock: Any = None, timer: bool | None = None) -> None:
        """`clock`: can be called and has `sleep`. `timer`: whether its firmware goes safe by itself (default: as the
        file says). It starts with the first sign of life."""
        self.profile = profile
        self.clock = VirtualClock() if clock is None else clock
        self.timer = profile.goes_safe_by_itself if timer is None else timer
        self.firmware_safe: dict[str, Value] = {name: out.safe for name, out in profile.outputs.items()}
        self.received: list[str] = []           # each command sent to it, lost ones too
        self.history: list[tuple[float, str, Value]] = []       # each change of an output by a command, timer, restart
        self.faults: dict[int | str, str] = {}
        self.before: Callable[[int, str], None] | None = None
        self.delay = 0.002                      # s, to answer
        self.restarts_on_connect = 0.0          # s of silence, as an Arduino Mega does
        self.silent = False                     # it hears nothing and says nothing, on a connection that is fine
        self.refuses: dict[str, str] = {}       # commands it answers with an error, and what that says
        self.stuck: dict[str, Value] = {}       # what an output does from now on, whatever it is told
        self._lock = threading.RLock()
        self._outputs: dict[str, Value] = dict(self.firmware_safe)
        self._inputs: dict[str, str] = {name: _first(channel) for name, channel in profile.inputs.items()}
        self._alive_until: float | None = None
        self._silent_until = float("-inf")
        self._hung = False
        self._unplugged_until = float("-inf")
        self._streams: list[SimStream] = []
        self._commands = [(kind, name, _pattern(exchange.send), exchange) for kind, name, exchange in _known(profile)]
        self.prints = [x.reply for x in profile.reads if x.send is None and x.reply is not None]

    # ---- for whoever uses it ---------------------------------------------------------------------------------
    @property
    def outputs(self) -> dict[str, Value]:
        with self._lock:
            self._look_at_the_pins()
            return self._outputs

    def set_input(self, name: str, value: Value) -> None:
        """What an input reads from now on: a value, the name of one of its faults, or "nan"."""
        channel = self.profile.inputs.get(name)
        if channel is None:
            raise ValueError(f"{self.profile.id} has no input {name!r} (it has: {', '.join(self.profile.inputs)})")
        if str(value) in channel.faults:
            self._inputs[name] = channel.faults[str(value)]
        elif str(value) == "nan":
            self._inputs[name] = "nan"
        else:
            self._inputs[name] = channel.wire(channel.wanted(value))

    def restart(self, silent: float = _RESTART_S) -> None:
        with self._lock:
            self._hung, self._alive_until = False, None
            self._silent_until = self.clock() + silent
            self._all_safe(self.clock())

    def connect(self) -> SimStream:
        with self._lock:
            if self.clock() < self._unplugged_until:
                raise ExchangeFailed("no connection to the board", kind="lost", wanted="connect")
            if self.restarts_on_connect:
                self.restart(self.restarts_on_connect)
            self._streams = [s for s in self._streams if not s.broken] + [SimStream(self)]
            return self._streams[-1]

    def unplug(self, seconds: float = float("inf")) -> None:
        """The cable is pulled, for so long; the board keeps its power."""
        with self._lock:
            self._unplugged_until = self.clock() + seconds
            for stream in self._streams:
                stream.broken = True

    def plug_in(self) -> None:
        self._unplugged_until = float("-inf")

    # ---- its firmware ----------------------------------------------------------------------------------------
    def _change(self, name: str, value: Value, at: float) -> None:
        value = self.stuck.get(name, value)
        if self._outputs[name] != value:
            self._outputs[name] = value
            self.history.append((at, name, value))

    def _all_safe(self, at: float) -> None:
        for name, value in self.firmware_safe.items():
            self._change(name, value, at)

    def _look_at_the_pins(self) -> None:
        """What has happened to them since the last time: the timer of its firmware, a fault."""
        for name in self.stuck:
            self._change(name, self._outputs[name], self.clock())
        if self._alive_until is not None and not self._hung and self.clock() >= self._alive_until:
            at, self._alive_until = self._alive_until, None
            self._all_safe(at)

    def texts(self) -> dict[str, str]:
        """What it would say about each channel now."""
        return {**{name: self.profile.outputs[name].wire(value) for name, value in self.outputs.items()}, **self._inputs}

    def take(self, line: str, stream: SimStream) -> None:
        """A command has been sent to it."""
        with self._lock:
            self._look_at_the_pins()
            n = len(self.received)
            self.received.append(line)
            if self.before is not None:
                self.before(n, line)
            fault = self.faults.pop(n, None) or self.faults.pop(line, None)
            if fault == "cable":
                stream.broken = True
                raise ExchangeFailed("the connection is gone", kind="lost")
            if fault == "restart":
                self.restart()
            if fault == "hang":
                self._hung = True
            if fault == "lost_command" or self._hung or self.silent or self.clock() < self._silent_until:
                return
            if line in self.refuses:
                answer = self._error(self.refuses[line])
            else:
                answer = self._do(line, really=fault != "ignored", wrong=fault == "wrong_reply")
            if self.profile.keepalive == "any" and self.timer:
                self._alive_until = self.clock() + self.profile.settings.timeout_s
            if answer is None or fault == "lost_reply":
                return
            if fault == "garbled_reply":
                answer = "~" + answer[:len(answer) // 2]
            late = self.profile.settings.reply_timeout_ms / 1000 + 0.1 if fault == "late_reply" else 0.0
            stream.answer(answer, self.delay + late)

    def _do(self, line: str, *, really: bool, wrong: bool) -> str | None:
        for kind, name, pattern, exchange in self._commands:
            m = pattern.fullmatch(line)
            if m is None:
                continue
            if kind == "output":
                value = self.profile.outputs[name].heard(m.group("value")).value
                if value is None:
                    return self._error(f"{name} cannot be {m.group('value')}")
                if really:
                    self._change(name, value, self.clock())
            elif kind == "safe" and really:
                self._all_safe(self.clock())
            elif kind == "keepalive" and self.timer:
                given = m.groupdict().get("timeout_ms")
                self._alive_until = self.clock() + (self.profile.settings.timeout_s if given is None
                                                    else float(given) / 1000)
            texts = self.texts()
            if wrong and kind == "read":
                texts.update(self._lie(exchange.reply.names))
            return None if exchange.reply is None else exchange.reply.render(texts)
        return self._error(f"what is {line}")

    def _error(self, message: str) -> str | None:
        return None if self.profile.error is None else self.profile.error.render({"message": message})

    def _lie(self, names: tuple[str, ...]) -> dict[str, str]:
        """One output says what is not so: safe if one is away from it, else away."""
        outputs = [self.profile.outputs[name] for name in names if name in self.profile.outputs]
        for out in outputs:
            if not out.same(self._outputs[out.name], out.safe):
                return {out.name: out.wire(out.safe)}
        return {out.name: out.wire(_away(out)) for out in outputs[:1]}


class SimStream:
    """The connection to it."""

    def __init__(self, board: SimBoard) -> None:
        self.board = board
        self.broken = False
        self._partial = b""
        self._coming: list[tuple[float, bytes]] = []
        self._busy_until = 0.0
        self._prints_at = board.clock() + _PRINTS_EVERY_S

    def _check(self) -> None:
        if self.broken:
            raise ExchangeFailed("the connection is gone", kind="lost")

    def answer(self, line: str, delay: float) -> None:
        self._busy_until = max(self._busy_until, self.board.clock()) + delay
        self._coming.append((self._busy_until, line.encode("utf-8") + b"\r\n"))

    def write(self, data: bytes) -> None:
        self._check()
        *lines, self._partial = re.split(rb"[\r\n]", self._partial + data)
        for line in lines:
            if line:
                self.board.take(line.decode("utf-8", "replace"), self)

    def read(self, timeout: float) -> bytes:
        self._check()
        clock = self.board.clock
        until = clock() + max(0.0, timeout)
        if self.board.prints and self._prints_at <= until and not self._coming:
            clock.sleep(self._prints_at - clock())
            self._prints_at = clock() + _PRINTS_EVERY_S
            texts = self.board.texts()
            return b"".join(reply.render(texts).encode("utf-8") + b"\n" for reply in self.board.prints)
        if self._coming and self._coming[0][0] <= until:
            clock.sleep(self._coming[0][0] - clock())
            return self._coming.pop(0)[1]
        clock.sleep(until - clock())
        self._check()
        return b""

    def close(self) -> None:
        self.broken = True


def _known(profile: IoProfile) -> list[tuple[str, str, Exchange]]:
    found = [("output", name, out.exchange) for name, out in profile.outputs.items() if out.exchange is not None]
    found += [("action", name, action.exchange) for name, action in profile.actions.items()]
    found += [("read", str(n), exchange) for n, exchange in enumerate(profile.reads) if exchange.send is not None]
    for kind, exchange in (("identify", profile.identify), ("keepalive", profile.keepalive), ("safe", profile.safe)):
        if isinstance(exchange, Exchange):
            found.append((kind, "", exchange))
    return found


def _pattern(send: str | None) -> re.Pattern[str]:
    parts = []
    for literal, name, _spec, _conversion in string.Formatter().parse(send or ""):
        parts.append(re.escape(literal))
        if name is not None:
            parts.append(rf"(?P<{name}>\S+)")
    return re.compile("".join(parts))


def _first(channel: Channel) -> str:
    """What an input reads until it is told: the middle of its range, or its first name."""
    if channel.values is not None:
        return next(iter(channel.values.values()))
    if channel.min is None or channel.max is None:
        return channel.wire(channel.min or channel.max or 0.0)
    return channel.wire((channel.min + channel.max) / 2)


def _away(out: Output) -> Value:
    """A value of this output that is not its safe one."""
    if out.values is not None:
        return next(name for name in out.values if name != out.safe)
    assert out.min is not None and out.max is not None
    return out.min if abs(out.min - float(out.safe)) > abs(out.max - float(out.safe)) else out.max
