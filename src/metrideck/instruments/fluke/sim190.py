"""A simulated Fluke 190 Series II at the other end of the serial port.

It is the 123's fake with a different meter behind it: the same pyserial surface, the same ESC, busy state,
pacing and interrupt injection (`FakeFluke123Port`), and its own explicit command table, because the 190
Series II answers a different set of commands with different numbers in it. Its replies are encoded here from
the 2012 *Remote control and programming reference for the FLUKE 190 family* - the block framing of appendix
F, the trace numbers and sample formats of p. 41, the status bits of p. 23 and the measurement numbers of
pp. 29-31 - and not by `codec.py`, which is tested against them.

Everything the reference does not settle is marked where it is used, and listed in the task report: the `ID`
reply's shape, the order of a TrendPlot triplet, what the meter answers for a TrendPlot trace while TrendPlot
is off, and the node numbers of a setup block.
"""
from __future__ import annotations

from datetime import datetime
from importlib import resources
from typing import Any

from .codec import parse_setup
from .link import SerialLink
from .profiles import PROFILE_190_II, PROFILE_190_II_2CH, FlukeProfile
from .sim123 import FakeFluke123Port, _BAD_FORMAT, _ILLEGAL, _OUT_OF_RANGE, _number, _Rejected

# IS bits, as the 190 reference names them (p. 23). Bit 2 is Recording (bench-verified on 190-202),
# bit 8 is HOLD (left set by RS, or when QM/QW stops a live TrendPlot recording).
_RECORDING = 4
_HOLD = 256
_BASE_STATUS = 8 + 32 + 64 + 4096 + 8192      # auto-ranging, battery, power adapter, triggered, on


def _sim_2ch_bytes(name: str) -> bytes:
    return (resources.files("metrideck.instruments.fluke") / "sim_data/190-2ch" / name).read_bytes()


def _fbrle2d_chunks(raw: bytes, chunk_size: int = 1800) -> list[bytes]:
    """Split an FBRLE2D screen dump into `#0` block-transfer segments (block 1 = 591-byte header, then chunks)."""
    parts = [raw[:591]] + [raw[i:i + chunk_size] for i in range(591, len(raw), chunk_size)]
    blocks: list[bytes] = []
    for idx, body in enumerate(parts):
        hdr = 0x80 if idx == len(parts) - 1 else 0x00
        blocks.append(b"#0" + bytes([hdr]) + len(body).to_bytes(2, "big") + body + bytes([sum(body) & 0xFF]) + b"\r")
    return blocks


# The two shapes of Series II: the 4-channel baseline from the 2012 reference, and the 2-channel shape
# bench-verified on a real Fluke 190-202 (`V11.46`).
_SHAPES: dict[str, dict[str, Any]] = {
    "fluke190": {
        "profile": PROFILE_190_II,
        "identity": "Fluke-190-504;V01.02;2016-05-01;English",
        "traces": (10, 20, 50, 60, 11, 21, 31, 41),         # p. 41
        "trend_traces": (11, 21, 31, 41),
        "sources": (1, 2, 3, 4),                           # p. 30: readings 1-4 on inputs A-D
    },
    "fluke190-2ch": {
        "profile": PROFILE_190_II_2CH,
        "identity": "FLUKE 190-202;V11.46;2017-07-25;ENGLISH,FRENCH,SPANISH,PORTUGUESE,JAPANESE,KOREAN,CHINESE",
        "traces": (10, 20, 11, 21, 51, 61),
        "trend_traces": (11, 21, 51, 61),
        "sources": (1, 2, 1, 2),                           # default 2-ch slot sources (any slot can read A or B)
    },
}

_READINGS = (11, 21, 31, 41)               # p. 29: Series II measurement readings 1-4
_REGISTERS = range(1, 16)                  # pp. 26, 48: SS and RS
_CLOCK = datetime(2012, 3, 14, 10, 11, 12)  # the meter's clock, and the stamp its waveform blocks carry
_MARKERS = (14000, -14000, -32768)         # overload, underload, invalid in a 16-bit record
_INVALID_STEP = (-32768, -32768, -32768)   # a TrendPlot step the meter has not filled yet
_TREND_STEPS = ((-2000, 3000, 500), (-1000, 1000, 100), (-500, 500, 0), _INVALID_STEP)


