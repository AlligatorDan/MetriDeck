"""Any board: a random description file that may use every key there is, and a simulated board that fits it and is as awkward
as a real one. It answers slowly and in pieces, prints one line at a time, its outputs take their time, its clock is a
little wrong, and it may start anew when it is connected. All of that is healthy, and so is a command that its file does not
know (`TRICK`). What goes wrong comes from outside (`HarshBoard.wrong`)."""
from __future__ import annotations

import contextlib
import random
import zlib
from collections.abc import Callable
from typing import Any

from metrideck.auxio.address import exchange_s
from metrideck.auxio.profile import IoProfile, Output, parse_io_profile
from metrideck.auxio.sim import SimBoard, SimStream
from metrideck.auxio.types import Value
from metrideck.errors import ExchangeFailed


TRICK = "TRICK"


# ---- any file --------------------------------------------------------------------------------------------------------
def _some(r: random.Random, chance: float = 0.5, **choices: list) -> dict[str, Any]:
    """Each of these keys, or not."""
    return {key: r.choice(values) for key, values in choices.items() if r.random() < chance}


def _settings(r: random.Random) -> dict[str, Any]:
    given = _some(r, 0.8, timeout_s=[0.5, 1, 2, 5, 20])
    longest = 250 * given.get("timeout_s", 2)
    return {"format": 1, "id": "any", "archetype": "io", **given, **_some(
        r, 0.5, display_name=["Any board"], notes=["What it is for."], baudrate=[1200, 9600, 115200],
        parity=["none", "even", "odd"], stopbits=[1, 2], dtr=[True, False], default_port=[5025], poll_s=[0.05, 0.2, 1, 5, 60],
        reply_timeout_ms=[20, 50, 100, 250, longest], pacing_ms=[1, 20, 100, longest / 8, longest / 4, longest / 2, longest],
        boot_delay_ms=[100, 1000, 3000], stale_s=[0.1, 0.5, 1, 2, 3, 10])}


def _one_output(r: random.Random, *, words: bool, blind: bool) -> dict[str, Any]:
    """What it can be, for text and Modbus."""
    kind = r.choice(["switch", "switch", "words", "number", "number"])
    if kind == "switch":
        data: dict[str, Any] = {"values": {"off": 0, "on": 1}, "safe": r.choice(["off", "off", "on"])}
    elif kind == "words":
        names = ["LOW", "MID", "HIGH"] if words else [3, 40, 500]
        data = {"values": dict(zip(("low", "mid", "high"), names)), "safe": r.choice(["low", "mid", "high"])}
    else:
        low, high = r.choice([(0, 100), (-20, 80), (0, 1), (10, 5000)])
        data = {"min": low, "max": high, "safe": r.choice([low, high, (low + high) / 2]),
                **_some(r, 0.4, unit=["%"], tolerance=[(high - low) / 100])}
    return {**data, **_some(r, 0.3, when=["now", "after_power"], settle_ms=[50, 700, 2000, 4000], faults=[{"broken": 9999}, {"broken": -99}]),
            **({"readback": "none"} if blind else {})}


def _one_input(r: random.Random) -> dict[str, Any]:
    return r.choice([{}, {"unit": "V", "min": 0, "max": 100}, {"values": {"closed": 0, "open": 1}}, {"faults": {"open": 777}}])


def _says(r: random.Random, names: list[str]) -> dict[str, Any]:
    """A line with these channels: in words, by a regular expression, or as JSON."""
    how = r.choice(["reply", "reply", "regex", "json", "bare" if len(names) == 1 else "reply"])
    if how == "bare":
        return {"reply": f"{{{names[0]}}}"}
    if how == "json":
        return {"json": True, "channels": names}
    if how == "regex":
        return {"regex": " ".join(rf"{name.upper()}:(?P<{name}>\S+)" for name in names),
                "example": " ".join(f"{name.upper()}:0" for name in names)}
    return {"reply": " ".join(f"{name.upper()}={{{name}}}" for name in names)}


