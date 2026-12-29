"""A Modbus module, over a serial line (RTU) or the network (TCP). The whole transaction is done here: which function,
number or checksum, the pause between messages, waiting, matching the reply to its question, and what a refusal means.

A read that failed is asked once more (if there are several modules on the cable, by whoever wants it: the others come
first). A write never is. If channels that are read together are refused together, they are read in smaller parts from
then on: one bad address takes no other with it.

Messages over TCP have a number. On a serial line they have none, and "coil 0 is on" looks just like "coil 8 is on". A
module works through its questions in order, so after a missing reply no other question of that kind is asked before the
late reply has come, or something later has been answered, or twice `reply_timeout_ms` has passed. That does not do for a
module that is slower still. So an answer that may just as well be the late one to another question is in doubt (`doubtful`):
nothing in it counts, and whoever has asked asks again. And what an output reads counts only if it cannot be from before the
last command to it, however long that takes. Used from one thread; only `give_up()` may come from another."""
from __future__ import annotations

import contextlib
import time
from collections import deque
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ..errors import ExchangeFailed, InstrumentMismatch, Interrupted
from .address import BITS, MOST_AT_ONCE, TABLES, Address, Identity, Table, as_in_a_manual, frame_gap_s
from .contact import steady, time_to_ask
from .profile import IoProfile
from .stream import Stream
from .types import Module, Reading, Value, shown

_ASK_EVERY_S = 1.0
_QUIET_S = 0.05                 # nothing for so long is the end of a message, whatever it was
_LONGEST = 512                  # bytes; no message has more than 260
_LONG_AGO = 1000                # messages; what was sent before so many others is not answered any more
_SLOWEST = 10                   # reply times; it is not waited for longer than that
_OTHERS_KEPT = 20               # messages that came instead of the answer, the last ones: to say what they were
_LATE = 100                     # an answer to one of so many questions before this one is just late
IN_DOUBT = "that may be the late answer to an earlier question"
_READ = {"coil": 1, "discrete_input": 2, "register": 3, "input_register": 4}
_WRITE_COIL, _WRITE_REGISTER, _WRITE_REGISTERS = 5, 6, 16
_MOST_AT_ONCE = {_READ[table]: most for table, most in MOST_AT_ONCE.items()}
_FUNCTIONS = (*_MOST_AT_ONCE, _WRITE_COIL, _WRITE_REGISTER, _WRITE_REGISTERS)
_ABOUT_THE_ADDRESS = (2, 3, 4, 5, 8)    # refusals that another part of the same block may not get
_BY_THE_GATEWAY = (10, 11)              # and those that do not come from the module
# What the module says when it refuses, and what that means for us: `refused` was not done; after `garbled` nobody knows
# (if it was a command; a question is answered with that); with `no reply` it was a gateway that spoke, and not the module.
_REFUSALS = {
    1: ("the module does not know this function (illegal function)", "refused"),
    2: ("the module has no {place} (illegal data address)", "refused"),
    3: ("the module does not take this value (illegal data value)", "refused"),
    4: ("the module failed while it was doing it (server device failure)", "garbled"),
    5: ("the module has begun and needs more time (acknowledge)", "garbled"),
    6: ("the module is busy (server device busy)", "refused"),
    8: ("the module has an error in its memory (memory parity error)", "refused"),
    10: ("the gateway has no way to the module (gateway path unavailable)", "no reply"),
    11: ("the module behind the gateway does not answer (gateway target device failed to respond)", "no reply"),
}


# ---- messages ------------------------------------------------------------------------------------------------
def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = crc >> 1 ^ (0xA001 if crc & 1 else 0)
    return crc


def _two(number: int) -> bytes:
    return number.to_bytes(2, "big")


def rtu(device: int, pdu: bytes) -> bytes:
    message = bytes([device]) + pdu
    return message + crc16(message).to_bytes(2, "little")


def read_coils(address: int, count: int) -> bytes:
    return _read("coil", address, count)


def read_registers(address: int, count: int) -> bytes:
    return _read("register", address, count)


def _read(table: str, address: int, count: int) -> bytes:
    return bytes([_READ[table]]) + _two(address) + _two(count)


def write_coil(address: int, on: bool) -> bytes:
    return bytes([_WRITE_COIL]) + _two(address) + (b"\xff\0" if on else b"\0\0")


def write_register(address: int, word: int) -> bytes:
    return bytes([_WRITE_REGISTER]) + _two(address) + _two(word)


