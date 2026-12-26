"""How a simulated board takes its commands and gives its answers: text, or Modbus.

A command is a line of text; for Modbus its device id, function and content in hex, without number and checksum, so that
it reads the same over RTU and TCP."""
from __future__ import annotations

import re
import string
from typing import TYPE_CHECKING

from .address import TABLES, Address, Identity
from .fields import digits
from .modbus import crc16, rtu
from .profile import Exchange, IoProfile

if TYPE_CHECKING:
    from .sim import SimBoard


class TextLanguage:
    def __init__(self, profile: IoProfile) -> None:
        self.profile = profile
        self._commands = [(kind, name, _pattern(exchange.send), exchange) for kind, name, exchange in _known(profile)]

    def module(self, _name: str) -> int:
        """Where a channel is, if there are several modules on one cable."""
        return 0

    def asked(self, _command: str) -> int:
        """Which module a command is for."""
        return 0

    def split(self, data: bytes) -> tuple[list[tuple[str, int]], bytes]:
        """The commands in it, and what is left for the next time."""
        *lines, rest = re.split(rb"[\r\n]", data)
        return [(line.decode("utf-8", "replace"), 0) for line in lines if line], rest

    def do(self, board: SimBoard, command: str, *, really: bool, wrong: bool) -> str | None:
        for kind, name, pattern, exchange in self._commands:
            m = pattern.fullmatch(command)
            if m is None:
                continue
            if kind == "output":
                value = self.profile.outputs[name].heard(m.group("value")).value
                if value is None:
                    return self.refusal(command, f"{name} cannot be {m.group('value')}")
                if really:
                    board.change(name, value)
            elif kind == "safe" and really:
                board.all_safe()
            elif kind == "keepalive":
                given = m.groupdict().get("timeout_ms")
                board.sign_of_life(None if given is None else float(given) / 1000)
            texts = board.texts()
            if wrong and kind == "read":
                texts.update(board.lie(exchange.reply.names))
            return None if exchange.reply is None else exchange.reply.render(texts)
        return self.refusal(command, f"what is {command}")

    def refusal(self, _command: str, why: str) -> str | None:
        return None if self.profile.error is None else self.profile.error.render({"message": why})

    def spoken(self, answer: str, _number: int, *, garbled: bool) -> bytes:
        return ("~" + answer[:len(answer) // 2] if garbled else answer).encode("utf-8") + b"\r\n"


class ModbusLanguage:
    def __init__(self, profile: IoProfile) -> None:
        self.profile = profile
        self._numbered = profile.connection == "modbus-tcp"
        self._devices = {self._device(at) for at in self._places()} | {profile.settings.device_id}

    def _places(self) -> list[Address]:
        p = self.profile
        channels = [c.modbus for c in (*p.outputs.values(), *p.inputs.values(), *p.actions.values()) if c.modbus is not None]
        return channels + ([p.identify.at] if isinstance(p.identify, Identity) else [])

    def _device(self, at: Address) -> int:
        return at.device_id or self.profile.settings.device_id

    def module(self, name: str) -> int:
        at = self.profile.channel(name).modbus
        assert at is not None
        return self._device(at)

    def asked(self, command: str) -> int:
        return int(command[:2], 16)

    def split(self, data: bytes) -> tuple[list[tuple[str, int]], bytes]:
        found = []
        while len(data) >= 8:
            if self._numbered:
                length, number, start = 6 + int.from_bytes(data[4:6], "big"), int.from_bytes(data[:2], "big"), 6
            else:
                length, number, start = (9 + data[6] if data[1] == 16 else 8), 0, 0
            if len(data) < length:
                break
            message, data = data[:length], data[length:]
            if self._numbered:
                found.append((message[start:].hex(" ").upper(), number))
            elif crc16(message[:-2]) == int.from_bytes(message[-2:], "little"):
                found.append((message[:-2].hex(" ").upper(), number))
        return found, data

    def do(self, board: SimBoard, command: str, *, really: bool, wrong: bool) -> str | None:
        message = bytes.fromhex(command)
        device, function, address = message[0], message[1], int.from_bytes(message[2:4], "big")
        if device not in self._devices | {device for device, _table in board.places}:
            return None
        if function in (1, 2, 3, 4):
            count = int.from_bytes(message[4:6], "big")
            table = {1: "coil", 2: "discrete_input", 3: "register", 4: "input_register"}[function]
            stands = self._stands(board, table, device, address, address + count, wrong)
            if any(at not in stands for at in range(address, address + count)):
                return self.refusal(command, "2")
            words = [stands[at] for at in range(address, address + count)]
            if function in (3, 4):
                data = b"".join(word.to_bytes(2, "big") for word in words)
            else:
                data = sum(bit << n for n, bit in enumerate(words)).to_bytes((count + 7) // 8, "little")
            return (message[:2] + bytes([len(data)]) + data).hex(" ").upper()
        if function not in (5, 6, 16):
            return self.refusal(command, "1")
        given = message[7:] if function == 16 else message[4:6]
        words = [int(given == b"\xff\0")] if function == 5 else [
            int.from_bytes(given[n:n + 2], "big") for n in range(0, len(given), 2)]
        for name, channel in (*self.profile.outputs.items(), *self.profile.actions.items()):
            at = channel.modbus
            if at is None or (at.table, self._device(at), at.address, at.end) != (
                    TABLES[0] if function == 5 else TABLES[1], device, address, address + len(words)) \
                    or self._beyond(board, at.end - 1):
                continue
            if name in self.profile.outputs:
                value = self.profile.outputs[name].heard(digits(at.unpack(words))).value
                if value is None:
                    return self.refusal(command, "3")
                if really:
                    board.change(name, value)
            return message[:6].hex(" ").upper()
        besides = board.places.get((device, TABLES[0] if function == 5 else TABLES[1]), {})
        if any(address + n not in besides for n in range(len(words))):
            return self.refusal(command, "2")
        if really:
            besides.update({address + n: word for n, word in enumerate(words)})
        return message[:6].hex(" ").upper()

    @staticmethod
    def _beyond(board: SimBoard, address: int) -> bool:
        return board.highest_register is not None and address > board.highest_register

    def _stands(self, board: SimBoard, table: str, device: int, start: int, end: int, wrong: bool) -> dict[int, int]:
        """What stands at each address of a table."""
        channels = {**self.profile.inputs, **self.profile.outputs}
        here = {name: c.modbus for name, c in channels.items()
                if c.modbus is not None and c.modbus.table == table and self._device(c.modbus) == device}
        texts = board.texts()
        if wrong:
            texts.update(board.lie(tuple(name for name, at in here.items() if at.address < end and at.end > start)))
        filled: list[tuple[Address, float]] = [(at, float(texts[name])) for name, at in here.items()]
        identify = self.profile.identify
        if isinstance(identify, Identity) and identify.at.table == table and self._device(identify.at) == device:
            filled.append((identify.at, identify.value))
        return board.places.get((device, table), {}) | {
            at.address + n: word for at, raw in filled for n, word in enumerate(at.pack(raw)) if not self._beyond(board, at.address + n)}

    def refusal(self, command: str, why: str) -> str:
        """`why`: the number of the refusal; for anything else 4, "failed while doing it"."""
        message = bytes.fromhex(command)
        return bytes([message[0], message[1] | 0x80, int(why) if why.isdecimal() else 4]).hex(" ").upper()

    def spoken(self, answer: str, number: int, *, garbled: bool) -> bytes:
        message = bytes.fromhex(answer)
        if not self._numbered:
            whole = rtu(message[0], message[1:])
            return whole[:-1] + bytes([whole[-1] ^ 0xFF]) if garbled else whole
        if garbled:
            message = message[:1 + len(message) // 2]
        return number.to_bytes(2, "big") + b"\0\0" + len(message).to_bytes(2, "big") + message


def language_of(profile: IoProfile) -> TextLanguage | ModbusLanguage:
    return (ModbusLanguage if profile.connection.startswith("modbus") else TextLanguage)(profile)


def _known(profile: IoProfile) -> list[tuple[str, str, Exchange]]:
    found = [("output", name, out.exchange) for name, out in profile.outputs.items() if out.exchange is not None]
    found += [("action", name, action.exchange) for name, action in profile.actions.items() if action.exchange is not None]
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