def _speaks_text(r: random.Random) -> dict[str, Any]:
    settings, how = {**_settings(r), **_some(r, 0.3, eol=["\n", "\r\n", "\r"])}, r.choice(["asked", "printed", "mixed"])
    asked, printed, outputs, inputs = [], [], {}, {}

    def is_said(name: str) -> None:
        says = r.choice(["asked", "printed"]) if how == "mixed" else how
        (asked if says == "asked" else printed).append(name)
    for name in (f"k{n}" for n in range(1, r.choice([0, 1, 2, 3, 4, 6, 9]) + 1)):
        blind = r.random() < 0.15
        outputs[name] = {**_one_output(r, words=True, blind=blind), "send": f"{name.upper()} {{value}}"}
        if "min" in outputs[name] and r.random() < 0.3:
            outputs[name]["send"] = f"{name.upper()} {{value:.1f}}"
        if r.random() < 0.7:
            outputs[name]["reply"] = r.choice(["OK", f"OK {name.upper()}={{{name}}}"])
        if not blind:
            is_said(name)
    for name in (f"t{n}" for n in range(r.choice([0, 1, 2, 5]))):
        inputs[name] = _one_input(r)
        is_said(name)
    reads = []
    for names, sends in (asked, True), (printed, False):
        while names:
            group = [names.pop(0) for _ in range(min(len(names), r.choice([1, 1, 2, 4])))]
            reads.append({**({"send": f"{group[0].upper()}?"} if sends else {}), **_says(r, group)})
    data = {**settings, "connection": r.choice(["serial", "tcp"]), "reads": reads, "outputs": outputs, "inputs": inputs}
    if outputs or r.random() < 0.7:
        data["identify"] = r.choice([{"send": "ID?", "reply": "any"}, {"send": "ID?", "reply": "any version {version}"},
                                     {"send": "ID?", "regex": r"^any-(?P<what>\w+)$", "example": "any-board"}])
    if r.random() < 0.85:
        data["keepalive"] = r.choice([{"send": "ALIVE {timeout_ms}", "reply": "OK"}, {"send": "ALIVE", "reply": "ALIVE OK"},
                                      {"send": "ALIVE {timeout_ms}"}, "any", "any"])
    if r.random() < 0.6:
        data["error"] = r.choice(["ERR {message}", "ERR {message}", "?"])
    if outputs and r.random() < 0.3:
        data["safe"] = r.choice([{"send": "SAFE", "reply": "OK"}, {"send": "SAFE"}])
    if r.random() < 0.4:
        data["actions"] = {"move": {"send": "MOVE {steps:.0f}", "params": {"steps": {"min": -50, "max": 50, "unit": "steps"}},
                                    **_some(r, 0.7, reply=["OK", "MOVED {far}"])}, "beep": {"send": "BEEP", "reply": "OK"}}
    return data


