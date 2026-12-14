"""A simulated Fluke 123 at the other end of the serial port: it takes the bytes the link writes and
answers with replies recorded from a real meter (`sim_data/123`).

It uses `time.monotonic` and `time.sleep`, so a test that patches them runs it in simulated time.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from importlib.resources import files
from typing import Any

from ...errors import ProtocolError
from .codec import edit_setup, parse_setup
from .link import SerialLink

_DATA = files("metrideck.instruments.fluke") / "sim_data/123"
_BINARY = ("QW", "QS", "QP")
_CHUNK = 32                     # bytes per `pace_s` of a binary reply
_BAUD_RATES = (1200, 2400, 4800, 9600, 19200)
_READINGS = (*range(11, 19), *range(21, 29))
_TREND_READINGS = (*range(13, 19), *range(23, 29))
_STATUS = "13416"               # IS, as recorded in scope mode
_INTERFACE_VERSION = "V1.0"     # CV was not recorded
_PLAIN_ACTIONS = ("AS", "AT", "TA", "CM", "DS", "GD", "SO")

# ST error word bits
_ILLEGAL, _BAD_FORMAT, _OUT_OF_RANGE, _WRONG_STATE = 1, 2, 4, 8


class _Rejected(Exception):
    def __init__(self, ack: int, word: int):
        super().__init__(ack, word)
        self.ack, self.word = ack, word


def _number(text: str, allowed: Any) -> int:
    if not text.isdigit():
        raise _Rejected(1, _BAD_FORMAT)
    if int(text) not in allowed:
        raise _Rejected(1, _OUT_OF_RANGE)
    return int(text)


class FakeFluke123Port:
    """The part of `serial.Serial` that `SerialLink` uses, with a meter behind it."""

    _PS_BUMP_NODES: tuple[int, ...] = (17, 27)     # F5a: 123 bumps the second byte of these nodes on PS

    def __init__(self, *, meter_baud: int = 1200, mode: str = "scope", pace_s: float = 0.0,
                 reset_resets_baud: bool = False, drop_ack_after_baud_change: bool = False,
                 interrupt_after: str | None = None, first_byte_delay_s: float = 0.0,
                 interrupt_at_ack_of: str | None = None, interrupt_at_block_ack: bool = False,
                 powered_off: bool = False):
        # the serial port, as the host sets it
        self.port = "FAKE"
        self.baudrate = 1200
        self.timeout: float | None = 3.0
        self.write_timeout: float | None = 1.0
        self.is_open = True
        self.xonxoff = False
        self.held = False                           # the meter received XOFF: it sends nothing until XON
        # the meter
        self.meter_baud = meter_baud
        self.mode = mode                            # "scope", "trend" or "roll"
        self.identity = (_DATA / "id.txt").read_text(encoding="ascii").strip()
        self.setup = (_DATA / f"qs_{'trend' if mode == 'trend' else 'scope'}.bin").read_bytes()
        self.registers: dict[int, bytes] = {}
        recorded = json.loads((_DATA / "rd_rt.json").read_text(encoding="utf-8"))
        self.clock = datetime(*(int(part) for key in ("RD", "RT") for part in recorded[key].split(",")))
        self.keypad_locked = False
        self.busy = False                           # a binary reply is unfinished: only ESC is heard
        self.escapes = 0
        self.log: list[str] = []                    # the commands the meter received
        self.powered = not powered_off              # after GD the meter hears nothing but SO
        self.ignored: list[str] = []                # commands the host sent to a meter that was off
        self.writes: list[bytes] = []               # every write call the host made, as made
        # faults to inject
        self.replies: dict[str, bytes] = {}         # payload (after the ack) to send for a command
        self.reject_next: list[int] = []            # acknowledges for the next commands, which then do nothing
        self.truncate_next_reply = False
        self.interrupt_after = interrupt_after
        self.interrupt_after_ps_ack = False
        self.interrupt_in_settle = False
        self.interrupt_at_ack_of = interrupt_at_ack_of      # Ctrl-C as the host reads this command's acknowledge
        self.interrupt_at_block_ack = interrupt_at_block_ack    # ... or the acknowledge of a PS block
        self.drop_ack_after_baud_change = drop_ack_after_baud_change
        self.garble_after_next_baud_change = False  # bench fault: two acknowledges 1, then deaf until ESC
        self._garbled = 0
        self._deaf = False
        self.fail_next_write_of: str | None = None
        self.lose_cr_of_next: str | list[str] | None = None     # these commands lose their CR, once each
        self.reset_resets_baud = reset_resets_baud  # the manual says both
        self.pace_s = pace_s
        self.first_byte_delay_s = first_byte_delay_s    # QP: its acknowledge comes at once, its first payload byte later
        self.xon_xoff_reaches_host = False          # the driver passes the meter's XOFF/XON on
        self.block_flow_control: list[bool] = []    # host's xonxoff while each PS block arrived

        self._readings = {mode_: json.loads((_DATA / f"qm_{mode_}.json").read_text(encoding="utf-8"))
                          for mode_ in ("scope", "trend")}
        self._error_word = 0
        self._input = bytearray()                   # a command still missing its CR
        self._output = bytearray()                  # reply bytes the host has not read
        self._unpaced = 0                           # leading output bytes that arrive at once (the ack)
        self._paced = 0                             # binary bytes delivered so far
        self._sending_binary = False
        self._payload_at: float | None = None       # the time the held-back payload of a QP starts to arrive
        self._cut_short = False
        self._block: bytearray | None = None        # collecting the block that follows PS
        self._reads_before_interrupt: int | None = None
        self._typed = bytearray()                   # what the host wrote since the last CR or ESC, at any speed
        self._block_acked_at: float | None = None
        self._after_block_s: float | None = None

    # ---- the serial.Serial subset ------------------------------------------------------------------

    @property
    def in_waiting(self) -> int:
        if self._payload_at is not None and time.monotonic() < self._payload_at:
            return 0 if self.held else min(self._unpaced, len(self._output))     # only the acknowledge so far
        return 0 if self.held else len(self._output)

    def flush(self) -> None:
        self._check_open()

    def write(self, data: bytes) -> int:
        self._check_open()
        data = bytes(data)
        self.writes.append(data)
        return self._write(data)

    def _write(self, data: bytes) -> int:
        if len(data) > 1 and data.startswith(b"\x1b"):     # ESC, then more: as two writes
            return self._write(data[:1]) + self._write(data[1:])
        line = self._completes_line(data)           # the command this write ends with its CR, if any
        if self._block is None and self.baudrate == self.meter_baud:
            for byte in data:                       # XON/XOFF from the host: the real meter honours them
                if byte in (0x11, 0x13):
                    self.held = byte == 0x13
            data = data.replace(b"\x11", b"").replace(b"\x13", b"")
            if not data:
                return 1
        if line is not None and self._lose_cr(line):
            if len(data) == 1:
                return 1                            # written byte by byte: the CR is the byte that goes missing
            data = data[:-1]                        # written whole: all but the CR arrives
        if line is not None and line == self.fail_next_write_of:
            self.fail_next_write_of = None
            raise OSError("Write timeout")
        if self.interrupt_after_ps_ack and self._block is not None and data != b"\x1b":
            self.interrupt_after_ps_ack = False
            raise KeyboardInterrupt                 # the meter goes on waiting for the block
        if self._block_acked_at is not None:
            self._after_block_s = time.monotonic() - self._block_acked_at
            self._block_acked_at = None
        if self.baudrate != self.meter_baud:
            return len(data)                        # noise to the meter: it says nothing
        if data == b"\x1b":
            self._stop()
        elif self._block is not None:
            self._receive_block(data)
        elif not self.busy:
            self._input += data
            while b"\r" in self._input:
                line, _, rest = bytes(self._input).partition(b"\r")
                self._input = bytearray(rest)
                self._command(line.decode("ascii", "replace"))
        return len(data)

    def _completes_line(self, data: bytes) -> str | None:
        """The command the host has now written in full (all of it in one write, or its last byte, the CR)."""
        typed = self._typed
        if data == b"\x1b":
            typed.clear()
            return None
        typed += data
        if not typed.endswith(b"\r"):
            return None
        line = bytes(typed[:-1]).decode("ascii", "replace")
        typed.clear()
        return line.replace("\x11", "")

    def _lose_cr(self, line: str) -> bool:
        """True, once, for a command that is to lose its CR (bench fault: the meter hears the rest and waits)."""
        lost = [self.lose_cr_of_next] if isinstance(self.lose_cr_of_next, str) else list(self.lose_cr_of_next or ())
        if line not in lost:
            return False
        lost.remove(line)
        self.lose_cr_of_next = lost or None
        return True

    def read(self, size: int = 1) -> bytes:
        self._check_open()
        self._maybe_interrupt()
        return self._deliver(size)

    def read_until(self, expected: bytes = b"\r", size: int | None = None) -> bytes:
        self._check_open()
        self._maybe_interrupt()
        found = self._output.find(expected)
        length = len(self._output) if found < 0 else found + len(expected)
        return self._deliver(length if size is None else min(length, size))

    def reset_input_buffer(self) -> None:
        """Drops what has arrived. The rest of a binary reply is still on its way (the fake has no clock, so
        all of it counts as on its way): only reading it to the end gets past it."""
        self._check_open()
        if self._sending_binary and not self._cut_short:
            return
        self._output.clear()
        self._unpaced = 0

    def close(self) -> None:
        self.is_open = False

    # ---- test helpers ------------------------------------------------------------------------------

    def unsolicited(self, data: bytes) -> None:
        """Bytes that arrive without being asked for."""
        self._output += data

    def first_command_after_block_ack_s(self) -> float:
        """Seconds between the acknowledge of the last setup block and the next thing the host sent."""
        if self._after_block_s is None:
            raise RuntimeError("nothing was sent after a setup block")
        return round(self._after_block_s, 6)

    # ---- inside the meter --------------------------------------------------------------------------

    def _check_open(self) -> None:
        if not self.is_open:
            raise OSError("the port is closed")

    def _maybe_interrupt(self) -> None:
        if self._reads_before_interrupt is None:
            return
        if self._reads_before_interrupt == 0:
            self._reads_before_interrupt = None
            raise KeyboardInterrupt
        self._reads_before_interrupt -= 1

    def _deliver(self, size: int) -> bytes:
        if self.held:                               # stopped by an XOFF from the host: nothing arrives
            return b""
        out = bytearray()
        waited = 0.0
        while len(out) < size and self._output:
            if self._payload_at is not None and not self._unpaced:
                wait = self._payload_at - time.monotonic()
                if wait > 0 and self.timeout is not None and waited + wait > self.timeout:
                    time.sleep(max(0.0, self.timeout - waited))     # the read times out before the payload starts
                    break
                if wait > 0:
                    time.sleep(wait)
                    waited += wait
                self._payload_at = None
            if self._unpaced:
                count = min(size - len(out), self._unpaced)
                self._unpaced -= count
            elif self._sending_binary and self.pace_s:
                if self._paced % _CHUNK == 0:
                    if self.timeout is not None and waited + self.pace_s > self.timeout:
                        time.sleep(self.timeout - waited)       # the read times out with what has arrived
                        break
                    time.sleep(self.pace_s)
                    waited += self.pace_s
                count = min(size - len(out), _CHUNK - self._paced % _CHUNK, len(self._output))
                self._paced += count
            else:
                count = size - len(out)
            out += self._output[:count]
            del self._output[:count]
        if not self._output and self._sending_binary and not self._cut_short:
            self._sending_binary = self.busy = False
        return bytes(out)

    def _stop(self) -> None:
        """ESC: drop a half-typed command and any wait for a setup block. Like the real meter, a binary
        reply that is still being sent is not stopped: it goes on to its end."""
        self.escapes += 1
        self._deaf = False
        if self._sending_binary and not self._cut_short and self._output:
            return
        self.busy = self._sending_binary = self._cut_short = False
        self._payload_at = None
        self._block = None
        self._reads_before_interrupt = None
        self._input.clear()
        self._output.clear()
        self._unpaced = 0

    def _acknowledge(self, ack: int) -> None:
        self._output += f"{ack}\r".encode("ascii")
        self._unpaced = len(self._output)

    def _command(self, line: str) -> None:
        if not self.powered:
            if line != "SO":
                self.ignored.append(line)
                return
            self.powered, self.meter_baud = True, 1200      # it comes up at its power-on speed
        self.log.append(line)
        if self._deaf:
            return
        if self._garbled:
            self._garbled -= 1
            self._deaf = not self._garbled
            self._acknowledge(1)
            return
        self._sending_binary = False
        if line == self.interrupt_after:
            self.interrupt_after = None
            self._reads_before_interrupt = 1        # the acknowledge arrives, then Ctrl-C
        if line == self.interrupt_at_ack_of:
            self.interrupt_at_ack_of = None
            self._reads_before_interrupt = 0        # Ctrl-C instead of the acknowledge (which the meter has sent)
        if self.reject_next:
            self._acknowledge(self.reject_next.pop(0))
            return
        name, _, argument = line.partition(" ")
        try:
            payload = self.replies[line] if line in self.replies else self._execute(name, argument)
        except _Rejected as e:
            self._error_word = e.word
            self._acknowledge(e.ack)
            return
        if name == "PC":
            self._change_baud(int(argument))
            return
        self._acknowledge(0)
        if name == "GD":
            self.powered = False
        if name == "RI" and self.reset_resets_baud:
            self.meter_baud = 1200
        if name in _BINARY:
            self._sending_binary = self.busy = True
            self._paced = 0
            if name == "QP" and self.first_byte_delay_s:
                self._payload_at = time.monotonic() + self.first_byte_delay_s
            if self.truncate_next_reply:
                self.truncate_next_reply = False
                self._cut_short = True
                payload = payload[:-5]
        self._output += payload

    def _change_baud(self, baud: int) -> None:
        if self.drop_ack_after_baud_change:
            self.drop_ack_after_baud_change = False     # this one only
        else:
            self._acknowledge(0)                    # sent at the old speed
        self.meter_baud = baud
        if self.garble_after_next_baud_change:
            self.garble_after_next_baud_change, self._garbled = False, 2

    def _execute(self, name: str, argument: str) -> bytes:
        """Carry out a command; the return value is what follows the acknowledge."""
        if name == "ID":
            return self.identity.encode("ascii", "replace") + b"\r"
        if name == "ST":
            word, self._error_word = self._error_word, 0
            return f"{word}\r".encode("ascii")
        if name == "IS":
            return f"{_STATUS}\r".encode("ascii")
        if name == "CV":
            return f"{_INTERFACE_VERSION}\r".encode("ascii")
        if name == "PC":
            _number(argument, _BAUD_RATES)
        elif name == "QM":
            return self._reading(_number(argument, _READINGS))
        elif name == "QW":
            return self._waveform(_number(argument, (10, 11, 20, 21)))
        elif name == "QS":
            return self._register(argument) if argument else self.setup
        elif name == "QP":
            if argument not in ("0", "0,0"):
                raise _Rejected(1, _OUT_OF_RANGE)
            return (_DATA / "qp0.bin").read_bytes()
        elif name == "PS":
            self._block = bytearray()
        elif name == "SS":
            self.registers[_number(argument, range(1, 11))] = self.setup
        elif name == "RS":
            self.setup = self._register(argument)
        elif name == "RD":
            return f"{self.clock.year},{self.clock.month},{self.clock.day}\r".encode("ascii")
        elif name == "RT":
            return f"{self.clock.hour},{self.clock.minute},{self.clock.second}\r".encode("ascii")
        elif name in ("WD", "WT"):
            self._set_clock(name, argument)
        elif name in ("GR", "GL"):
            self.keypad_locked = name == "GR"
        elif name not in (*_PLAIN_ACTIONS, "RI"):
            raise _Rejected(1, _ILLEGAL)
        return b""

    def _reading(self, field: int) -> bytes:
        trend = self.mode == "trend"
        value = self._readings["trend" if trend else "scope"][str(field)]
        if value is None or (field in _TREND_READINGS and not trend):
            raise _Rejected(2, 0)                   # as recorded: the error word says nothing
        return f"{value}\r".encode("ascii")

    def _waveform(self, number: int) -> bytes:
        if self.mode == "roll":
            raise _Rejected(2, _WRONG_STATE)        # not recorded
        # As recorded with TrendPlot on: 10/20 are the TrendPlot record, 11/21 still a normal trace.
        return (_DATA / f"qw{number}_{'trend' if self.mode == 'trend' else 'scope'}.bin").read_bytes()

    def _register(self, argument: str) -> bytes:
        number = _number(argument, range(1, 11))
        if number not in self.registers:
            raise _Rejected(2, 0)
        return self.registers[number]

    def _set_clock(self, name: str, argument: str) -> None:
        try:
            first, second, third = (int(part) for part in argument.split(","))
            if name == "WD":
                self.clock = self.clock.replace(year=first, month=second, day=third)
            else:
                self.clock = self.clock.replace(hour=first, minute=second, second=third)
        except ValueError:
            raise _Rejected(1, _BAD_FORMAT) from None

    def _receive_block(self, data: bytes) -> None:
        self._block += data
        if not self._block.endswith(b"\r"):
            return                                  # setup blocks always terminate with CR
        raw = bytes(self._block)
        try:
            nodes = parse_setup(raw)
        except ProtocolError:
            return                                  # still waiting for a whole, sound block
        if self._PS_BUMP_NODES:
            changes = {
                node.id: (
                    b"\x00\x01\x00\x99\x99\xb1"
                    if node.data == b"\x00\x00\x00\x00\x00\x00"
                    else node.data[:1] + bytes([(node.data[1] + 1) & 0xFF]) + node.data[2:]
                )
                for node in nodes
                if node.id in self._PS_BUMP_NODES and len(node.data) >= 2
            }
            if changes:
                raw = edit_setup(raw, changes)
        self.setup, self._block = raw, None
        self.block_flow_control.append(self.xonxoff)
        if not self.xonxoff or self.xon_xoff_reaches_host:
            self._output += b""              # the real meter paces a block with XOFF, XON
        self._acknowledge(0)
        self._block_acked_at = time.monotonic()
        if self.interrupt_at_block_ack:
            self.interrupt_at_block_ack = False
            self._reads_before_interrupt = 0
        if self.interrupt_in_settle:
            self._interrupt_next_sleep()

    def _interrupt_next_sleep(self) -> None:
        """Raise KeyboardInterrupt part-way through the host's next `time.sleep`, once."""
        self.interrupt_in_settle = False
        sleep = time.sleep

        def interrupted(seconds: float) -> None:
            time.sleep = sleep
            sleep(min(seconds, 0.5))
            raise KeyboardInterrupt

        time.sleep = interrupted


def fake_link(*, mode: str = "scope", identify: bool = True, **port_kwargs: Any) -> SerialLink:
    """An open `SerialLink` to a simulated meter (`identify=False`: opened without speaking to it)."""
    port = FakeFluke123Port(mode=mode, **port_kwargs)
    link = SerialLink(port.port, open_port=lambda *args, **kwargs: port)
    link.open(identify=identify)
    return link
