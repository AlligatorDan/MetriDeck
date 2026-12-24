"""What the tests of I/O boards share: the two example files of the design, word for word."""
from __future__ import annotations

import time
from typing import Any

import yaml

from metrideck.auxio.contact import steady
from metrideck.auxio.controller import IoController
from metrideck.auxio.link import open_link
from metrideck.auxio.profile import IoProfile, parse_io_profile
from metrideck.auxio.sim import SimBoard, VirtualClock
from metrideck.auxio.types import BoardLink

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

MODULE = """\
format: 1
id: bench-fixture
display_name: Bench fixture (module)
archetype: io
connection: modbus-rtu
baudrate: 115200

identify: { register: 40, value: 1234 }
timeout_s: 2
keepalive: any

outputs:
  dut_power: { coil: 0, safe: off }
  fan: { register: 4, scale: 0.1, min: 0, max: 100, unit: "%", tolerance: 1, safe: 100, when: now }

inputs:
  t_board: { register: 20, type: int16, scale: 0.1, unit: degC, min: -40, max: 150, faults: { open: 0x7FFF } }
  lid: { discrete_input: 0, values: { closed: 0, open: 1 } }

actions:
  move: { register: 9, type: int16, params: { steps: { min: -5000, max: 5000 } } }
"""     # the board of TEXT, as a Modbus module

KEEPALIVE = {"send": "ALIVE {timeout_ms}", "reply": "OK"}       # the line of TEXT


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


class Scripted:
    """A stream with a scripted board behind it, in virtual time: `board` says what comes for each command, as
    `(seconds later, bytes)`. Like a real board it works through its commands one after the other, so the answer to
    `ID?` never overtakes a late `OK`."""

    def __init__(self, clock: VirtualClock, board: dict[str, list[tuple[float, bytes]]]) -> None:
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


class ScriptedModule(Scripted):
    """The same for Modbus: each message is one command, written as hex."""

    def write(self, data: bytes) -> None:
        text = data.hex(" ").upper()
        self.sent.append(text)
        if self.clock.now >= self._silent_until:
            for delay, answer in self.board.get(text, self.board.get("*", [])):
                self._busy_until = max(self._busy_until, self.clock.now) + delay
                self._coming.append((self._busy_until, answer))


class Rig:
    """A controller on a simulated board, in virtual time and on the test's own thread."""

    def __init__(self, text: str = TEXT, *, timer: bool | None = None, **changes: Any) -> None:
        self.start(profile(text, **changes), timer=timer)

    def start(self, of: IoProfile, *, timer: bool | None = None) -> None:
        self.profile = of
        self.clock = VirtualClock()
        self.board = SimBoard(self.profile, clock=self.clock, timer=timer)
        self.saved: list[tuple[list[dict], dict | None]] = []       # what was written to disk, the newest last
        self.disk_full = False
        self.disk_is_gone = False                                   # the service has died: nothing is written any more
        self.io = self._controller(None)

    def _controller(self, inherited: dict | None) -> IoController:
        def connect() -> BoardLink:                     # (a new one each time, as in the service)
            return open_link(self.profile, lambda: self.board.connect(), clock=self.clock, sleep=self.clock.sleep)
        return IoController(self.profile, connect, instrument_id="fixture", on_state=self._save, inherited=inherited,
                            clock=self.clock, sleep=self.clock.sleep, start=False)

    @property
    def boards(self) -> list[SimBoard]:
        return [self.board]

    def _save(self, records: list[dict], latch: dict | None) -> None:
        if self.disk_is_gone:
            return
        if self.disk_full:
            raise OSError("no space left on the disk")
        self.saved.append((records, latch))

    def session(self, name: str = "script", **kw: Any) -> str:
        return self.io.open_session(name, **kw)

    def pass_time(self, seconds: float) -> None:
        """As its thread does: after each turn it sleeps exactly as long as the controller has said."""
        until = self.clock.now + seconds
        while self.clock.now < until - 1e-9:
            wait = self.io.run_due()
            self.clock.sleep(min(max(wait, 0.001), max(0.0, until - self.clock.now)))

    def restart_of_the_service(self) -> Rig:
        """It died without cleaning up, and the next one knows what is on disk. The board has had power all along."""
        again = object.__new__(Rig)
        again.__dict__.update(self.__dict__)
        records, latch = self.saved[-1] if self.saved else ([], None)
        again.io = again._controller({"records": records, "latch": latch} if records or latch else None)
        return again

    def swap_board(self, board: SimBoard) -> None:
        self.board = board


class RealClock:
    __call__ = staticmethod(steady)

    @staticmethod
    def sleep(seconds: float) -> None:
        time.sleep(max(0.0, seconds))
