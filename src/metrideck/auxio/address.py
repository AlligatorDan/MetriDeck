"""Where a value stands in a Modbus module, and what the bits there mean. Addresses count from 0, as they do on the wire."""
from __future__ import annotations

import math
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .fields import REPLY, a_choice, a_number, a_table, digits, on_the_wire, only, parsed

Table = Literal["coil", "register", "discrete_input", "input_register"]
TABLES: tuple[Table, ...] = ("coil", "register", "discrete_input", "input_register")
BITS = ("coil", "discrete_input")
WRITTEN = ("coil", "register")                  # the others can only be read
HOLDS = {"bit": (0, 1), "int16": (-0x8000, 0x7FFF), "uint16": (0, 0xFFFF), "int32": (-0x8000_0000, 0x7FFF_FFFF),
         "uint32": (0, 0xFFFF_FFFF), "float32": (-3.4028234e38, 3.4028234e38)}
LAST = 0xFFFF
MOST_AT_ONCE = {"coil": 2000, "discrete_input": 2000, "register": 125, "input_register": 125}      # in one question
AT = (*TABLES, "type", "word_order", "scale", "offset", "device_id")
_IN_A_MANUAL = {"discrete_input": (10001, 100001), "input_register": (30001, 300001), "register": (40001, 400001)}
_FORMAT = {"int16": ">h", "uint16": ">H", "int32": ">i", "uint32": ">I", "float32": ">f"}


@dataclass(frozen=True)
class Address:
    """`device_id` None: the one of the whole file. The value is what stands there, times `scale`, plus `offset`."""

    table: Table
    address: int
    type: Literal["bit", "int16", "uint16", "int32", "uint32", "float32"] = "uint16"
    word_order: Literal["big", "little"] = "big"        # which half of a value in two registers comes first
    scale: float = 1.0
    offset: float = 0.0
    device_id: int | None = None

    def __str__(self) -> str:
        return f"{self.table} {self.address}"

    @property
    def end(self) -> int:
        """The first address after it."""
        return self.address + (2 if self.type.endswith("32") else 1)

    def raw(self, value: float) -> float:
        """What stands there for this value, rounded to what it can hold."""
        exact = (_exactly(value) - _exactly(self.offset)) / _exactly(self.scale)
        return float(round(exact)) if self.type != "float32" else self.held(float(exact))

    def held(self, raw: float) -> float:
        """This number as it stands there: a float32 has about seven digits, and makes 9.800000190734863 of 9.8."""
        try:
            return raw if self.type != "float32" else float(struct.unpack(">f", struct.pack(">f", raw))[0])
        except OverflowError:
            return raw                          # (does not fit)

    def value(self, raw: float) -> float:
        return float(_exactly(raw) * _exactly(self.scale) + _exactly(self.offset)) if math.isfinite(raw) else raw

    def fits(self, raw: float) -> bool:
        least, most = HOLDS[self.type]
        return least <= raw <= most and (self.type == "float32" or raw == int(raw))

    def pack(self, raw: float) -> list[int]:
        """The registers (or the one bit) for what stands there."""
        if self.type == "bit":
            return [int(raw)]
        data = struct.pack(_FORMAT[self.type], raw if self.type == "float32" else int(raw))
        words = [int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data), 2)]
        return words[::-1] if self.word_order == "little" else words

    def unpack(self, words: list[int]) -> float:
        if self.type == "bit":
            return float(words[0])
        in_order = words[::-1] if self.word_order == "little" else words
        return float(struct.unpack(_FORMAT[self.type], b"".join(word.to_bytes(2, "big") for word in in_order))[0])

    def word(self, words: list[int]) -> str:
        """What stands there, in digits, or nan or inf."""
        raw = self.unpack(words)
        return digits(raw) if math.isfinite(raw) else str(raw)


@dataclass(frozen=True)
class Identity:
    """Which module it is: this has to stand there."""

    at: Address
    value: float


def as_in_a_manual(table: str, number: int) -> str:
    """A hint if this looks like the number of a manual, which counts from 1 and puts the table in front."""
    for first in _IN_A_MANUAL.get(table, ()):
        if first <= number < first + (9999 if first < 100_000 else 0x10000):
            return f" (addresses count from 0 here: what a manual calls {number} is `{table}: {number - first}`)"
    return ""


def _exactly(number: float) -> Fraction:
    """As it is written: 0.1 is a tenth."""
    return Fraction(repr(float(number)))