def write_registers(address: int, words: list[int]) -> bytes:
    return bytes([_WRITE_REGISTERS]) + _two(address) + _two(len(words)) + bytes([2 * len(words)]) + b"".join(map(_two, words))


def encode(value: float, address: Address) -> list[int]:
    return address.pack(address.raw(value))


def decode(words: list[int], address: Address) -> float:
    return address.value(address.unpack(words))


def _hex(data: bytes) -> str:
    return data.hex(" ").upper()


@dataclass(frozen=True)
class _Message:
    raw: bytes
    device: int = 0
    pdu: bytes = b""            # empty: something that is no message
    number: int = 0             # TCP


def _rtu_message(buffer: bytearray, devices: Collection[int], *, quiet: bool = False) -> _Message | None:
    """The first complete message with a right checksum, and what stood before it (a stray byte) taken out too. A part of a
    message can look like a shorter one: while a message of `devices` may still be coming, nothing in it counts. If the line
    is `quiet`, it was none."""
    for start in range(len(buffer) - 1):
        device, function = buffer[start], buffer[start + 1]
        if not 1 <= device <= 247 or function & 0x7F not in _FUNCTIONS:
            continue
        if function in _MOST_AT_ONCE:
            length = 5 + buffer[start + 2] if len(buffer) > start + 2 else 5
        else:
            length = 5 if function & 0x80 else 8
        raw = bytes(buffer[start:start + length])
        if _is_right(raw) and len(raw) == length:
            del buffer[:start + length]
            return _Message(raw, device, raw[1:-2])
        if len(raw) < length and device in devices and not quiet:
            return None
    return None


def _is_right(raw: bytes) -> bool:
    return len(raw) >= 5 and crc16(raw[:-2]) == int.from_bytes(raw[-2:], "little")


def _tcp_message(buffer: bytearray) -> _Message | None:
    if len(buffer) < 6:
        return None
    length = int.from_bytes(buffer[4:6], "big")
    if buffer[2:4] != b"\0\0" or not 2 <= length <= 254:         # (2: too short for an answer, but it is clear where it ends)
        raise ExchangeFailed("what answers there speaks no Modbus TCP", kind="lost", received=_hex(bytes(buffer[:40])))
    if len(buffer) < 6 + length:
        return None
    raw = bytes(buffer[:6 + length])
    del buffer[:6 + length]
    return _Message(raw, raw[6], raw[7:], int.from_bytes(raw[:2], "big"))


# ---- what is read together -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Block:
    table: str
    device: int
    start: int
    end: int
    names: tuple[str, ...]


def _device(profile: IoProfile, at: Address) -> int:
    return at.device_id or profile.settings.device_id


def _modules(profile: IoProfile) -> dict[int, Module]:
    return {device: Module(device, len(profile.devices) > 1) for device in profile.devices}