# ---- the wire shapes of appendix F ---------------------------------------------------------------------

def _decimal(mantissa: int, exponent: int) -> bytes:
    """A `<float>`: a 2-byte signed mantissa, most significant byte first, then a signed 1-byte exponent."""
    return mantissa.to_bytes(2, "big", signed=True) + exponent.to_bytes(1, "big", signed=True)


def _admin(trace_result: int, x_resolution: tuple[int, int], x_zero: tuple[int, int]) -> bytes:
    """The 47 `<trace_admin>` bytes of appendix F (pp. 66-67), in its order: a volt-against-seconds trace on
    8 x 10 divisions of 1.0 V and 100 us, 1 mV per least significant bit, stamped with the meter's clock."""
    body = (bytes([trace_result, 1, 7])                                    # trace_result, y_unit, x_unit
            + (8).to_bytes(2, "big") + (10).to_bytes(2, "big")             # y_divisions, x_divisions
            + _decimal(100, -2) + _decimal(100, -6)                        # y_scale, x_scale
            + bytes([1, 1])                                                # y_step, x_step: 1-2-5
            + _decimal(0, 0) + _decimal(*x_zero)                           # y_zero, x_zero
            + _decimal(10, -4) + _decimal(*x_resolution)                   # y_resolution, x_resolution
            + _decimal(-400, -3) + _decimal(0, 0)                          # y_at_0, x_at_0
            + _CLOCK.strftime("%Y%m%d%H%M%S").encode("ascii"))              # date_stamp, time_stamp
    assert len(body) == 47, len(body)
    return body


def _samples(fmt: int, values: tuple[int, ...], count: int, *, width: int = 2,
             markers: tuple[int, ...] = _MARKERS) -> bytes:
    """A `<trace_samples>` body: the format byte, the three markers at the width of one value, the count of
    steps - not of values, which is what appendix F counts - then the values."""
    def word(value: int) -> bytes:
        return value.to_bytes(width, "big", signed=bool(fmt & 0x80))

    return bytes([fmt]) + b"".join(map(word, markers)) + count.to_bytes(2, "big") \
        + b"".join(map(word, values))


def _block(header: int, body: bytes, length_bytes: int) -> bytes:
    """`#0 <block_header> <block_length> <body> <check_sum>`: an administration block counts its length in 2
    bytes and a sample block in 4 (appendix F), and the checksum is the sum of the body alone."""
    return b"#0" + bytes([header]) + len(body).to_bytes(length_bytes, "big") + body \
        + bytes([sum(body) & 0xff])


def _scope_samples(acquisition: str) -> bytes:
    """One scope trace of a Series II, in the format page 41 gives for how the meter is set.

    `normal` is `waveform options = normal` with glitch detect off: single 16-bit values. `minmax` stands for
    every other way a Series II acquires - Scoperecord mode, glitch detect on, an averaged or envelope
    acquisition - and answers the same trace number with 8-bit min/max pairs. The marker numbers of an 8-bit
    trace are the meter's own and the reference does not give them for a Series II; these are the shape a
    recorded 123 min/max trace has (overload above every sample, underload below it, a third number for a
    sample that is not there)."""
    if acquisition == "normal":
        values = tuple(index * 1000 - 2000 for index in range(8))          # -2.0 V to +5.0 V at 1 mV each
        return _samples(0x82, values, len(values))
    pairs = ((10, 60), (100, 160), (200, 240), (30, 90))                    # 8-bit counts, 1 mV each
    return _samples(0x41, tuple(v for pair in pairs for v in pair), len(pairs), width=1,
                    markers=(255, 0, 254))


def _trend_samples(steps: tuple[tuple[int, ...], ...]) -> bytes:
    """A TrendPlot record: 16-bit min/max/average triplets (p. 41), in the order appendix F names them.

    The order inside a step is what appendix F and appendix G's interpreter call it ("Min/Max/Average", and
    `MinMax.Samples = 2` for "Min/Max/Ave=110"); the same appendix's note on the count calls the same step
    "Min/Average/Max" (p. 68). It does not matter to what MetriDeck reports: `trend()` takes each step's
    minimum and maximum by value, and an average always lies between them."""
    return _samples(0xE2, tuple(value for step in steps for value in step), len(steps))


