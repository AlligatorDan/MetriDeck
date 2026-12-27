"""Registers and coils by number, as a person reads and writes them by hand: which there can be, how a manual counts them, and
what the module's file makes of them. Values are what stands there, without `scale` and `offset`."""
from __future__ import annotations

from collections.abc import Sequence

from .address import BITS, LAST, MOST_AT_ONCE, TABLES, WRITTEN, Address, Identity, Table, device_id_of, holds
from .fields import parsed
from .profile import IoProfile

_IN_A_MANUAL = {"coil": (0, 0), "discrete_input": (10_000, 100_000), "input_register": (30_000, 300_000),
                "register": (40_000, 400_000)}


# ---- values ------------------------------------------------------------------------------------------------------------
def _somewhere(type: str, word_order: str) -> Address:
    return Address("coil" if type == "bit" else "register", 0, type, word_order)


def to_words(value: str, type: str, word_order: str) -> list[int]:
    """What has to stand there for this value: one register, or two."""
    at, number = _somewhere(type, word_order), parsed(value.strip())
    if not value.strip():
        raise ValueError("there is no value to write")
    if number is None:
        raise ValueError(f"{value.strip()} is no number")
    if not at.fits(number):
        raise ValueError(f"{value.strip()} cannot stand in a {holds(at)}")
    return at.pack(number)


def from_words(words: Sequence[int], type: str, word_order: str) -> float:
    return _somewhere(type, word_order).unpack(list(words))


# ---- places ------------------------------------------------------------------------------------------------------------
def in_words(table: str, count: int = 1) -> str:
    return table.replace("_", " ") + "s" * (count != 1)


def manual_number(table: Table, address: int) -> str:
    """A manual counts from 1, and puts the table in front: 40005 is the holding register 4."""
    few, many = _IN_A_MANUAL[table]
    return str((few if address < 9999 else many) + address + 1)


def check_place(profile: IoProfile, device: int, table: str, address: int, count: int) -> None:
    """Whether there can be such a place at all, in any module."""
    if not profile.connection.startswith("modbus"):
        raise ValueError(f"{profile.display_name} speaks text: it has lines, and no registers")
    device_id_of({"device_id": device}, "the device", profile.connection)
    if table not in TABLES:
        raise ValueError(f"what to read is one of {', '.join(TABLES)}, not {table!r}")
    if count < 1:
        raise ValueError(f"at least one {in_words(table)} has to be asked for")
    if count > MOST_AT_ONCE[table]:
        raise ValueError(f"at most {MOST_AT_ONCE[table]} {in_words(table, 2)} in one question, not {count}")
    if address < 0 or address + count - 1 > LAST:
        raise ValueError(f"addresses go from 0 to {LAST}, not " + (
            f"from {address}" if address < 0 else f"to {address + count - 1}"))


def check_words(table: str, words: Sequence[int]) -> None:
    """Whether that can be written: one coil, or one value in one register or two."""
    if table not in WRITTEN:
        raise ValueError(f"{'an' if table[0] == 'i' else 'a'} {in_words(table)} can only be read")
    if table in BITS:
        if len(words) != 1:
            raise ValueError("one coil at a time")
        if words[0] not in (0, 1):
            raise ValueError(f"a coil is 0 or 1, not {words[0]}")
    elif len(words) not in (1, 2):
        raise ValueError("one value at a time: one register, or two")
    for word in words:
        if not 0 <= word <= LAST:
            raise ValueError(f"a register holds 0 to {LAST}, not {word}")


def in_the_file(profile: IoProfile, device: int, table: Table, address: int, words: Sequence[int]) -> str:
    """What the module's file says about this place; `words`: what stands from there on, as far as it was read."""
    found = []
    named = [(name, c.modbus, c) for name, c in (*profile.outputs.items(), *profile.inputs.items())]
    named += [(name, action.modbus, None) for name, action in profile.actions.items()]
    if isinstance(profile.identify, Identity):
        named.append(("identify", profile.identify.at, None))
    for name, at, channel in named:
        if at is None or (at.table, at.device_id or profile.settings.device_id) != (table, device) \
                or not at.address <= address < at.end:
            continue
        if address > at.address or len(words) < at.end - at.address:
            found.append(f"a half of {name}")
        elif channel is not None:
            reading = channel.heard(at.word(list(words[:at.end - at.address])))
            found.append(f"{name} = {reading}" if reading.fault is None else f"{name}: {reading}")
        else:
            found.append(name)
    return ", ".join(found) or "not listed"
