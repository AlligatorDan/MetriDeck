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