def _setup_block() -> bytes:
    """A setup block of the shape `QS` answers - `#0`, nodes, the closing 0xA0 node, CR - with the checksum of
    each node. The reference describes the framing (p. 26) but never prints a 190 setup, so the node numbers
    and their data are this simulator's own."""
    def node(node_id: int, data: bytes, last: bool) -> bytes:
        head = bytes([0xA0 if last else 0x20, node_id]) + len(data).to_bytes(2, "big")
        return head + data + bytes([sum(data) & 0xff])

    return (b"#0" + node(120, b"\x00\x00", False) + node(121, b"\x01\x02", False)
            + node(130, b"SCOPE 1.0V 100us", True) + b"\r")


def _screen(width: int, height: int) -> bytes:
    """A `QP 0,0` reply in Epson framing (pp. 34-36): a byte per column, eight rows to a band, the whole screen
    blank. The framing is an **assumption to verify on hardware**; the 320 x 240 of a Series II is not."""
    blank = b"\x00" * width
    body = b"".join(b"\x1b*\x04" + len(blank).to_bytes(2, "little") + blank + b"\r\n"
                    for _ in range(height // 8))
    return f"{len(body)},".encode("ascii") + b"\x1b@" + body + b"\x0c\x1b@"


class FakeFluke190Port(FakeFluke123Port):
    """The part of `serial.Serial` `SerialLink` uses, with a simulated Fluke 190 Series II behind it.

    `channels=2` is the two-channel meter on the bench and `channels=4` the four-channel one (ruling R5): the
    two-channel meter has no trace for an input C or D and refuses its number, and the rest of its table is the
    same. `acquisition="minmax"` sets the meter to one of its other ways of acquiring - Scoperecord mode,
    glitch detect on - in which its scope trace number answers an 8-bit min/max pair instead of a 16-bit
    value (p. 41). `trend_steps=` writes another TrendPlot record, one 3-value step per entry, for a reader
    tested against steps the meter fills oddly. `unavailable=(31, 41)` leaves those display slots in the `QM`
    table but empty: the meter has the slot, reports no value for it, and refuses its `QM <no>` as not
    available. `table_changes=n` moves its display slots while it is being read: each `QM` table query after
    the first is answered with its inputs rotated one place further, for the first n of them, which is how a
    meter that changes its displays between the two ends of an acquisition is simulated. It has one speed: `PC`
    is acknowledged and ignored, as the reference says it is not used with a Series II (p. 25), so the meter
    never moves off 1200 baud."""

    _PS_BUMP_NODES: tuple[int, ...] = ()           # 190 Series II stores a received PS block unchanged

    def __init__(self, *, channels: int = 4, identity: str | None = None, meter_baud: int = 1200,
                 mode: str = "scope", acquisition: str = "normal", unavailable: tuple[int, ...] = (),
                 trend_steps: tuple[tuple[int, ...], ...] = _TREND_STEPS, table_changes: int = 0,
                 **port_kwargs: Any):
        if channels not in (2, 4):
            raise ValueError(f"a Fluke 190 Series II is simulated with 2 or 4 channels, not {channels!r}")
        if acquisition not in ("normal", "minmax"):
            raise ValueError(f"a simulated Series II acquires as 'normal' or 'minmax', not {acquisition!r}")
        if any(len(step) != 3 for step in trend_steps):
            raise ValueError("a simulated Series II's TrendPlot steps are 3 values each: min, max, average")
        super().__init__(meter_baud=meter_baud, mode=mode, **port_kwargs)
        shape = _SHAPES["fluke190" if channels == 4 else "fluke190-2ch"]
        self.channels = channels
        self.shape = shape
        self.acquisition = acquisition
        self.trend_steps = trend_steps         # its TrendPlot record, step by step
        self.unavailable = tuple(unavailable)       # display slots the meter has and fills with nothing
        self.table_changes = table_changes    # how many times its display slots move while it is read
        self._table_queries = 0                 # `QM` table queries it has answered so far
        self.identity = identity or shape["identity"]       # a caller can name it something else: the profile
        self.setup = _sim_2ch_bytes("qs_scope.bin") if channels == 2 else _setup_block()
        self.traces: tuple[int, ...] = shape["traces"]
        self.trend_traces: tuple[int, ...] = shape["trend_traces"]
        self.sources: tuple[int, ...] = shape["sources"]
        self.recording = channels == 2 and mode == "trend"  # IS bit 4: bench-verified on Fluke 190-202
        self.stopped_by: str | None = None                  # first QM/QW that stopped a live recording
        self.in_hold = False                    # IS bit 8: RS and HO set it, AT clears it
        self.clock = _CLOCK                     # in place of the 123 fake's recorded one
        self.baud_requests: list[int] = []      # every PC this meter was sent, and ignored
        self._screen_chunks: list[bytes] | None = None
        self.replay_count = 10                  # frames in the 100-frame replay ring buffer (190-202)
        self.replay_index = 0                   # 0 = live/newest, -1..-99 = historical frame in HOLD

    # ---- inside the meter --------------------------------------------------------------------------

    def _status_word(self) -> int:
        return _BASE_STATUS | (_RECORDING if self.recording else 0) | (_HOLD if self.in_hold else 0)

    def _stop(self) -> None:
        self._screen_chunks = None
        super()._stop()

    def _command(self, line: str) -> None:
        if self._screen_chunks is not None:
            cmd = line.strip()
            if cmd == "0":
                block = self._screen_chunks.pop(0)
                if not self._screen_chunks:
                    self._screen_chunks = None
                self._acknowledge(0)
                self._output += block
                return
            if cmd == "2":
                self._screen_chunks = None
                self._acknowledge(0)
                return
            self._screen_chunks = None
        super()._command(line)

    def _change_baud(self, baud: int) -> None:
        """`PC` is answered and does nothing: a Series II has one speed (p. 25). The acknowledge goes out as
        for any other command, so a link that asks by mistake hears that it was obeyed."""
        self._acknowledge(0)
        self.baud_requests.append(baud)

    def _note_query_during_recording(self, command: str) -> None:
        if self.recording:
            self.recording = False
            self.in_hold = True
            self.stopped_by = command

    def _execute(self, name: str, argument: str) -> bytes:
        """The 190 Series II's own command table; the return value is what follows the acknowledge.

        Everything not on it is refused as an illegal command, which is what the brief for this simulator
        rules. Worth knowing for the hardware pass: the 190 reference does document `CM` (p. 16), `GD` (p. 18),
        `SO` (p. 51), `TA` (p. 55) and `RP` (p. 46) for the family, and they are not on this table, so this
        simulated meter refuses commands a real one may well answer."""
        if name == "ID":
            return self.identity.encode("ascii", "replace") + b"\r"
        if name == "IS":
            return f"{self._status_word()}\r".encode("ascii")
        if name == "ST":
            word, self._error_word = self._error_word, 0
            return f"{word}\r".encode("ascii")
        if name == "CV" and self.channels == 2:
            return b"1993.0\r"
        if name == "QM":
            self._note_query_during_recording(f"QM {argument}".strip())
            return self._reading_table() if not argument else self._reading(argument)
        if name == "QW":
            self._note_query_during_recording(f"QW {argument}".strip())
            return self._waveform(argument)
        if name == "QS":
            if argument and not (self.channels == 2 and argument == "0"):
                raise _Rejected(1, _ILLEGAL)    # p. 40: QS answers the active setup (or QS 0 on 190-202)
            return self.setup
        if name == "QP":
            if self.channels == 2 and argument.upper() in ("0,12,B", "0,0", "0"):
                raw = _sim_2ch_bytes("qp_fbrle2d.bin")
                self._screen_chunks = _fbrle2d_chunks(raw)
                return f"{len(raw)},".encode("ascii")
            if argument not in ("0", "0,0"):
                raise _Rejected(1, _OUT_OF_RANGE)
            return _screen(320, 240)
        if name == "PS":
            self._block = bytearray()
        elif name == "SS":
            self.registers[_number(argument, _REGISTERS)] = self.setup
        elif name == "RS":
            self.setup = self._register_in(argument)
            self.in_hold = True                 # p. 48: after RS the meter is in HOLD
        elif name == "HO":
            self.in_hold = True
        elif name == "AT":
            self.in_hold = False
            self.replay_index = 0
        elif name == "TA" and self.channels == 2:
            pass
        elif name == "RP" and self.channels == 2:
            if not argument:
                return f"{self.replay_count},{self.replay_index}\r".encode("ascii")
            try:
                idx = int(argument)
            except ValueError as e:
                raise _Rejected(1, _BAD_FORMAT) from e
            if idx > 0 or idx < -99:
                raise _Rejected(1, _OUT_OF_RANGE)
            self.replay_index = idx
            self.in_hold = True
        elif name in ("AS", "DS", "RI"):
            self.in_hold = False                # not stated for a Series II; its display runs again after them
        elif name in ("GR", "GL"):
            self.keypad_locked = name == "GR"
        elif name == "RD":
            return f"{self.clock.year},{self.clock.month},{self.clock.day}\r".encode("ascii")
        elif name == "RT":
            return f"{self.clock.hour},{self.clock.minute},{self.clock.second}\r".encode("ascii")
        elif name in ("WD", "WT"):
            self._set_clock(name, argument)
        elif name == "PC":
            # Answered, and ignored: a Series II has one speed (p. 25). `_command` hands the number on to
            # `_change_baud`, which only acknowledges it and records that it was asked.
            if not argument.isdigit():
                raise _Rejected(1, _BAD_FORMAT)
        else:
            raise _Rejected(1, _ILLEGAL)
        return b""

    def _reading_table(self) -> bytes:
        """`QM` with no numbers (Syntax 1, p. 29): `<no>,<valid>,<source>,<unit>,<type>,<pres>,<resol>` for
        each reading the meter has. The source is the point of the display slots: MetriDeck names a reading R1
        to R4 and the meter says which input is in that slot.

        `table_changes` rotates the sources for every table query after the first, up to that many times, so a
        meter that changes its displays in the middle of an acquisition can be answered inconsistently on
        purpose."""
        if self.channels == 2 and self._in_dmm_mode():
            unit_code, type_code, rel_on = self._dmm_info()
            rel_valid = 1 if rel_on else 0
            return (
                f"11,1,5,{unit_code},{type_code},0,1.0E-3,"
                f"19,{rel_valid},5,{unit_code},{type_code},1,1.0E-3\r"
            ).encode("ascii")
        rotations = min(self._table_queries, self.table_changes)
        self._table_queries += 1
        sources = self.sources
        for _ in range(rotations):
            sources = sources[1:] + sources[:1]
        fields = [f"{number},{0 if number in self.unavailable else 1},{source},1,2,0,1.0E-3"
                  for number, source in zip(_READINGS, sources)]   # volt, rms, absolute, 1 mV
        if self.channels == 2 and self._cursors_enabled():
            src = self._cursor_source()
            fields.append(f"62,1,{src},1,0,1,80.00E-03")
            fields.append(f"72,1,{src},7,0,1,16.00E-06")
        return ",".join(fields).encode("ascii") + b"\r"

    def _in_dmm_mode(self) -> bool:
        try:
            nodes = {n.id: n.data for n in parse_setup(self.setup)}
        except Exception:
            return False
        return nodes.get(40) == b"\x02"

    def _dmm_info(self) -> tuple[int, int, bool]:
        try:
            nodes = {n.id: n.data for n in parse_setup(self.setup)}
            n67 = nodes.get(67, b"\x01\x03\x03\x01\x03")
            n60 = nodes.get(60, b"\x40")
            type_code = n67[0] if len(n67) >= 1 else 1
            unit_code = n67[1] if len(n67) >= 2 else 3
            rel_on = bool(n60 and (n60[0] & 0x80))
            return unit_code, type_code, rel_on
        except Exception:
            return 3, 1, False

    def _cursors_enabled(self) -> bool:
        try:
            nodes = {n.id: n.data for n in parse_setup(self.setup)}
        except Exception:
            return False
        data = nodes.get(70)
        return bool(data and (data[0] & 0x80))

    def _cursor_source(self) -> int:
        try:
            nodes = {n.id: n.data for n in parse_setup(self.setup)}
            data = nodes.get(70)
            if data and len(data) >= 3:
                return 2 if data[2] == 0x01 else 1
        except Exception:
            pass
        return 1

    def _reading(self, argument: str) -> bytes:
        """`QM <no>` (Syntax 2, p. 30): the value of one reading. A number the Series II's table does not have
        is refused as an illegal command - 13, which is where the 123's TrendPlot statistics live, among them
        - and so is a number that is not a number at all. A display slot the meter has and does not fill is
        refused as not available, which is acknowledge 2, the answer MetriDeck reads as "no value here"."""
        if not argument.isdigit():
            raise _Rejected(1, _ILLEGAL)
        num = int(argument)
        if self.channels == 2 and self._in_dmm_mode():
            _, _, rel_on = self._dmm_info()
            if num == 11:
                return b"10.5E+00\r"
            if num == 19:
                if not rel_on:
                    raise _Rejected(2, 0)
                return b"0.5E+00\r"
            raise _Rejected(2, 0)
        if self.channels == 2 and num in (62, 72) and self._cursors_enabled():
            return b"-2.60E+00\r" if num == 62 else b"2.400E-03\r"
        if num not in _READINGS:
            raise _Rejected(1, _ILLEGAL)
        if num in self.unavailable:
            raise _Rejected(2, 0)
        value = float(_READINGS.index(num) + 1)
        return f"{value:.1f}E+00\r".encode("ascii")

    def _waveform(self, argument: str) -> bytes:
        """`QW <trace>[,V|S]` (p. 41): both blocks, the administration block alone, or the samples alone.

        A scope trace is 16-bit single values when the meter acquires normally and an 8-bit min/max pair every
        other time (p. 41); a TrendPlot record is 16-bit min/max/average triplets. While TrendPlot is off the
        TrendPlot trace numbers answer the meter's present trace, with its TrendPlot flag clear: the reference
        does not say what a Series II answers for a record it has not made, and the flag is all the caller
        reads."""
        number, _, modifier = argument.partition(",")
        if not number.isdigit() or int(number) not in self.traces or modifier not in ("", "S", "s", "V", "v"):
            raise _Rejected(1, _ILLEGAL)
        trace, only = int(number), modifier.upper()
        in_trend = self.mode in ("trend", "trend_stopped")
        if self.channels == 2:
            if trace in self.trend_traces and not in_trend:
                raise _Rejected(2, 0)           # bench-verified on 190-202: QW 11/21 refused in scope mode
            if trace not in self.trend_traces and in_trend:
                raise _Rejected(2, 0)           # bench-verified on 190-202: QW 10/20 refused in TrendPlot
        trend = trace in self.trend_traces and in_trend
        admin = _admin(2 if trend else 1, (10, -5), (-2, -4))         # 200 us between samples
        if only == "S":
            return _block(144, admin, 2) + b"\r"
        samples = _trend_samples(self.trend_steps) if trend else _scope_samples(self.acquisition)
        if only == "V":
            return _block(129, samples, 4) + b"\r"
        return _block(144, admin, 2) + b"," + _block(129, samples, 4) + b"\r"

    def _register_in(self, argument: str) -> bytes:
        """A stored setup this meter has. An empty register refuses as a recorded 123 refused one: acknowledge
        2 with an error word that says nothing."""
        if not argument.isdigit():
            raise _Rejected(1, _BAD_FORMAT)
        register = int(argument)
        if register not in _REGISTERS or register not in self.registers:
            raise _Rejected(2, 0)
        return self.registers[register]


def fake_link(*, model: str = "fluke190", mode: str = "scope", identify: bool = True,
              profile: FlukeProfile | None = None, **port_kwargs: Any) -> SerialLink:
    """An open `SerialLink` to a simulated Fluke 190 Series II (`identify=False`: opened without speaking to
    it). `model` picks both the simulated meter and the profile that drives it, so a two-channel meter is
    reached by `model="fluke190-2ch"` exactly as a four-channel one is by `model="fluke190"`."""
    if model not in _SHAPES:
        raise ValueError(f"no Fluke 190 Series II is simulated as {model!r}; "
                         f"choose {', '.join(repr(name) for name in _SHAPES)}")
    port = FakeFluke190Port(channels=2 if model.endswith("2ch") else 4, mode=mode, **port_kwargs)
    link = SerialLink(port.port, profile=profile or _SHAPES[model]["profile"],
                      open_port=lambda *args, **kwargs: port)
    link.open(identify=identify)
    return link
