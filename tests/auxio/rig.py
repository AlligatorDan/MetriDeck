"""What the tests of I/O boards share: the two example files of the design, word for word."""
from __future__ import annotations

from typing import Any

import yaml

from metrideck.auxio.profile import IoProfile, parse_io_profile

TEXT = """\
format: 1
id: bench-fixture
display_name: Bench fixture (Mega)
archetype: io
connection: serial                # or tcp
baudrate: 115200

identify: { send: "ID?", reply: "bench-fixture" }        # is this the right board?
timeout_s: 2                                             # without contact for this long: everything safe
keepalive: { send: "ALIVE {timeout_ms}", reply: "OK" }   # only if the firmware goes safe by itself
error: "ERR {message}"

outputs:
  dut_power:
    send: "K1 {value}"
    reply: "OK"
    values: { off: 0, on: 1 }
    safe: off
  fan:
    send: "FAN {value:.0f}"
    reply: "OK"
    min: 0
    max: 100
    unit: "%"
    tolerance: 1
    safe: 100
    when: now                     # on a bench-wide Safe State: at once. Default: after_power

inputs:
  t_board: { unit: degC, min: -40, max: 150, faults: { open: OPEN } }
  lid: { values: { closed: 0, open: 1 } }

reads:
  - send: "STATUS?"
    reply: "K1={dut_power} FAN={fan} T={t_board} LID={lid}"

actions:
  move:
    send: "MOVE {steps:.0f}"
    reply: "OK"
    params: { steps: { min: -5000, max: 5000 } }
"""

MODBUS = """\
format: 1
id: relay-module
display_name: Relay and probe module
archetype: io
connection: modbus-rtu            # or modbus-tcp
baudrate: 9600
device_id: 1                      # a channel can name another one: several modules on one cable

outputs:
  dut_power: { coil: 0, safe: off }
  heater: { register: 4, type: uint16, scale: 0.1, min: 0, max: 100, unit: "%", safe: 0 }

inputs:
  door: { discrete_input: 0 }
  t_sink: { input_register: 1, type: int16, scale: 0.1, unit: degC, min: -40, max: 150 }
"""


def described(text: str = TEXT, **changes: Any) -> dict:
    """The file's data with top-level keys replaced; None takes one out."""
    data = yaml.safe_load(text)
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def profile(text: str = TEXT, **changes: Any) -> IoProfile:
    return parse_io_profile(described(text, **changes), source="test")


class Clock:
    """Virtual time."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


class Scripted:
    """A stream with a scripted board behind it, in virtual time: `board` says what comes for each command, as
    `(seconds later, bytes)`. Like a real board it works through its commands one after the other, so the answer to
    `ID?` never overtakes a late `OK`."""

    def __init__(self, clock: Clock, board: dict[str, list[tuple[float, bytes]]]) -> None:
        self.clock, self.board = clock, board
        self.sent: list[str] = []
        self.silent_for = 0.0                   # it restarts when it is connected
        self.connected = 0
        self._silent_until = self._busy_until = 0.0
        self._coming: list[tuple[float, bytes]] = []

    def connect(self) -> Scripted:
        self.connected += 1
        self._silent_until = self.clock.now + self.silent_for
        self._coming.clear()
        return self

    def write(self, data: bytes) -> None:
        for line in data.decode().splitlines():
            self.sent.append(line)
            if self.clock.now < self._silent_until:
                continue
            for delay, answer in self.board.get(line, self.board.get("*", [])):
                self._busy_until = max(self._busy_until, self.clock.now) + delay
                self._coming.append((self._busy_until, answer))

    def prints(self, delay: float, line: bytes) -> None:
        self._coming.append((self.clock.now + delay, line))
        self._coming.sort(key=lambda c: c[0])

    def read(self, timeout: float) -> bytes:
        if self._coming and self._coming[0][0] <= self.clock.now + timeout:
            at, data = self._coming.pop(0)
            self.clock.now = max(self.clock.now, at)
            return data
        self.clock.now += timeout
        return b""

    def close(self) -> None:
        self._coming.clear()