def _fits(said: bytes, sent: bytes) -> bool:
    """It can be the answer to that. (A refusal does not say to what.)"""
    if said[0] & 0x80:
        return said[0] & 0x7F == sent[0]
    count = int.from_bytes(sent[3:5], "big")
    return said[:5] == sent[:5] if sent[0] not in _MOST_AT_ONCE else \
        said[0] == sent[0] and said[1] == ((count + 7) // 8 if sent[0] < 3 else 2 * count)


def _is_whole(pdu: bytes) -> bool:
    """An answer that has the length it says, or that all of its kind have."""
    if not pdu or pdu[0] & 0x80:
        return len(pdu) == 2
    return len(pdu) == (2 + pdu[1] if pdu[0] in _MOST_AT_ONCE and len(pdu) > 1 else 5)


def _blocks(profile: IoProfile) -> list[_Block]:
    """Channels without a gap between them are read in one message. If there are several modules, one with nothing to read
    gets a block without a channel: only so can it be asked whether it is there."""
    channels = [out for out in profile.outputs.values() if out.readback] + list(profile.inputs.values())
    placed = [(at, _device(profile, at), c.name) for c in channels if (at := c.modbus) is not None]
    blocks: list[_Block] = []
    for at, device, name in sorted(placed, key=lambda p: (TABLES.index(p[0].table), p[1], p[0].address)):
        last = blocks[-1] if blocks else None
        if last is not None and (last.table, last.device) == (at.table, device) and at.address <= last.end \
                and max(at.end, last.end) - last.start <= _MOST_AT_ONCE[_READ[at.table]]:
            blocks[-1] = replace(last, end=max(at.end, last.end), names=(*last.names, name))
        else:
            blocks.append(_Block(at.table, device, at.address, at.end, (name,)))
    modules = _modules(profile)
    for device in modules if len(modules) > 1 else ():
        if all(block.device != device for block in blocks):
            at = _some_place(profile, device)
            blocks.append(_Block(at.table, device, at.address, at.end, ()))
    return blocks


def _place(block: _Block) -> str:
    several = block.end - block.start > 1
    return block.table.replace("_", " ") + (f"s {block.start} to {block.end - 1}" if several else f" {block.start}")


def _some_place(profile: IoProfile, device: int) -> Address:
    """An address that this module has, by its file."""
    identify = [profile.identify] if isinstance(profile.identify, Identity) else []
    places = [i.at for i in identify] + [c.modbus for c in (*profile.outputs.values(), *profile.actions.values())]
    return next(at for at in places if at is not None and _device(profile, at) == device)


@dataclass
class _Sent:
    pdu: bytes
    channel: str                                # what a command sets
    at: float
    is_given_up: bool = False                   # thought to be lost: the next question does not wait for it
    is_over: bool = False                       # and lost for certain: nothing that comes now is the answer to it


@dataclass
class _Owed:
    """What one module on a serial line has been asked and told, and has not answered yet, the oldest first. It works through
    that in order. Once it has said nothing at all `until` then, everything is given up, and it is asked again. But only an
    answer to something later proves that something was lost: so however slow a module is, what an output was before a command
    is never taken for what it is now. Each unanswered read stays ambiguous for ten reply times from transmission or the
    last reply from that module, whichever is later, so a module draining a backlog keeps earlier reads in doubt.

    `takes`: so long for the last answer, or the reply time if that is longer. `done`: the last command to each channel that
    has been answered; the same once more changes nothing."""

    takes: float
    heard_at: float = 0.0
    until: float = 0.0
    done: dict[str, bytes] = field(default_factory=dict)
    sent: deque[_Sent] = field(default_factory=lambda: deque(maxlen=_LONG_AGO))

    @property
    def expected(self) -> list[_Sent]:
        return [sent for sent in self.sent if not sent.is_given_up]

    def give_up(self) -> None:
        for sent in self.sent:
            sent.is_given_up = True


# ---- the link ------------------------------------------------------------------------------------------------
class ModbusLink:
    printed: tuple[str, ...] = ()

    def __init__(self, profile: IoProfile, connect: Callable[[], Stream], *, clock: Callable[[], float] = steady,
                 sleep: Callable[[float], None] = time.sleep, framing: Literal["rtu", "tcp"] | None = None) -> None:
        self.profile = profile
        self._connect, self._clock, self._sleep = connect, clock, sleep
        self._numbered = (framing or profile.connection.removeprefix("modbus-")) == "tcp"
        self._blocks = _blocks(profile)
        self._modules = _modules(profile)
        self.modules = tuple(self._modules.values())
        self.sent_at = float("-inf")
        self.trace: Callable[[str, str], None] | None = None
        self.about = ""
        self.doubtful = False
        self.cancel_read: Callable[[], bool] | None = None  # a bare terminal handing back its port
        self.hurry: Callable[[], bool] = lambda: False
        self.may_repeat: Callable[[], bool] = lambda: True
        self.missed: Callable[[ExchangeFailed], None] = lambda exc: None
        self.is_there: Callable[[], None] = lambda: None
        self._timeout = profile.settings.reply_timeout_ms / 1000
        self._gap = 0.0 if self._numbered else frame_gap_s(profile.settings.baudrate)
        self._stream: Stream | None = None
        self._buffer = bytearray()
        self._number = 0
        self._free_at = self._next_at = 0.0     # the line is, after the last byte; `pacing_ms` is over
        self._refusal = 0                       # the number of the last one
        self._unclear = False                   # a reply is missing: wait until the line is quiet
        self._echo = b""                        # what an adapter that sends back all it is told will say next
        self._echoes = False                    # it is one
        self._half = b""                        # TCP: a part of a late reply, the rest of which is still to come
        self._owed = {device: _Owed(self._timeout) for device in self._modules}
        self._set_since: set[str] = set()       # what was read last may be from before a command to these
        self._written_at = float("-inf")        # when something was written by hand, which may have changed any output
        self._given_up = False

    # ---- connecting ------------------------------------------------------------------------------------------
    def goes_on(self, before: Any, *, after_a_rest: bool) -> None:
        """Also with what is known of the channels that cannot be read together."""
        for device, module in before._modules.items():
            self.module_at(device).goes_on(module, after_a_rest=after_a_rest)
            self._owed[device].sent = before._owed[device].sent     # (given up with the first question: nothing has come yet)
        self._next_at, self._written_at = before._next_at, before._written_at
        if not after_a_rest:
            self._blocks = before._blocks

    def open(self, patience: Callable[[], float] = lambda: float("inf")) -> None:
        """Connect, and wait until the module has said who it is, or, if its file has no `identify`, anything at all."""
        self.close()
        self._stream = self._connect()
        self._unclear, before = True, {module: module.reached for module in self.modules}
        try:
            if self.profile.settings.boot_delay_ms:
                self._sleep(self.profile.settings.boot_delay_ms / 1000)
            within = time_to_ask(patience)
            end = self._clock() + within
            self._wait_for_it(within)
            while self._clock() < min(end, max((o.until for o in self._owed.values() if o.expected), default=0.0)):
                self._check_given_up()              # (it has been asked more than once: here that costs no contact)
                if (message := self._message(self._clock() + _QUIET_S)) is not None:
                    self._nobodys(message)
            for module, reached in before.items():      # (that it says who it is does not count: see `Contact`)
                module.reached = self._clock() if reached is None else reached
        except BaseException:
            self.close()
            raise

    def only_connect(self) -> None:
        """Without a question: the first one is up to whoever uses it."""
        self.close()
        self._stream, self._unclear = self._connect(), True

    def _wait_for_it(self, within: float) -> None:
        identify, first_of_each = self.profile.identify, {block.device: block for block in reversed(self._blocks)}
        asked = [_device(self.profile, identify.at)] if isinstance(identify, Identity) else [*first_of_each][::-1]
        end, tries, other, why, sent = self._clock() + within, 0, "", "", ""
        while self._clock() < end:
            self._check_given_up()
            again_at, whom = min(self._clock() + _ASK_EVERY_S, end), asked[tries % len(asked)]
            if self._modules[whom].free_at >= end:
                why = why or "it is not to be asked anything yet"
                break
            try:
                if identify is None:
                    self._read_block(first_of_each[whom], "connect")
                    return
                other = self._who("connect")
                if not other:
                    return
            except ExchangeFailed as exc:
                if exc.kind == "lost":
                    raise
                if exc.kind == "refused":
                    if identify is None:
                        return                          # it is there, and says so
                    other = exc.why
                why, sent = exc.why, exc.sent
            tries += 1
            self._sleep(max(0.0, again_at - self._clock()))
        if other:
            raise InstrumentMismatch(f"another module answers here, or this one has not started within {within:.2g} s: "
                                     f"{other} ({self.profile.display_name})")
        s = self.profile.settings
        line = "" if self._numbered else f", {s.baudrate} baud, parity {s.parity}, stopbits {s.stopbits}"
        raise ExchangeFailed(f"the module does not answer within {within:.2g} s (device id "
                             f"{', '.join(map(str, asked))}{line}): {why}",
                             kind="lost", wanted="connect", sent=sent)

    def _who(self, wanted: str) -> str:
        """Empty if it is the module of the file, else what it says instead."""
        identify = self.profile.identify
        assert isinstance(identify, Identity)
        at = identify.at
        stands = at.unpack(self._read(_Block(at.table, _device(self.profile, at), at.address, at.end, ()), wanted))
        if self.doubtful:
            raise ExchangeFailed(IN_DOUBT, kind="garbled", wanted=wanted)       # it says nothing about who is there
        return "" if stands == identify.value else f"{at} reads {stands:.10g}, not {identify.value:.10g}"

    def give_up(self) -> None:
        """Stop waiting for a module that is just being opened (from another thread)."""
        self._given_up = True

    def _check_given_up(self) -> None:
        if self._given_up:
            raise ExchangeFailed("closed while it was being connected", kind="lost")

    def close(self) -> None:
        stream, self._stream = self._stream, None
        self._buffer.clear()
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()

    # ---- exchanges -------------------------------------------------------------------------------------------
    @property
    def polls(self) -> tuple[tuple[str, ...], ...]:
        return tuple(block.names for block in self._blocks)

    @property
    def is_behind(self) -> bool:
        return any(sent.pdu[0] not in _MOST_AT_ONCE for device, owed in self._owed.items() if not self._modules[device].misses
                   for sent in owed.sent)

    def module(self, name: str) -> Module:
        channel = self.profile.actions.get(name) or self.profile.channel(name)
        assert channel.modbus is not None
        return self._modules[_device(self.profile, channel.modbus)]

    def module_of(self, index: int) -> Module:
        return self._modules[self._blocks[index].device]

    def module_at(self, device: int) -> Module:
        """Also one that the file does not know. That is not one of `modules`: whether it answers says nothing about them."""
        if device not in self._modules:
            self._modules[device], self._owed[device] = Module(device, True), _Owed(self._timeout)
        return self._modules[device]

    def poll(self, index: int) -> dict[str, Reading]:
        """One of `polls`: what each of its channels says. If they are refused together, there are two `polls` in its place
        from now on, and nothing has been read yet: before the next question it may be somebody else's turn."""
        block = self._blocks[index]
        try:
            return self._read_block(block, "" if block.names else "are you there")
        except ExchangeFailed as exc:
            if exc.kind == "refused" and not block.names:
                return {}                       # it is there, and that was the question
            if exc.kind != "refused" or self._refusal not in _ABOUT_THE_ADDRESS or len(block.names) == 1:
                raise
            self.missed(exc)
            self._blocks[index:index + 1] = self._halves(block)
            return {}

    def _halves(self, block: _Block) -> list[_Block]:
        half, parts = len(block.names) // 2, []
        for names in (block.names[:half], block.names[half:]):
            at = [a for name in names if (a := self.profile.channel(name).modbus) is not None]
            parts.append(replace(block, start=min(a.address for a in at), end=max(a.end for a in at), names=names))
        return parts

    def _read_block(self, block: _Block, wanted: str = "") -> dict[str, Reading]:
        words, now, readings = self._read(block, wanted or f"read {', '.join(block.names)}"), self._clock(), {}
        for name in block.names:
            channel = self.profile.channel(name)
            at = channel.modbus
            assert at is not None
            readings[name] = replace(channel.heard(at.word(words[at.address - block.start:at.end - block.start])), at=now)
        return {name: reading for name, reading in readings.items() if name not in self._set_since}

    def set(self, output: str, value: Value, last_moment: Callable[[], None] | None = None) -> None:
        out = self.profile.outputs[output]
        assert out.modbus is not None
        self._write(out.modbus, out.wire(value), output, f"{output} = {shown(value)}", last_moment)

    def make_safe(self) -> bool:
        return False                            # there is no one message for that

    def run(self, action: str, params: dict[str, Value],
            last_moment: Callable[[], None] | None = None) -> dict[str, str]:
        a = self.profile.actions[action]
        assert a.modbus is not None
        self._write(a.modbus, next(iter(a.wire(params).values()), a.value), action, action, last_moment)
        return {}

    def read_raw(self, device: int, table: Table, address: int, count: int) -> list[int]:
        """What stands there, asked only once."""
        self.module_at(device)
        block = _Block(table, device, address, address + count, ())
        return self._read_once(block, f"read {_place(block)} of device {device}")

    def write_raw(self, device: int, table: Table, address: int, words: list[int], last_moment: Callable[[], None]) -> None:
        """One coil, or one or two registers. Nobody knows what that does, so from then on no answer to an earlier question
        says how an output is, and no command is the same once more."""
        self.module_at(device)
        place = _place(_Block(table, device, address, address + len(words), ()))

        def from_now_on() -> None:
            last_moment()
            self._written_at = self._clock()
            for owed in self._owed.values():
                owed.done.clear()
        self._command(device, table, address, words, place, "",
                      f"write {', '.join(map(str, words))} to {place} of device {device}", from_now_on)

    def get_in_step(self) -> None:
        pass                                    # (each answer is matched with its question)

    def keepalive(self, timeout_ms: int) -> None:
        pass                                    # any message is one

    def ask_who(self) -> None:
        if other := self._who("who are you"):
            raise ExchangeFailed(other, kind="garbled", wanted="who are you")

    def listen(self, timeout: float) -> dict[str, Reading]:
        self._sleep(timeout)                    # a module says nothing by itself
        return {}

    def _read(self, block: _Block, wanted: str) -> list[int]:
        """The bits or registers of a block, asked twice if need be."""
        if len(self.modules) == 1:
            try:
                return self._read_once(block, wanted)
            except ExchangeFailed as exc:
                if exc.kind not in ("no reply", "garbled") or not self.may_repeat():
                    raise
                self.missed(exc)
        return self._read_once(block, wanted)

    def _read_once(self, block: _Block, wanted: str) -> list[int]:
        count = block.end - block.start
        bits = block.table in BITS
        size = (count + 7) // 8 if bits else 2 * count
        question = bytes([_READ[block.table]]) + _two(block.start) + _two(count)
        data = self._ask(block.device, question, bytes([size]), 2 + size, _place(block) + as_in_a_manual(block.table, block.start),
                         "", wanted)[2:]
        if bits:
            return [data[n // 8] >> n % 8 & 1 for n in range(count)]
        return [int.from_bytes(data[n:n + 2], "big") for n in range(0, size, 2)]

    def _write(self, at: Address, word: str, channel: str, wanted: str, last_moment: Callable[[], None] | None) -> None:
        self._command(_device(self.profile, at), at.table, at.address, at.pack(float(word)), str(at), channel, wanted, last_moment)

    def _command(self, device: int, table: str, address: int, words: list[int], place: str, channel: str, wanted: str,
                 last_moment: Callable[[], None] | None) -> None:
        if table == "coil":
            command = write_coil(address, bool(words[0]))
        else:
            command = write_register(address, words[0]) if len(words) == 1 else write_registers(address, words)
        self._ask(device, command, command[1:5], 5, place + as_in_a_manual(table, address), channel, wanted, last_moment)

    # ---- one question and its answer -------------------------------------------------------------------------
    def _ask(self, device: int, pdu: bytes, begins: bytes, length: int, place: str, channel: str, wanted: str,
             last_moment: Callable[[], None] | None = None) -> bytes:
        """`begins` and `length`: what the reply looks like after its function code, and how long it is with it."""
        self._number = self._number % 0xFFFF + 1
        raw = _two(self._number) + b"\0\0" + _two(len(pdu) + 1) + bytes([device]) + pdu if self._numbered else rtu(device, pdu)
        self.doubtful = False
        try:
            if self._stream is None:
                raise ExchangeFailed("not connected", kind="lost")
            module, self.about = self._modules[device], ""      # (what comes before the question is no answer to it)
            self._get_clear(device, pdu)
            while (until := max(self._next_at, module.free_at)) > self._clock():
                self._check_hurry()
                if (message := self._message(min(until, self._clock() + _QUIET_S))) is not None:
                    self._nobodys(message)
            if (left := self._free_at - self._clock()) > 0:
                self._sleep(left)
            if last_moment is not None:
                last_moment()
            self.about = wanted
            self._note(">", raw)
            try:
                self._stream.write(raw)
            finally:                            # (if that failed, it may have been sent all the same)
                sent_at = self._clock()
                if module in self.modules:
                    self.sent_at = sent_at
                module.sent(sent_at, sent_at + self.profile.settings.min_poll_ms / 1000)
            self._echo = raw if not self._numbered and (self._echoes or pdu[0] in _MOST_AT_ONCE) else b""
            self._next_at, self._free_at = sent_at + self.profile.settings.pacing_ms / 1000, sent_at + self._gap
            owed = self._owed[device]
            if not self._numbered:
                for sent in owed.sent:
                    sent.is_over |= sent_at >= max(sent.at, owed.heard_at) + _SLOWEST * self._timeout
            # also a command that is not waited for any more: its refusal can still come, and would look like this one's
            other_owed = any(sent.pdu[0] == pdu[0] and not sent.is_over for sent in owed.sent)
            if not self._numbered:
                owed.sent.append(_Sent(pdu, channel, sent_at))
                owed.until = max(owed.until, sent_at + owed.takes + self._timeout)
            reply = self._reply(device, pdu, begins, length, sent_at)
            if reply[0] & 0x80 and reply[1] in _BY_THE_GATEWAY:
                module.missed(self._clock())
            else:
                module.answered(sent_at)
                self._has_said_something(module)
            if reply[0] & 0x80:
                self._refusal = reply[1]
                why, kind = _REFUSALS.get(reply[1], (f"the module refused with the number {reply[1]}", "refused"))
                why = why.format(place=place)
                if self.doubtful:
                    why, kind = f"{why}; {IN_DOUBT}", "garbled"
                elif pdu[0] in _MOST_AT_ONCE:
                    kind = "refused" if kind == "garbled" else kind
                elif other_owed and kind == "refused":          # (it does not say what it refuses)
                    why, kind = f"{why}; that may be the late answer to an earlier command", "garbled"
                raise ExchangeFailed(why, kind=kind, received=_hex(self._last))
            return reply
        except ExchangeFailed as exc:
            if exc.kind == "lost":
                self.close()
            raise ExchangeFailed(exc.why, kind=exc.kind, received=exc.received, channel=channel, wanted=wanted,
                                 sent=_hex(raw)) from exc

    def _reply(self, device: int, pdu: bytes, begins: bytes, length: int, sent_at: float) -> bytes:
        until, others = sent_at + self._timeout, deque(maxlen=_OTHERS_KEPT)
        misnumbered, doubtful, damaged = b"", False, False
        while (message := self._message(until)) is not None:
            said, mine = message.pdu, message.number == self._number if self._numbered else message.device == device
            refused = len(said) == 2 and said[0] == pdu[0] | 0x80
            if mine and (refused or len(said) == length and said[0] == pdu[0] and said[1:].startswith(begins)):
                doubtful = True                 # (if there is one more, that is the one)
                if not refused and self._may_be_an_earlier_one(device, pdu):
                    self._nobodys(message)
                else:
                    self.doubtful = self._may_be_about_something_else(device, pdu, said)
                    self._has_come(device, said)
                    self._note("<", message.raw)
                    self._last = message.raw
                    return said
            else:
                self._nobodys(message)
            if not self._numbered and not said and message.raw[:2] in (bytes([device, pdu[0]]), bytes([device, pdu[0] | 0x80])):
                damaged = True                  # (it cannot be told to which of them)
                self._has_come(device, bytes([pdu[0] | 0x80]))
            if mine or not self._numbered:
                others.append(message)
            elif not self._is_late(message.number):
                misnumbered = message.raw
            if self._clock() >= until:
                break
        if not doubtful:
            self._modules[device].missed(self._clock())
        if self._numbered and self._buffer:             # (if the rest never comes, what does is not to be told from it)
            half, self._half = self._half, bytes(self._buffer)
            raise ExchangeFailed(f"only a part of a reply within {self._timeout:g} s",
                                 kind="lost" if half and self._half.startswith(half) else "no reply",
                                 received=_hex(self._half[:40]))
        self._unclear = not self._numbered
        received = _hex(b"".join(m.raw for m in others)[:80])
        hint = "" if all(m.pdu for m in others) else " (noise on the line, or a wrong baudrate or parity?)"
        if damaged:
            raise ExchangeFailed(f"no reply with a right checksum within {self._timeout:g} s{hint}", kind="no reply",
                                 received=received)
        if doubtful:
            raise ExchangeFailed(f"only one reply within {self._timeout:g} s, and that may be the late answer to an earlier "
                                 "command", kind="garbled", received=received)
        if others:
            raise ExchangeFailed(f"no reply that fits within {self._timeout:g} s, only {received}{hint}", kind="garbled",
                                 received=received)
        if misnumbered:
            raise ExchangeFailed(f"no reply within {self._timeout:g} s, only an answer with another message number than the "
                                 "question", kind="no reply", received=_hex(misnumbered))
        raise ExchangeFailed(f"no reply within {self._timeout:g} s", kind="no reply")

    def _is_late(self, number: int) -> bool:
        """The number of an earlier question. (None has the number 0.)"""
        return bool(number) and 0 < self._number - number < _LATE

    # ---- which answer belongs to which question (RTU) -----------------------------------------------------------
    def _has_come(self, device: int, said: bytes) -> None:
        """An answer: that to the oldest question it fits. What was asked before that one was lost. The others may still come,
        one after the other, and each may take as long as this one."""
        owed, now = self._owed[device], self._clock()
        fits = [sent for sent in owed.sent if _fits(said, sent.pdu)]
        if fits:
            expected = next((sent for sent in fits if not sent.is_given_up), None)
            while (lost := owed.sent.popleft()) is not fits[0]:
                if lost.pdu != owed.done.get(lost.channel):
                    owed.done.pop(lost.channel, None)           # (it may have been done; only its answer was lost, then)
            if fits[0].pdu[0] not in _MOST_AT_ONCE and not said[0] & 0x80 and fits[0].at > self._written_at:
                owed.done[fits[0].channel] = fits[0].pdu
            self._set_since = {sent.channel for sent in owed.sent if sent.pdu[0] not in _MOST_AT_ONCE
                               and sent.pdu != owed.done.get(sent.channel)} if fits[0].at > self._written_at \
                else set(self.profile.outputs)
            longest = _SLOWEST * self._timeout
            owed.takes = max(self._timeout, min(now - max(owed.heard_at, (expected or fits[0]).at), longest))
            its = next((sent for sent in fits if not sent.is_over), fits[0])        # (whose answer it is, at the latest)
            for sent in owed.sent:              # (if those given up were lost, it was the answer to the one expected)
                sent.is_given_up |= expected is not None and sent.at <= expected.at
                sent.is_over |= sent.at <= its.at
        owed.heard_at, owed.until = now, max(owed.until, now + owed.takes + self._timeout)

    def _may_be_an_earlier_one(self, device: int, pdu: bytes) -> bool:
        """The answer to this command, by its looks. But the one to an earlier command looks the same, and something else
        was written there with it, or since. (With several registers, the answer does not say what is in them now.)"""
        commands = [sent.pdu for sent in self._owed[device].sent if sent.pdu[0] == pdu[0] not in _MOST_AT_ONCE][:-1]
        same = next((n for n, command in enumerate(commands) if command[:5] == pdu[:5]), len(commands))
        return any(command != pdu and command[:3] == pdu[:3] for command in commands[same:])

    def _may_be_about_something_else(self, device: int, pdu: bytes, said: bytes) -> bool:
        """The answer to this question, by its looks. But another one, which looks the same, has not been answered yet."""
        return pdu[0] in _MOST_AT_ONCE and any(
            sent.pdu != pdu and not sent.is_over and _fits(said, sent.pdu) for sent in self._owed[device].sent)

    def _not_before(self, device: int, question: bytes) -> float:
        """Until then an answer may come that would be taken for the one to this question, and belongs to another one, or to
        the same from before a command. (A command never waits.)"""
        owed, written, questions = self._owed[device], False, 0
        if self._clock() >= owed.until:
            owed.give_up()
        if question[0] not in _MOST_AT_ONCE:
            return 0.0
        for before in [sent.pdu for sent in reversed(owed.expected)]:
            if before[0] not in _MOST_AT_ONCE:
                written = True
            elif questions or before[0] == question[0] and (written or before != question):
                return owed.until
            else:
                questions = 1
        return 0.0

    def _nobodys(self, message: _Message) -> None:
        self._note("?", message.raw)
        if message.device in self._modules and _is_whole(message.pdu) and (not self._numbered or self._is_late(message.number)):
            self._has_said_something(self._modules[message.device])
            self._has_come(message.device, message.pdu)

    def _has_said_something(self, module: Module) -> None:
        if module in self.modules:              # (that another one on this cable is there says nothing about these)
            self.is_there()

    def _get_clear(self, device: int, pdu: bytes) -> None:
        """What comes from now on belongs to the next question."""
        begun = self._clock()
        quiet = _QUIET_S if self._unclear and not self._numbered else self._free_at - begun
        while (message := self._message(self._clock() + max(0.0, quiet))) is not None:
            self._nobodys(message)
            if self._clock() - begun >= 5 * _QUIET_S:
                break
        self._unclear = False
        while (until := self._not_before(device, pdu)) > self._clock():
            self._check_hurry()
            if (message := self._message(min(until, self._clock() + _QUIET_S))) is not None:
                self._nobodys(message)
        if (left := self._free_at - self._clock()) > 0:
            self._sleep(left)

    def _check_hurry(self) -> None:
        if self.hurry():
            raise Interrupted(f"{self.profile.display_name}: cut short, something more urgent came first")

    # ---- bytes -----------------------------------------------------------------------------------------------
    def _message(self, until: float) -> _Message | None:
        """The next message, or None if none has begun by then. On a serial line, silence ends what is none."""
        assert self._stream is not None
        while True:
            if self._echo and (at := self._buffer.find(self._echo)) >= 0:       # (the reply to a command looks the same)
                self._note("?", self._echo)
                del self._buffer[at:at + len(self._echo)]
                self._echoes, self._echo = True, b""
            message = _tcp_message(self._buffer) if self._numbered else _rtu_message(self._buffer, self._modules)
            if message is not None:
                return message
            begun = bool(self._buffer) and not self._numbered
            wait = _QUIET_S if begun else max(0.0, until - self._clock())
            if self.cancel_read is not None:
                if self.cancel_read():
                    raise Interrupted("the terminal has been closed")
                wait = min(wait, _QUIET_S)
            data = self._stream.read(wait)
            if data:
                self._buffer += data
                self._free_at = self._clock() + self._gap
            if begun and (not data or len(self._buffer) > _LONGEST):
                if (message := _rtu_message(self._buffer, self._modules, quiet=True)) is not None:
                    return message
                rubbish = bytes(self._buffer)
                self._buffer.clear()
                return _Message(rubbish)
            if not data and self._clock() >= until:
                return None

    def _note(self, way: str, raw: bytes) -> None:
        if self.trace is not None:
            self.trace(way, _hex(raw))