def _speaks_modbus(r: random.Random) -> dict[str, Any]:
    connection = r.choice(["modbus-rtu", "modbus-rtu", "modbus-tcp"])
    settings = {**_settings(r), **_some(r, 0.3, device_id=[1, 17])}
    longest, own = 250 * settings.get("timeout_s", 2), settings.get("device_id", 1)
    if r.random() < 0.6:
        settings["min_poll_ms"] = r.choice([0, 0, 50, 100, longest / 2, longest])
    devices, outputs, inputs, actions = [own, 2, 3, 4, 5][:r.choice([1, 1, 1, 2, 3, 5])], {}, {}, {}
    if len(devices) > 1 and r.random() < 0.15:
        devices = [own, *range(2, 9)]

    def of(device: int) -> dict[str, int]:
        return {} if device == own and r.random() < 0.5 else {"device_id": device}

    def number(free: list[int], table: str) -> dict[str, Any]:
        kind = r.choice(["uint16", "uint16", "int16", "int32", "uint32", "float32"])
        at = free[0]
        free[0] += (2 if kind.endswith("32") else 1) + r.choice([0, 0, 0, 1, 7])
        return {table: at, "type": kind, **_some(r, 0.3, word_order=["big", "little"])}
    for n, device in enumerate(devices, 1):
        coils, registers, read_only, bits = [0], [100], [0], [0]
        for m in range(r.choice([0, 1, 2, 4, 6]) if n > 1 else r.choice([0, 1, 1, 2, 4, 9])):
            what = _one_output(r, words=False, blind=r.random() < 0.15)
            if "on" in what.get("values", ()) and r.random() < 0.8:
                del what["values"]
                what.pop("faults", None)
                what["coil"] = coils[0]
                coils[0] += r.choice([1, 1, 1, 2, 5])
            else:
                what.update(number(registers, "register"))
                if "min" in what and what["max"] - what["min"] < 2 or r.random() < 0.3 and "values" not in what:
                    what.update(scale=0.1 if what["type"] != "float32" else 1, offset=r.choice([0, -30]))
            outputs[f"k{n}{m}"] = {**what, **of(device)}
        for m in range(r.choice([0, 0, 1, 3, 8])):
            table = r.choice(["input_register", "register", "discrete_input", "coil"])
            what = _one_input(r)
            if table in ("coil", "discrete_input"):
                at = coils if table == "coil" else bits
                what = {table: at[0], **({"values": {"closed": 0, "open": 1}} if r.random() < 0.5 else {})}
                at[0] += 1
            else:
                what.update(number(registers if table == "register" else read_only, table))
            inputs[f"t{n}{m}"] = {**what, **of(device)}
        if r.random() < 0.2:
            actions[f"reset{n}"] = {"coil": 900, **_some(r, 0.5, value=[1]), **of(device)}
            actions[f"move{n}"] = {"register": 901, "type": "int16", "params": {"steps": {"min": -5, "max": 50}}, **of(device)}
    data = {**settings, "connection": connection, "outputs": outputs, "inputs": inputs, "actions": actions}
    if r.random() < 0.7:
        data["identify"] = {r.choice(["register", "input_register"]): 990, "value": 7, **_some(r, 0.3, type=["uint32"])}
    if r.random() < 0.8:
        data["keepalive"] = "any"
    return data


def a_file(r: random.Random) -> tuple[IoProfile, int]:
    """One that is accepted, and how many were refused before it."""
    for refused in range(500):
        data = r.choice([_speaks_text, _speaks_modbus])(r)
        with contextlib.suppress(ValueError):
            return parse_io_profile(data, source="test"), refused
    raise AssertionError("hardly any file is accepted")