# ---- in the description file ------------------------------------------------------------------------------------
def no_text(data: object, where: str) -> dict:
    data = a_table(data, where)
    for key in ("send", *REPLY):
        if key in data:
            raise ValueError(f"{where}: `{key}` is for boards that speak text. With Modbus it is an address, such as "
                             "`coil: 0` or `register: 4`")
    return data


def device_id_of(data: Mapping, where: str, connection: str) -> int | None:
    if "device_id" not in data:
        return None
    given = data["device_id"]
    if connection == "modbus-tcp" and given == 255:             # (what a device with an address of its own often has)
        return 255
    if isinstance(given, bool) or not isinstance(given, int) or not 1 <= given <= 247:
        raise ValueError(f"{where}: device_id must be a whole number from 1 to 247, not {given!r}")
    return given


def address_of(data: Mapping, where: str, connection: str, *, writes: bool) -> Address:
    allowed = WRITTEN if writes else TABLES
    named = [table for table in TABLES if table in data]
    if writes and (read_only := [table for table in named if table not in WRITTEN]):
        raise ValueError(f"{where}: a {read_only[0]} can only be read. What is written has a coil or a register")
    if len(named) > 1:
        raise ValueError(f"{where}: is at {' and '.join(named)}: only one of them can be right")
    if not named:
        raise ValueError(f"{where}: needs its address: one of {', '.join(allowed)}")
    table, at = named[0], data[named[0]]
    if isinstance(at, bool) or not isinstance(at, int) or not 0 <= at <= LAST:
        hint = as_in_a_manual(table, at) if isinstance(at, int) else ""
        raise ValueError(f"{where}: {table} must be a whole number from 0 to {LAST}, not {at!r}{hint}")
    if table in ("coil", "discrete_input"):
        for key in ("type", "word_order", "scale", "offset"):
            if key in data:
                raise ValueError(f"{where}: {key} is only for registers, and a {table} is on or off")
        return Address(table, at, "bit", device_id=device_id_of(data, where, connection))
    scale = a_number(data, "scale", where, 1.0)
    if not scale:
        raise ValueError(f"{where}: scale must not be 0")
    address = Address(table, at, a_choice(data, "type", where, "uint16", [t for t in HOLDS if t != "bit"]),
                      a_choice(data, "word_order", where, "big", ("big", "little")), scale,
                      a_number(data, "offset", where, 0.0) or 0.0, device_id_of(data, where, connection))
    if address.end > LAST + 1:
        raise ValueError(f"{where}: a {address.type} takes two registers, and {table} {at} is the last one")
    return address


def stands_there(value: object, where: str, at: Address) -> str:
    """A register's (or a coil's) content that the file names."""
    word = str(int(value)) if isinstance(value, bool) and at.type == "bit" else on_the_wire(value, where)
    number = parsed(word)
    if not (number is not None and at.fits(number) or at.type == "float32" and word == "nan"):
        raise ValueError(f"{where}: {word} cannot stand in a {holds(at)}")
    return word if number is None or at.type != "float32" else digits(at.held(number))


def holds(at: Address) -> str:
    least, most = HOLDS[at.type]
    return f"{at.table}, which holds {least:g} to {most:g}" if at.type == "bit" else \
        f"{at.table} of the type {at.type}, which holds {digits(least) if at.type != 'float32' else least} to " \
        f"{digits(most) if at.type != 'float32' else most}"


def identity_of(data: object, connection: str) -> Identity:
    data = no_text(data, "identify")
    only(data, (*AT, "value"), "identify")
    at = address_of(data, "identify", connection, writes=False)
    if data.get("value") is None:
        raise ValueError("identify: `value` is missing: what stands at that address in this module, and in no other")
    if (at.scale, at.offset) != (1.0, 0.0):
        raise ValueError("identify: value is what stands in the register, without scale and offset")
    return Identity(at, float(stands_there(data["value"], "identify: value", at)))


def no_modbus(data: Mapping, where: str) -> None:
    for key in (*TABLES, "device_id", "min_poll_ms"):
        if key in data:
            raise ValueError(f"{where}: {key} is only for a Modbus module (`connection: modbus-rtu` or `modbus-tcp`)")


def frame_gap_s(baudrate: int) -> float:
    """The silence between two messages on a serial line: three and a half characters."""
    return 3.5 * 11 / baudrate if baudrate <= 19200 else 0.00175


def exchange_s(baudrate: int) -> float:
    """So long a short question and its answer take on a serial line: 8 bytes each, and the silence after them."""
    return 2 * (8 * 11 / baudrate + frame_gap_s(baudrate))
