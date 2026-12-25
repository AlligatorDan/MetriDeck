"""A Modbus module, over a serial line (RTU) or the network (TCP). The whole transaction is done here: which function,
number or checksum, the pause between messages, waiting, matching the reply to its question, and what a refusal means.

A read that failed is asked once more (if there are several modules on the cable, by whoever wants it: the others come
first). A write never is. If channels that are read together are refused together, they are read in smaller parts from
then on: one bad address takes no other with it.

Messages over TCP have a number. On a serial line they have none, and "coil 0 is on" looks just like "coil 8 is on". A
module works through its questions in order, so after a missing reply no other question of that kind is asked before the
late reply has come, or something later has been answered, or twice `reply_timeout_ms` has passed. Used from one thread;
only `give_up()` may come from another."""
from __future__ import annotations

import contextlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ..errors import ExchangeFailed, InstrumentMismatch, Interrupted
from .address import BITS, TABLES, Address, Identity, as_in_a_manual, frame_gap_s
from .contact import steady, time_to_ask
from .fields import digits
from .profile import IoProfile
from .stream import Stream
from .types import Module, Reading, Value, shown

_ASK_EVERY_S = 1.0
_QUIET_S = 0.05                 # nothing for so long is the end of a message, whatever it was
_LONGEST = 512                  # bytes; no message has more than 260
_LATE = 100                     # an answer to one of so many questions before this one is just late
_READ = {"coil": 1, "discrete_input": 2, "register": 3, "input_register": 4}
_WRITE_COIL, _WRITE_REGISTER, _WRITE_REGISTERS = 5, 6, 16
_MOST_AT_ONCE = {1: 2000, 2: 2000, 3: 125, 4: 125}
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


def _rtu_message(buffer: bytearray) -> _Message | None:
    """The first complete message with a right checksum, and what stood before it (a stray byte) taken out too."""
    for start in range(len(buffer) - 4):
        function = buffer[start + 1]
        if function & 0x80:
            length = 5
        elif function in (1, 2, 3, 4):
            length = 5 + buffer[start + 2]
        elif function in (_WRITE_COIL, _WRITE_REGISTER, _WRITE_REGISTERS):
            length = 8
        else:
            continue
        raw = bytes(buffer[start:start + length])
        if len(raw) == length and crc16(raw[:-2]) == int.from_bytes(raw[-2:], "little"):
            del buffer[:start + length]
            return _Message(raw, raw[0], raw[1:-2])
    return None


def _tcp_message(buffer: bytearray) -> _Message | None:
    if len(buffer) < 6:
        return None
    length = int.from_bytes(buffer[4:6], "big")
    if buffer[2:4] != b"\0\0" or not 3 <= length <= 254:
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


def _some_place(profile: IoProfile, device: int) -> Address:
    """An address that this module has, by its file."""
    identify = [profile.identify] if isinstance(profile.identify, Identity) else []
    places = [i.at for i in identify] + [c.modbus for c in (*profile.outputs.values(), *profile.actions.values())]
    return next(at for at in places if at is not None and _device(profile, at) == device)