# ---- any board that fits it ------------------------------------------------------------------------------------------
class HarshStream(SimStream):
    """Bytes come one after the other, a few at a time, as on a serial line, whether somebody reads them or not."""

    def __init__(self, board: HarshBoard) -> None:
        super().__init__(board)
        self._wire: list[tuple[float, bytes]] = []
        self._line, self._free_at = 0, 0.0
        self._whole: list[float] = []               # when the answers that nobody has read yet are there

    def answer(self, data: bytes, delay: float) -> None:
        super().answer(data, delay)
        if self.board.intact or self.board.fits(data):
            self._whole.append(self._busy_until)

    def write(self, data: bytes) -> None:
        self._check()
        if self.board.echoes:
            self._on_the_wire()
            self._free_at = max(self._free_at, self.board.clock())
            self._wire.append((self._free_at, data))
        super().write(data)

    def is_behind(self) -> bool:
        """It is slower than it is asked, and its buffer is full."""
        return sum(at > self.board.clock() for at, _data in self._coming) >= 8

    def catches_up(self) -> None:
        """It is as fast as before, also with what it still has in its buffer."""
        now = self._busy_until = self.board.clock()
        self._coming = [(min(at, now), data) for at, data in self._coming]
        self._whole = [min(at, now) for at in self._whole]

    def _on_the_wire(self) -> None:
        size, now = self.board.piece, self.board.clock()
        while self._coming and self._coming[0][0] <= now:
            at, data = self._coming.pop(0)
            for start in range(0, len(data), size or len(data)):
                self._free_at = max(self._free_at, at) + (self.board.gap if size else 0.0)
                self._wire.append((self._free_at, data[start:start + (size or len(data))]))

    def read(self, timeout: float) -> bytes:
        self._check()
        clock = self.board.clock
        until = clock() + max(0.0, timeout)
        while True:
            self.board.go_on()
            self._on_the_wire()
            there = [data for at, data in self._wire if at <= clock()]
            while self._whole and self._whole[0] <= clock():
                self.board.heard_from(max(self._whole.pop(0), clock()))     # (nobody knows for how long it has been there)
            if there:
                del self._wire[:len(there)]
                return b"".join(there)
            if clock() >= until:
                return b""
            comes = [each[0][0] for each in (self._wire, self._coming) if each] + [self.prints_at] * bool(self.board.prints)
            clock.sleep(max(1e-6, min([until, *comes]) - clock()))
            self._check()


class _KnowsATrick:
    """What the board speaks, and `TRICK`: that moves an output, and is answered with a line of the file in which everything
    is safe."""

    def __init__(self, language: Any, name: str, value: Value, says: Any) -> None:
        self._language, self._name, self._value, self._says = language, name, value, says

    def __getattr__(self, name: str) -> Any:
        return getattr(self._language, name)

    def do(self, board: HarshBoard, command: str, *, really: bool, wrong: bool) -> str | None:
        if command != TRICK:
            return self._language.do(board, command, really=really, wrong=wrong)
        if really:
            board.change(self._name, self._value)
        outputs = board.profile.outputs
        return "OK" if self._says is None else self._says.render(
            {**board.texts(), **{name: out.wire(out.safe) for name, out in outputs.items()}})


