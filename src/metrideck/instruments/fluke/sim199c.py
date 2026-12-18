"""A simulated Fluke 199C at the other end of the serial port, answering with the replies recorded from a real 199C
(`sim_data/199c`, byte-identical to `tests/fluke/fixtures/199c`).

It subclasses the 123's fake, not the Series II's: the 199C's replies are whole recorded byte strings, so it needs
none of the 190's reply builders, and it really switches speed on `PC` as the 123 does (a Series II has one speed,
so `FakeFluke190Port` ignores `PC`). What it adds is the TrendPlot recording rule of the real meter: while a
TrendPlot is recording, any `QM` or `QW` request - answered or refused - puts the meter in HOLD and ends the
recording. `ID`, `IS`, `RT`, `RD`, `CV` and `PC` do not.
"""
from __future__ import annotations

from importlib.resources import files
from typing import Any

from ...errors import ProtocolError
from .codec import edit_setup, parse_setup
from .link import SerialLink
from .profiles import PROFILE_199C
from .setup_map_199c import AUTO_NODE_199C, auto_on_199c
from .sim123 import FakeFluke123Port, _BAD_FORMAT, _OUT_OF_RANGE, _Rejected

_DATA = files("metrideck.instruments.fluke") / "sim_data/199c"
_STATUS = 12360                 # IS, normal (bits 8, 64, 4096 and 8192)
_RECORDING = 4                  # IS bit 4: TrendPlot recording
_HELD = 256                     # IS bit 256: HOLD
_INTERFACE_VERSION = "1993.0"   # CV, as recorded
_READINGS = (11, 21)            # QM <no> that answer in scope and TrendPlot modes; QM 31 and the rest are refused
_TRACES = (10, 11, 20, 21)      # QW <trace>; TrendPlot records 11 and 21 only
_REGISTERS = range(1, 16)       # SS, RS and QS <n> stores
_PARAMETER_COUNT = 32           # error word: "invalid number of parameters"


def _recorded(name: str) -> bytes:
    """A recorded reply, exactly as the meter sent it (its CR kept, as in the file)."""
    return (_DATA / name).read_bytes()


def _admin_block(whole: bytes) -> bytes:
    """The administration block of a `QW` reply alone, with the CR the meter ends a reply with.

    Its length is in the block header (`#0`, the header byte, a 2-byte length): 6 bytes of framing plus the length,
    and the sample block follows after a comma (checked against `qw21_trend.bin`)."""
    length = 6 + int.from_bytes(whole[3:5], "big")
    return whole[:length] + b"\r"


