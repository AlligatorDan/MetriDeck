"""Which way to talk to a board, by its description file."""
from __future__ import annotations

import time
from collections.abc import Callable

from .contact import steady
from .modbus import ModbusLink
from .profile import IoProfile
from .stream import Stream
from .textlink import TextLink


def open_link(profile: IoProfile, connect: Callable[[], Stream], *, clock: Callable[[], float] = steady,
              sleep: Callable[[float], None] = time.sleep) -> TextLink | ModbusLink:
    """The link to it; nothing is connected yet (`open` does that)."""
    kind = ModbusLink if profile.connection.startswith("modbus") else TextLink
    return kind(profile, connect, clock=clock, sleep=sleep)