class HarshBoard(SimBoard):
    """`wrong(line)` says what goes wrong at a command: one of `FAULTS`, `refused` and a number, or nothing. (`breaks` is
    `cable`, but only for this connection.)"""

    def __init__(self, r: random.Random, profile: IoProfile, clock: Any) -> None:
        super().__init__(profile, clock=clock)
        s = profile.settings
        self.wrong: Callable[[str], str] = lambda line: ""
        self.also: Callable[[str], None] = lambda line: None        # (whoever watches it)
        self.reply_s = s.reply_timeout_ms / 1000
        self.delay = self.own_delay = r.choice([0.0005, 0.002, 0.1 * self.reply_s, 0.4 * self.reply_s])
        if (modules := len(profile.devices)) > 1:                   # (all of them within an eighth of `timeout_s`)
            line = exchange_s(s.baudrate) if profile.connection == "modbus-rtu" else 0.0
            own = s.timeout_s / 8 / modules - max(s.pacing_ms / 1000, line)
            self.delay = self.own_delay = max(0.0005, min(self.delay, own - 0.005))
        self.piece = r.choice([0, 1, 3, 8])                         # bytes at a time (0: all)
        self.gap = min(0.004, 0.001 * self.reply_s * self.piece)
        self.apart = r.random() < 0.5                               # prints one line at a time
        self.prints_every = max(0.02, r.choice([0.1, 0.25, 0.45]) * s.stale_s)
        self.runs = r.uniform(0.96, 1.04)                           # its clock
        self.takes = {name: out.settle_ms / 1000 * r.choice([0.0, 0.5, 0.95]) for name, out in profile.outputs.items()}
        self.noise = b""
        if r.random() < 0.25:                                       # as an Arduino Mega: it starts anew, and says so
            self.restarts_on_connect = r.choice([0.2, 1.0, 1.7])
            self.noise = {"modbus-tcp": b"", "modbus-rtu": b"\xff\x00~"}.get(profile.connection, b"\xffstarting...\r\n")
            if profile.identify is None and self.fits(self.noise):  # (nobody can tell it from an answer: that is what
                self.noise = b""                                    # `boot_delay_ms` is for)
        self.connects_in = r.choice([0.0, 0.0, 0.02, 0.3])
        self.echoes = profile.connection == "modbus-rtu" and int(1e6 * self.runs) % 7 == 0      # (its adapter does)
        self.late_by = min(0.1, 0.1 * s.timeout_s)
        self.intact = True
        self.unanswered = 0                                         # commands it never got, or did not answer in time and whole
        self.reads_as: dict[str, str] = {}                          # what an output says of itself, whatever it does
        self.last_heard_from = 0.0
        self.unheard: set[str] = set()                              # told in vain, and nobody can know: no reply, no reading,
        self._in_vain: set[str] = set()                             # and the board has said something else since
        self._moving: dict[str, tuple[float, Value]] = {}
        self.prints_a_lie: Callable[[], None] | None = None         # in its next line; then this is called
        self._line = 0

    def learns_a_trick(self, r: random.Random) -> tuple[str, Value]:
        """`TRICK` does that from now on."""
        name = r.choice([*self.profile.outputs])
        value = not_safe(r, self.profile.outputs[name])
        lines = [x.reply for x in self.profile.reads if x.reply is not None]
        self.language = _KnowsATrick(self.language, name, value, r.choice(lines) if lines else None)
        return name, value

    def fits(self, garbled: bytes) -> bool:
        """`{k1}` alone fits any line, also a garbled one: then the board has said something, if only nonsense."""
        p = self.profile
        said = [x.reply for x in (*p.reads, *(out.exchange for out in p.outputs.values()), *(a.exchange for a in p.actions.values()))
                if x is not None and x.reply is not None] if not p.connection.startswith("modbus") else []
        return any(reply.match(line.strip()) is not None for line in garbled.decode("utf-8", "replace").splitlines() for reply in said)

    def heard_from(self, at: float) -> None:
        self.last_heard_from = max(self.last_heard_from, at)
        self.unheard |= self._in_vain
        self._in_vain.clear()

    def _has_it_arrived(self, line: str) -> None:
        name = line.split(" ")[0].lower()
        if (out := self.profile.outputs.get(name)) is None or out.readback or out.exchange is None or out.exchange.reply is not None:
            return
        for some in (self.unheard, self._in_vain):
            some.discard(name)
        if out.exchange.render({"value": out.wire(self.wanted(name))}) != line:
            self._in_vain.add(name)

    def catches_up(self) -> None:
        self.delay = self.own_delay
        for stream in self._streams:
            stream.catches_up()

    # ---- outputs that take their time ------------------------------------------------------------------------
    def change(self, name: str, value: Value, at: float | None = None) -> None:
        at, value = self.clock() if at is None else at, self.stuck.get(name, value)
        if not self.takes.get(name) or name in self.stuck:
            self._moving.pop(name, None)
            super().change(name, value, at)
        elif self._moving.get(name, (0, self._outputs[name]))[1] != value:
            self._moving[name] = at + self.takes[name], value
            if self._outputs[name] == value:
                del self._moving[name]

    def nobody_watches_over(self, name: str) -> bool:
        """It is away from its safe value, or on its way there, and no timer runs that would end that."""
        _ = self.outputs
        return self.timer and not self._hung and self.language.module(name) not in self._alive_until

    def wanted(self, name: str) -> Value:
        """What it does, or is about to do."""
        _ = self.outputs
        return self._moving.get(name, (0, self._outputs[name]))[1]

    def _look_at_the_pins(self) -> None:
        """Whatever has happened since the last time, one after the other."""
        while due := [(at, "", name) for name, (at, _value) in self._moving.items() if at <= self.clock()] + \
                [(at, "timer", module) for module, at in self._alive_until.items() if at <= self.clock() and not self._hung]:
            at, timer, which = min(due, key=lambda each: each[:2])
            if timer:
                del self._alive_until[which]
                self.all_safe(at, which)
            else:
                super().change(which, self._moving.pop(which)[1], at)
        super()._look_at_the_pins()

    # ---- the rest --------------------------------------------------------------------------------------------
    def sign_of_life(self, seconds: float | None = None, module: int = 0) -> None:
        super().sign_of_life(self.runs * (self.profile.settings.timeout_s if seconds is None else seconds), module)

    def texts(self) -> dict[str, str]:
        """As it is just now: whoever calls that has looked at the pins."""
        return {**{name: self.profile.outputs[name].wire(value) for name, value in self._outputs.items()}, **self._inputs,
                **self.reads_as}

    def _print(self, until: float) -> None:
        every = self.prints_every / len(self.prints) if self.apart and self.prints else self.prints_every
        for stream in self._streams:
            while stream.prints_at <= until:
                if self.prints and not (self._hung or self.silent or stream.prints_at < self._silent_until):
                    texts = self.texts()
                    lines = [self.prints[stream._line % len(self.prints)]] if self.apart else self.prints
                    stream._line += 1
                    if self.prints_a_lie is not None and (lie := self.lie(tuple(name for reply in lines for name in reply.names))):
                        texts |= lie
                        self.prints_a_lie()
                        self.prints_a_lie = None
                    stream.says(b"".join(reply.render(texts).encode("utf-8") + b"\r\n" for reply in lines), stream.prints_at)
                    if not stream.broken:
                        self.heard_from(stream.prints_at)
                stream.prints_at += every

    def connect(self) -> SimStream:
        self.clock.sleep(self.connects_in)
        with self._lock:
            super().connect()
            stream = self._streams[-1] = HarshStream(self)
            self._in_vain.clear()                                   # (after an interruption it has to be told once more)
            if self.noise and self.restarts_on_connect:
                stream.says(self.noise, self.clock() + 0.5 * self.restarts_on_connect)
            return stream

    def take(self, line: str, stream: SimStream, number: int = 0) -> None:
        self.also(line)
        what, n = self.wrong(line), len(self.received)
        self.refuses.clear()
        device = int(line[:2], 16) if self.profile.connection.startswith("modbus") else 0
        another = bool(device) and device not in self.profile.devices       # (that it answers says nothing about the board)
        self.intact = what != "garbled_reply" and not another
        if what == "breaks":
            self.received.append(line)
            stream.broken = True
            raise ExchangeFailed("the connection is gone", kind="lost")
        if what.startswith("refused"):
            self.refuses[line] = what.split()[1] if self.profile.connection.startswith("modbus") else "not now"
        elif what or isinstance(stream, HarshStream) and stream.is_behind():
            self.faults[n] = what or "lost_command"
        self.unanswered += n in self.faults or self.clock() < self._silent_until \
            or another and not any(device == there for there, _table in self.places)
        super().take(line, stream, number)
        self._has_it_arrived(line)


def part_of(r: random.Random, percent: int) -> Callable[[str], bool]:
    """Some lines, always the same."""
    salt = r.randrange(10_000)
    return lambda line: zlib.crc32(f"{salt}{line}".encode()) % 100 < percent


def not_safe(r: random.Random, out: Output) -> Value:
    """Some value of this output that is not its safe one."""
    if out.values is not None:
        return r.choice([name for name in out.values if name != out.safe])
    assert out.min is not None and out.max is not None
    while True:
        value = out.wanted(r.choice([out.min, out.max, round(r.uniform(out.min, out.max), 1)]))
        if not out.same(value, out.safe):
            return value
