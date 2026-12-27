"""The I/O boards of the demo: their description files, and what simulates them and any other board that is added there."""
from __future__ import annotations

import time
from pathlib import Path

from ..auxio.contact import steady
from ..auxio.sim import SimBoard, SimStream
from ..drivers.loader import REGISTRY
from ..instruments.registry import InstrumentConfig

FILES = {
    "fixture.yaml": """\
# The test fixture of MetriDeck's demo: a microcontroller that is simulated. A real one would have firmware that you have
# written, and that answers these lines over USB.
format: 1
id: demo-fixture
display_name: Test fixture
archetype: io
connection: serial
baudrate: 115200

identify: { send: "ID?", reply: "demo-fixture" }         # is this the right board?
timeout_s: 2                                             # without contact for this long: everything safe
keepalive: { send: "ALIVE {timeout_ms}", reply: "OK" }
error: "ERR {message}"

outputs:
  dut_power:                    # the relay between the supply and what is tested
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
    when: now                   # at a Safe State it does not wait for the supplies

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
""",
    "relays.yaml": """\
# The relay module of MetriDeck's demo: one that can be bought, which talks Modbus over RS-485. It is simulated.
format: 1
id: demo-relays
display_name: Relay module
archetype: io
connection: modbus-rtu
baudrate: 9600
device_id: 1

outputs:
  dut_power: { coil: 0, safe: off }
  heater: { register: 4, type: uint16, scale: 0.1, min: 0, max: 100, unit: "%", safe: 0 }

inputs:
  door: { discrete_input: 0 }
  t_sink: { input_register: 1, type: int16, scale: 0.1, unit: degC, min: -40, max: 150 }
"""}
_TEMPERATURES = {"t_board": 31.4, "t_sink": 26.8}       # (else an input reads the middle of its range)


def write_files(folder: Path) -> None:
    """As they were delivered, whatever somebody has made of them the last time."""
    for name, text in FILES.items():
        (folder / name).write_text(text, encoding="utf-8")


class _Clock:
    __call__ = staticmethod(steady)

    @staticmethod
    def sleep(seconds: float) -> None:
        time.sleep(max(0.0, seconds))


class SimulatedBoards:
    """One for each entry of the instrument list. It stays as it is while nobody is connected to it, and becomes another
    one once its description file says something else."""

    def __init__(self) -> None:
        self._boards: dict[str, SimBoard] = {}

    def connect(self, config: InstrumentConfig) -> SimStream:
        profile, board = REGISTRY.get(config.model).io, self._boards.get(config.id)
        if board is None or board.profile.text != profile.text:
            board = self._boards[config.id] = SimBoard(profile, clock=_Clock())
            for name, value in _TEMPERATURES.items():
                if name in profile.inputs:
                    board.set_input(name, value)
        return board.connect()