@dataclass
class _Owed:
    """Questions (or commands) of one kind to one module whose answers may still come: what was `sent`, the oldest first.
    `since`: it has been busy with the first one since then. `question` None: something has been written since, so not
    even the same question may be asked again."""

    question: bytes | None
    since: float
    until: float
    sent: list[bytes] = field(default_factory=list)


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
        self._owed: dict[tuple[int, int], _Owed] = {}       # by device and function
        self._given_up = False

    # ---- connecting ------------------------------------------------------------------------------------------
    def goes_on(self, before: Any, *, after_a_rest: bool) -> None:
        """Also with what is known of the channels that cannot be read together."""
        for device, module in self._modules.items():
            module.goes_on(before._modules[device], after_a_rest=after_a_rest)
        self._next_at = before._next_at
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
            while self._clock() < min(end, max((owed.until for owed in self._owed.values()), default=0.0)):
                self._check_given_up()              # (it has been asked more than once: here that costs no contact)
                if (message := self._message(self._clock() + _QUIET_S)) is not None:
                    self._nobodys(message)
            for module, reached in before.items():      # (that it says who it is does not count: see `Contact`)
                module.reached = self._clock() if reached is None else reached
        except BaseException:
            self.close()
            raise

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

    def module(self, name: str) -> Module:
        channel = self.profile.actions.get(name) or self.profile.channel(name)
        assert channel.modbus is not None
        return self._modules[_device(self.profile, channel.modbus)]

    def module_of(self, index: int) -> Module:
        return self._modules[self._blocks[index].device]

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
            raw = at.unpack(words[at.address - block.start:at.end - block.start])
            readings[name] = replace(channel.heard(digits(raw) if math.isfinite(raw) else str(raw)), at=now)
        return readings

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

    def keepalive(self, timeout_ms: int) -> None:
        pass                                    # any message is one

    def ask_who(self) -> None:
        if other := self._who("who are you"):
            raise ExchangeFailed(other, kind="garbled", wanted="who are you")

    def listen(self, timeout: float) -> dict[str, Reading]:
        self._sleep(timeout)                    # a module says nothing by itself
        return {}

    def _read(self, block: _Block, wanted: str) -> list[int]:
        """The bits or registers of a block."""
        count = block.end - block.start
        bits = block.table in BITS
        size = (count + 7) // 8 if bits else 2 * count
        place = block.table.replace("_", " ") + (f" {block.start}" if count == 1 else f"s {block.start} to {block.end - 1}") \
            + as_in_a_manual(block.table, block.start)
        question = bytes([_READ[block.table]]) + _two(block.start) + _two(count)
        for once_more in (True, False):
            try:
                data = self._ask(block.device, question, bytes([size]), 2 + size, place, "", wanted)[2:]
                break
            except ExchangeFailed as exc:
                if not once_more or exc.kind not in ("no reply", "garbled") or len(self.modules) > 1 or not self.may_repeat():
                    raise
                self.missed(exc)
        if bits:
            return [data[n // 8] >> n % 8 & 1 for n in range(count)]
        return [int.from_bytes(data[n:n + 2], "big") for n in range(0, size, 2)]

    def _write(self, at: Address, word: str, channel: str, wanted: str, last_moment: Callable[[], None] | None) -> None:
        words = at.pack(float(word))
        if at.table == "coil":
            command = write_coil(at.address, bool(words[0]))
        else:
            command = write_register(at.address, words[0]) if len(words) == 1 else write_registers(at.address, words)
        place = f"{at}{as_in_a_manual(at.table, at.address)}"
        self._ask(_device(self.profile, at), command, command[1:5], 5, place, channel, wanted, last_moment)

    # ---- one question and its answer -------------------------------------------------------------------------
    def _ask(self, device: int, pdu: bytes, begins: bytes, length: int, place: str, channel: str, wanted: str,
             last_moment: Callable[[], None] | None = None) -> bytes:
        """`begins` and `length`: what the reply looks like after its function code, and how long it is with it."""
        self._number = self._number % 0xFFFF + 1
        raw = _two(self._number) + b"\0\0" + _two(len(pdu) + 1) + bytes([device]) + pdu if self._numbered else rtu(device, pdu)
        try:
            if self._stream is None:
                raise ExchangeFailed("not connected", kind="lost")
            module = self._modules[device]
            self._get_clear(device, pdu)
            while (pause := max(self._next_at, module.free_at) - self._clock()) > 0:
                self._check_hurry()
                self._sleep(min(pause, _QUIET_S))
            if last_moment is not None:
                last_moment()
            self._note(">", raw)
            try:
                self._stream.write(raw)
            finally:                            # (if that failed, it may have been sent all the same)
                self.sent_at = sent_at = self._clock()
                module.sent_at, module.next_at = sent_at, sent_at + self.profile.settings.min_poll_ms / 1000
            self._next_at, self._free_at = sent_at + self.profile.settings.pacing_ms / 1000, sent_at + self._gap
            if pdu[0] not in _MOST_AT_ONCE:
                for (of, function), owed in self._owed.items():
                    if of == device and function in _MOST_AT_ONCE:
                        owed.question = None
            other_owed = (device, pdu[0]) in self._owed
            reply = self._reply(device, pdu, begins, length, sent_at)
            if reply[0] & 0x80 and reply[1] in _BY_THE_GATEWAY:
                module.missed(self._clock())
            else:
                module.answered(sent_at)
                self.is_there()
            if reply[0] & 0x80:
                self._refusal = reply[1]
                why, kind = _REFUSALS.get(reply[1], (f"the module refused with the number {reply[1]}", "refused"))
                why = why.format(place=place)
                if pdu[0] in _MOST_AT_ONCE:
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
        until, others, misnumbered, doubtful = sent_at + self._timeout, [], b"", False
        while (message := self._message(until)) is not None:
            said, mine = message.pdu, message.number == self._number if self._numbered else message.device == device
            refused = len(said) == 2 and said[0] == pdu[0] | 0x80
            if mine and (refused or len(said) == length and said[0] == pdu[0] and said[1:].startswith(begins)):
                if refused or not self._may_be_an_earlier_one(device, pdu):
                    self._note("<", message.raw)
                    self._last = message.raw
                    if refused and pdu[0] not in _MOST_AT_ONCE and (owed := self._owed.get((device, pdu[0]))) is not None:
                        self._one_of_them(owed, pdu)
                    else:
                        self._answered(device, pdu)
                    return said
                doubtful = True                 # (if there is one more, that is the one)
            self._nobodys(message)
            if mine or not self._numbered:
                others.append(message)
            elif not self._is_late(message.number):
                misnumbered = message.raw
            if self._clock() >= until:
                break
        if not doubtful:
            self._modules[device].missed(self._clock())
        if self._numbered and self._buffer:             # (what comes next could not be told from the rest of it)
            raise ExchangeFailed(f"only a part of a reply within {self._timeout:g} s", kind="lost",
                                 received=_hex(bytes(self._buffer[:40])))
        unreadable = [m for m in others if not m.pdu]
        damaged = any(m.raw[0] == device and m.raw[1:2] in (pdu[:1], bytes([pdu[0] | 0x80])) for m in unreadable)
        if not self._numbered:
            self._unclear = True
            if not damaged:
                self._is_missing(device, pdu, sent_at)
            elif (owed := self._owed.get((device, pdu[0]))) is not None:
                self._one_of_them(owed, pdu)
        received = _hex(b"".join(m.raw for m in others)[:80])
        hint = " (noise on the line, or a wrong baudrate or parity?)" if unreadable else ""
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
    def _is_missing(self, device: int, pdu: bytes, sent_at: float) -> None:
        owed = self._owed.setdefault((device, pdu[0]), _Owed(None, sent_at, 0.0))
        owed.question, owed.until = pdu[:5], sent_at + 2 * self._timeout
        owed.sent.append(pdu)

    def _may_be_an_earlier_one(self, device: int, pdu: bytes) -> bool:
        """The answer to this command, by its looks. But the one to an earlier command looks the same, and something else
        was written there with it, or since. (With several registers, the answer does not say what is in them now.)"""
        sent = owed.sent if (owed := self._owed.get((device, pdu[0]))) is not None and pdu[0] not in _MOST_AT_ONCE else []
        same = next((n for n, command in enumerate(sent) if command[:5] == pdu[:5]), len(sent))
        return any(command != pdu and command[:3] == pdu[:3] for command in sent[same:])

    def _answered(self, device: int, pdu: bytes) -> None:
        owed = self._owed.get((device, pdu[0]))
        if owed is not None and owed.question == pdu[:5]:
            self._one_has_come(owed)            # this answer, or a late one: then this one is still to come
        else:
            for key in [key for key in self._owed if key[0] == device]:
                del self._owed[key]             # it works through its questions in order

    def _one_of_them(self, owed: _Owed, pdu: bytes) -> None:
        """An answer that does not say to what (it is damaged, or a refusal): the one that is owed the longest has come, and
        the one to this question is still to come."""
        self._one_has_come(owed)
        owed.question, owed.sent[:1] = pdu[:5] if owed.question == pdu[:5] else None, []
        owed.sent.append(pdu)

    def _one_has_come(self, owed: _Owed) -> None:
        now = self._clock()
        owed.until, owed.since = now + max(now - owed.since, self._timeout) + self._timeout, now    # the next may take as long

    def _nobodys(self, message: _Message) -> None:
        self._note("?", message.raw)
        if message.device in self._modules and _is_whole(message.pdu) and (not self._numbered or self._is_late(message.number)):
            self.is_there()
        key = message.device, message.pdu[0] & 0x7F if message.pdu else 0
        if not self._numbered and (owed := self._owed.get(key)) is not None:
            written = message.pdu[:5] if message.pdu[0] not in _MOST_AT_ONCE else b""
            which = next((n for n, command in enumerate(owed.sent) if command[:5] == written), 0)
            del owed.sent[:which + 1]           # it works through them in order
            self._one_has_come(owed)
            if not owed.sent:
                del self._owed[key]

    def _get_clear(self, device: int, pdu: bytes) -> None:
        """What comes from now on belongs to the next question."""
        begun = self._clock()
        quiet = _QUIET_S if self._unclear and not self._numbered else self._free_at - begun
        while (message := self._message(self._clock() + max(0.0, quiet))) is not None:
            self._nobodys(message)
            if self._clock() - begun >= 5 * _QUIET_S:
                break
        self._unclear, key = False, (device, pdu[0])
        while (owed := self._owed.get(key)) is not None:
            if self._clock() >= owed.until:
                del self._owed[key]
            elif owed.question == pdu[:5] or pdu[0] not in _MOST_AT_ONCE:       # a command never waits
                break
            else:
                self._check_hurry()
                if (message := self._message(min(owed.until, self._clock() + _QUIET_S))) is not None:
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
            message = (_tcp_message if self._numbered else _rtu_message)(self._buffer)
            if message is not None:
                return message
            begun = bool(self._buffer) and not self._numbered
            data = self._stream.read(_QUIET_S if begun else max(0.0, until - self._clock()))
            if data:
                self._buffer += data
                self._free_at = self._clock() + self._gap
            if begun and (not data or len(self._buffer) > _LONGEST):
                rubbish = bytes(self._buffer)
                self._buffer.clear()
                return _Message(rubbish)
            if not data and self._clock() >= until:
                return None

    def _note(self, way: str, raw: bytes) -> None:
        if self.trace is not None:
            self.trace(way, _hex(raw))