class FakeFluke199CPort(FakeFluke123Port):
    """The part of `serial.Serial` `SerialLink` uses, with a simulated Fluke 199C behind it.

    `mode` is the meter's state: `"scope"` (normal scope), `"meter"` (the ohms meter), `"trend"` (a TrendPlot that
    is recording, from the start) or `"trend_stopped"` (a TrendPlot record that is not recording). `stopped_by`
    names the `QM` or `QW` request that ended a recording, in the text the host sent.

    `auto_refuses_writes` keeps the real meter's AUTO rule (`_receive_block`); off by default, so a test that edits
    the recorded setup, which has AUTO on, is not refused. `manual_register` stores, as the bench meter keeps in
    register 15, the starting setup with AUTO off (MANUAL) in that register, for the desk's way out of AUTO.
    `qs_registers_refused` refuses every `QS <n>` of a stored register with acknowledge 2 and error word 32
    ("invalid number of parameters"), held or empty, as the bench meter did on 2026-12-08 while `RS` still
    recalled them. `qs_shows_live` answers `QS <n>` of a register that holds a setup with the live setup instead,
    as the bench meter did on 2026-12-14 (an empty register is still refused as empty)."""

    _PS_BUMP_NODES: tuple[int, ...] = ()           # 199C stores a received PS block unchanged

    def __init__(self, *, mode: str = "scope", table_changes: int = 0, auto_refuses_writes: bool = False,
                 manual_register: int | None = None, qs_registers_refused: bool = False,
                 qs_shows_live: bool = False, traces: dict[int, bytes] | None = None, replay_count: int = 22,
                 **port_kwargs: Any):
        if mode not in ("scope", "meter", "trend", "trend_stopped"):
            raise ValueError(f"a simulated 199C is in 'scope', 'meter', 'trend' or 'trend_stopped', not {mode!r}")
        # the 123's constructor reads its own setup for `mode`: start it as a scope and set the 199C's own state
        super().__init__(mode="scope", **port_kwargs)
        self.mode = mode
        self.identity = _recorded("id.bin").rstrip(b"\r").decode("ascii", "replace")
        self.setup = _recorded("qs_meter.bin" if mode == "meter" else "qs_scope_200us.bin")
        self.recording = mode == "trend"        # a TrendPlot records from the moment it is in this mode
        self.in_hold = False                    # IS bit 256: set by a request that ends a recording, and by HO
        self.stopped_by: str | None = None      # the request whose text ended the recording
        self.stored: dict[int, bytes] = {}      # SS n: the setups held in registers 1 to 15
        self.table_changes = table_changes      # how many times its display slots move while it is read
        self._table_queries = 0
        self.auto_refuses_writes = auto_refuses_writes
        self.qs_registers_refused = qs_registers_refused
        self.qs_shows_live = qs_shows_live
        self.traces = traces                    # QW 10 / QW 20 answered from these when given (a test's own trace)
        self.replay_count = replay_count        # RP: the screens in the replay buffer (22 on the bench, 2026-12-17)
        self.replay_index = 0                   # 0 = live; RP -n selects a past screen and holds the display
        if manual_register is not None:
            self.stored[_number_or_refused(str(manual_register))] = edit_setup(self.setup, {AUTO_NODE_199C: b"\x00"})

    # ---- inside the meter --------------------------------------------------------------------------

    def _command(self, line: str) -> None:
        """The TrendPlot recording rule: a `QM` or `QW` the meter hears ends a recording before it is answered,
        and before it is refused. A meter that is off hears nothing, so it does not count."""
        if self.powered and self.recording and line.split(" ", 1)[0] in ("QM", "QW"):
            self.recording = False
            self.in_hold = True
            self.stopped_by = line
        super()._command(line)

    def _execute(self, name: str, argument: str) -> bytes:
        if name == "ID":
            return _recorded("id.bin")
        if name == "IS":
            status = _STATUS + (_RECORDING if self.recording else 0) + (_HELD if self.in_hold else 0)
            return f"{status}\r".encode("ascii")
        if name == "CV":
            return f"{_INTERFACE_VERSION}\r".encode("ascii")
        if name == "HO":
            self.in_hold = True
            return b""
        if name == "AT":
            self.in_hold = False
            self.replay_index = 0
            return b""
        if name == "RP":
            return self._replay(argument)
        if name == "QM":
            return self._reading(argument)
        if name == "QW":
            return self._waveform(argument)
        if name == "QS":
            if argument in ("", "0"):               # QS and QS 0: the live setup
                return self.setup
            if self.qs_registers_refused:
                raise _Rejected(2, _PARAMETER_COUNT)
            stored = self._register(argument)       # 1 to 15 when stored; out of range is acknowledge 2
            return self.setup if self.qs_shows_live else stored
        if name == "QP":
            if argument not in ("0", "0,0"):
                raise _Rejected(1, _OUT_OF_RANGE)
            return _recorded("qp_scope.bin")
        if name == "SS":
            self.stored[_number_or_refused(argument)] = self.setup
            return b""
        if name == "RS":
            self.setup = self._register(argument)
            return b""
        return super()._execute(name, argument)          # PC, the clock and the rest of the 123's commands

    def _reading(self, argument: str) -> bytes:
        """`QM` (the table), `QM <no>` and `QM 11,21`. Readings other than 11 and 21 are refused (acknowledge 2)."""
        if not argument:
            table = _recorded("qm_table_meter.bin" if self.mode == "meter" else
                              "qm_table_trend.bin" if self.mode.startswith("trend") else "qm_table_scope.bin")
            return self._moved(table)
        if self.mode == "meter":
            if argument == "11":
                return _recorded("qm11_meter.bin")
            raise _Rejected(2, 0)
        numbers = argument.split(",")
        if not all(number.isdigit() for number in numbers):
            raise _Rejected(1, _BAD_FORMAT)
        if not all(int(number) in _READINGS for number in numbers):
            raise _Rejected(2, 0)
        values = [_recorded(f"qm{number}_scope.bin").rstrip(b"\r") for number in numbers]   # scope values in both
        return b",".join(values) + b"\r"

    def _moved(self, table: bytes) -> bytes:
        """The slot table, with display slot 21 moved between inputs A and B on the table queries after the
        first, up to `table_changes` times (back and forth): a meter that changes its displays in the middle of an acquisition (as the
        Series II simulator's `table_changes`). One change is settled by the retry; three never are."""
        moves = min(self._table_queries, self.table_changes)
        self._table_queries += 1
        if moves % 2 == 0:
            return table
        fields = table.rstrip(b"\r").split(b",")
        fields[fields.index(b"21") + 2] = b"2"          # `no,valid,source,...`: slot 21's source, A (1) to B (2)
        return b",".join(fields) + b"\r"

    def _waveform(self, argument: str) -> bytes:
        """`QW <trace>[,S]`. Only a scope (`QW 10`, `QW 20`) or a TrendPlot (`QW 11`, `QW 21`) trace is answered,
        and only in the mode it belongs to; the TrendPlot records of readings 1 and 2 need `,S` for admin alone."""
        if self.mode == "meter":
            raise _Rejected(2, 0)               # every QW is refused in the meter mode
        number, _, modifier = argument.partition(",")
        if not number.isdigit():
            raise _Rejected(1, _BAD_FORMAT)
        if modifier not in ("", "S"):
            raise _Rejected(1, _BAD_FORMAT)
        if int(number) not in _TRACES:
            raise _Rejected(1, _OUT_OF_RANGE)
        trace = int(number)
        if self.mode == "scope":
            if trace not in (10, 20) or modifier:
                raise _Rejected(2, 0)           # 11 and 21 are TrendPlot records only
            if trace == 20 and not _b_on(self.setup):
                raise _Rejected(2, 0)           # input B off: the bench meter refused QW 20 (2026-12-14)
            if self.replay_index:
                return _recorded(f"qw{trace}_scope.bin")    # a past screen is 300 pairs, whatever node 35 says
            if self.traces is not None and trace in self.traces:
                return self.traces[trace]
            acquisition = _acquisition(self.setup)
            if acquisition == 0x00:             # normal: 2,400 signed 16-bit samples at 200 us/div
                return _recorded(f"qw{trace}_normal_200us.bin")
            if acquisition == 0x40:             # smooth: only A was recorded smooth; B answers its normal trace
                return _recorded("qw10_smooth_200us.bin" if trace == 10 else "qw20_normal_200us.bin")
            return _recorded(f"qw{trace}_scope.bin")
        if trace not in (11, 21):               # a trend mode: only the TrendPlot records answer
            raise _Rejected(2, 0)
        if modifier == "S":
            if trace == 11:
                return _recorded("qw11_s_trend.bin")
            return _admin_block(_recorded("qw21_trend.bin"))
        return _recorded(f"qw{trace}_trend.bin")

    def _replay(self, argument: str) -> bytes:
        """`RP`: the screens held and the selected one; `RP -n`: select a past screen, which holds the display.
        The 190 simulator's rule (-99 to 0), and the bench's edge: with n screens held the oldest is -(n - 1),
        and -n is refused with acknowledge 2 (hardware-notes 199C-7; the bench sent RP in scope mode only).
        The real buffer grows while live and empties on AT; this one keeps `replay_count` screens."""
        if not argument:
            return f"{self.replay_count},{self.replay_index}\r".encode("ascii")
        try:
            index = int(argument)
        except ValueError as e:
            raise _Rejected(1, _BAD_FORMAT) from e
        if index > 0 or index < -99:
            raise _Rejected(1, _OUT_OF_RANGE)
        if index < -(self.replay_count - 1):
            raise _Rejected(2, 0)               # older than the buffer holds: 20 held, RP -20 refused (2026-12-17)
        self.replay_index = index
        self.in_hold = True
        return b""

    def _receive_block(self, data: bytes) -> None:
        """The AUTO rule of the real meter (`docs/hardware-notes.md` 199C-6): while AUTO is on (node 115 not 0x00),
        a whole `PS` block that differs from the present setup is refused with acknowledge 2 and changes nothing;
        an identical one is taken. With `auto_refuses_writes` off every block is taken, as this fake always did."""
        if self.auto_refuses_writes and self._block is not None:
            whole = bytes(self._block) + data
            if whole.endswith(b"\r") and whole != self.setup and _auto_on(self.setup):
                try:
                    parse_setup(whole)
                except ProtocolError:
                    pass                                # not a sound block yet: the 123's fake keeps collecting
                else:
                    self._block = None
                    self._error_word = 0
                    self._acknowledge(2)
                    return
        super()._receive_block(data)

    def _register(self, argument: str) -> bytes:
        """RS and QS <n>: a stored setup. An empty register or a number outside 1 to 15 is refused."""
        number = _number_or_refused(argument)
        if number not in self.stored:
            raise _Rejected(2, 0)
        return self.stored[number]


