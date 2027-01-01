"""A simulated board from any description file: for `--fake`, and for tests, where it can also fail.

It works on bytes, as a real one does, and through its commands one after the other, a late answer included."""
from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ..errors import ExchangeFailed
from .profile import Channel, IoProfile, Output
from .sim_language import language_of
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
        self.prints_every = _PRINTS_EVERY_S     # what it says by itself, whether somebody reads it or not
        self.restarts_on_connect = 0.0          # s of silence, as an Arduino Mega does
        self.silent = False                     # it hears nothing and says nothing, on a connection that is fine
        self.late_by = 0.1                      # s, a `late_reply`
        self.mute = False                       # it hears everything and does it, but its answers do not arrive
        self.silent_modules: set[int] = set()   # Modbus: these are silent, by their device id
        self.mute_modules: set[int] = set()     # Modbus: these are mute
        self.refuses: dict[str, str] = {}       # commands it answers with an error, and what that says (Modbus: its number)
        self.stuck: dict[str, Value] = {}       # what an output does from now on, whatever it is told
        self.highest_register: int | None = None        # Modbus: beyond this it has nothing, whatever its file says
        self.places: dict[tuple[int, str], dict[int, int]] = {}     # Modbus: what stands there besides, by device id and table
        self.language = language_of(profile)
        self._lock = threading.RLock()
        self._outputs: dict[str, Value] = dict(self.firmware_safe)
        self._inputs: dict[str, str] = {name: _first(channel) for name, channel in profile.inputs.items()}
        self._alive_until: dict[int, float] = {}        # for each module whose timer runs (0: a board that speaks text)
        self._silent_until = float("-inf")
        self._hung = False
        self._unplugged_until = float("-inf")
        self._streams: list[SimStream] = []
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
        self._print(self.clock())
        if str(value) in channel.faults:
            self._inputs[name] = channel.faults[str(value)]
        elif str(value) == "nan" and (channel.modbus is None or channel.modbus.type == "float32"):
            self._inputs[name] = "nan"
        else:
            self._inputs[name] = channel.wire(channel.wanted(value))

    def restart(self, silent: float = _RESTART_S) -> None:
        with self._lock:
            self._print(self.clock())
            self._hung = False
            self._alive_until.clear()
            self._silent_until = self.clock() + silent
            self.all_safe()

    def hang(self) -> None:
        """Its firmware stops for good, its timer included; a `restart` ends that."""
        with self._lock:
            self._look_at_the_pins()
            self._print(self.clock())
            self._hung = True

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
    def change(self, name: str, value: Value, at: float | None = None) -> None:
        value, at = self.stuck.get(name, value), self.clock() if at is None else at
        if self._outputs[name] != value:
            self._print(at)
            self._outputs[name] = value
            self.history.append((at, name, value))

    def all_safe(self, at: float | None = None, module: int | None = None) -> None:
        for name, value in self.firmware_safe.items():
            if module is None or self.language.module(name) == module:
                self.change(name, value, at)

    def sign_of_life(self, seconds: float | None = None, module: int = 0) -> None:
        if self.timer:
            self._alive_until[module] = self.clock() + (self.profile.settings.timeout_s if seconds is None else seconds)

    def go_on(self) -> None:
        """Everything it has done until now."""
        with self._lock:
            self._look_at_the_pins()
            self._print(self.clock())

    def _look_at_the_pins(self) -> None:
        """What has happened to them since the last time: the timer of its firmware, a fault."""
        for name in self.stuck:
            self.change(name, self._outputs[name])
        for module, at in list(self._alive_until.items()) if not self._hung else ():
            if self.clock() >= at:
                del self._alive_until[module]
                self.all_safe(at, module)

    def _print(self, until: float) -> None:
        """What it has said by itself until then, before something changes. Nothing while it hangs or starts."""
        for stream in self._streams:
            while self.prints and stream.prints_at <= until:
                if not (self._hung or self.silent or stream.prints_at < self._silent_until):
                    texts = self.texts()
                    stream.says(b"".join(reply.render(texts).encode("utf-8") + b"\n" for reply in self.prints),
                                stream.prints_at)
                stream.prints_at += self.prints_every

    def texts(self) -> dict[str, str]:
        """What it would say about each channel now."""
        return {**{name: self.profile.outputs[name].wire(value) for name, value in self.outputs.items()}, **self._inputs}

    def take(self, line: str, stream: SimStream, number: int = 0) -> None:
        """A command has been sent to it (over Modbus TCP with a number)."""
        with self._lock:
            self._look_at_the_pins()
            n = len(self.received)
            self.received.append(line)
            if self.before is not None:
                self.before(n, line)
            fault = self.faults.pop(n, None) or self.faults.pop(line, None)
            if fault is not None and fault not in FAULTS:
                raise ValueError(f"a simulated board has no fault {fault!r}: {', '.join(FAULTS)}")
            if fault == "cable":
                stream.broken = True
                raise ExchangeFailed("the connection is gone", kind="lost")
            if fault == "restart":
                self.restart()
            if fault == "hang":
                self._print(self.clock())
                self._hung = True
            module = self.language.asked(line)
            if fault == "lost_command" or self._hung or self.silent or self.clock() < self._silent_until \
                    or module in self.silent_modules:
                return
            if line in self.refuses:
                answer = self.language.refusal(line, self.refuses[line])
            else:
                answer = self.language.do(self, line, really=fault != "ignored", wrong=fault == "wrong_reply")
            if self.profile.keepalive == "any":
                self.sign_of_life(module=module)
            if answer is None or fault == "lost_reply" or self.mute or module in self.mute_modules:
                return
            late = self.profile.settings.reply_timeout_ms / 1000 + self.late_by if fault == "late_reply" else 0.0
            stream.answer(self.language.spoken(answer, number, garbled=fault == "garbled_reply"), self.delay + late)

    def lie(self, names: tuple[str, ...]) -> dict[str, str]:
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
        self.prints_at = board.clock() + board.prints_every

    def _check(self) -> None:
        if self.broken:
            raise ExchangeFailed("the connection is gone", kind="lost")

    def answer(self, data: bytes, delay: float) -> None:
        self._busy_until = max(self._busy_until, self.board.clock()) + delay
        self.says(data, self._busy_until)

    def says(self, data: bytes, at: float) -> None:
        self._coming.append((at, data))
        self._coming.sort(key=lambda each: each[0])

    def write(self, data: bytes) -> None:
        self._check()
        commands, self._partial = self.board.language.split(self._partial + data)
        for command, number in commands:
            self.board.take(command, self, number)

    def read(self, timeout: float) -> bytes:
        self._check()
        clock = self.board.clock
        until = clock() + max(0.0, timeout)
        while True:
            self.board.go_on()
            if self._coming and self._coming[0][0] <= clock():
                there = [data for at, data in self._coming if at <= clock()]
                del self._coming[:len(there)]
                return b"".join(there)
            if clock() >= until:
                return b""
            comes = [at for at, _data in self._coming[:1]] + ([self.prints_at] if self.board.prints else [])
            clock.sleep(min([until, *comes]) - clock())
            self._check()

    def close(self) -> None:
        self.broken = True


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