def _acquisition(setup: bytes) -> int | None:
    """Node 35, the acquisition mode (80 glitch detect, 00 normal, 40 smooth); None when it cannot be read."""
    try:
        data = {node.id: node.data for node in parse_setup(setup)}.get(35)
    except ProtocolError:
        return None
    return data[0] if data is not None and len(data) == 1 else None


def _b_on(setup: bytes) -> bool:
    """Input B's on bit (node 20, 0x80); a setup that cannot be read counts as B on, as this fake always did."""
    try:
        data = {node.id: node.data for node in parse_setup(setup)}.get(20)
    except ProtocolError:
        return True
    return data is None or bool(data[0] & 0x80)


def _auto_on(setup: bytes) -> bool:
    try:
        return auto_on_199c({node.id: node.data for node in parse_setup(setup)})
    except ProtocolError:
        return False


def _number_or_refused(argument: str) -> int:
    """A register number: 1 to 15. Outside that, acknowledge 2 (the register is refused, as on a 123)."""
    if not argument.isdigit():
        raise _Rejected(1, _BAD_FORMAT)
    number = int(argument)
    if number not in _REGISTERS:
        raise _Rejected(2, 0)
    return number


def fake_link(*, mode: str = "scope", identify: bool = True, **port_kwargs: Any) -> SerialLink:
    """An open `SerialLink` to a simulated Fluke 199C (`identify=False`: opened without speaking to it)."""
    port = FakeFluke199CPort(mode=mode, **port_kwargs)
    link = SerialLink(port.port, profile=PROFILE_199C, open_port=lambda *args, **kwargs: port)
    link.open(identify=identify)
    return link
