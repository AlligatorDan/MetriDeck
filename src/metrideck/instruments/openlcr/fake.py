"""Deterministic physical DUT models and in-process `FakeLCRLink` simulator."""
from __future__ import annotations

import math
import struct
import threading
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Iterable

from ...errors import DsoError, ProtocolError
from .driver import OpenLCR
from .protocol import (
    HIST_BEGIN,
    HIST_END,
    HIST_HEADER,
    LOG_BEGIN,
    LOG_END,
    MATCH_BEGIN,
    MATCH_END,
    MATCH_HEADER,
    MEAS_HEADER,
    SUPPORTED_BIAS_THRESHOLDS,
    SUPPORTED_CIRCUITS,
    SUPPORTED_FREQUENCIES,
    SUPPORTED_FUNCS,
    SUPPORTED_HIST_SPANS,
    SUPPORTED_KEYS,
    SUPPORTED_LEVELS,
    SUPPORTED_RANGES,
    SUPPORTED_SECS,
    SUPPORTED_SPEEDS,
    LcrIdentity,
    LcrReading,
    OpenLcrError,
    format_meas_row,
    parse_idn,
)

_DEFAULT_IDN = "FNIRSI,LC1020E,0,OpenLCR v1.1.2"
_HELP = ("HELP? *IDN? *CLS *OPC? READ? MEAS? MEAS:NEXT? MEAS:STAB? MEAS:HEAD? FREQ? FREQ FREQ:AUTO? FREQ:AUTO LEV? LEV "
         "LEV:AUTO? LEV:AUTO BIAS? BIAS BIAS:AUTO? BIAS:AUTO BIAS:FROM? BIAS:FROM SPEED? SPEED RANGE? RANGE AUTO:ALL FUNC? "
         "FUNC SEC? SEC CIRC? CIRC STREAM? STREAM REC? REC LOG? LOG:CLEAR SORT:COUNT? SORT:CLEAR MATCH:LIST? MATCH:CLEAR "
         "HIST? KEY KEY? SCREEN? SCREEN:DIFF? DISP:HOME SYST:ERR? SYST:INFO? SYST:USB? SYST:UART? SYST:REBOOT MEM? MEM:W "
         "CAL:DUMP? FW:BEGIN? FW:DATA? FW:END? FW:APPLY")      # word for word from a v1.1.2; one that is not simulated says so
_HOLD_ERR_CODE = -221
_HOLD_ERR_MSG = "not measuring (HOLD, ESR meter, sweep or calibration)"
_FREQ_TOKEN_TO_HZ = {
    "100": 100,
    "120": 120,
    "1K": 1000,
    "10K": 10000,
    "100K": 100000,
}


class SimulatedDut(ABC):
    """Base class for simulated components connected to `FakeLCRLink`."""

    @abstractmethod
    def measure(
        self,
        *,
        freq_hz: int,
        level_v: float,
        bias: bool,
        func: str,
        sec: str,
        circuit: str,
        range_mode: str,
        t_s: float,
    ) -> LcrReading:
        """Compute one deterministic `LcrReading` at the active meter settings."""


def _solve_secondary(sec: str, *, r: float, x: float, theta_deg: float, default_sec: str) -> tuple[str, float, str]:
    chosen = default_sec if sec == "AUTO" else sec
    if chosen == "ESR":
        return "ESR", r, "Ohm"
    if chosen == "D":
        d_val = (r / abs(x)) if x != 0.0 else 0.0
        return "D", d_val, ""
    if chosen == "Q":
        q_val = (abs(x) / r) if r > 0.0 else 0.0
        return "Q", q_val, ""
    if chosen == "THETA":
        return "THETA", theta_deg, "deg"
    if chosen == "X":
        return "X", x, "Ohm"
    return "ESR", r, "Ohm"


def _effective_series_or_parallel(r_s: float, x_s: float, w: float, circuit: str) -> tuple[float, float, float, float]:
    """Return `(r_eff, c_eff, l_eff, z_ohm)` for series or parallel equivalent model."""
    z_sq = r_s * r_s + x_s * x_s
    z_ohm = math.sqrt(z_sq)
    if circuit == "PAR":
        g = r_s / z_sq if z_sq > 0.0 else 0.0
        b = -x_s / z_sq if z_sq > 0.0 else 0.0
        r_eff = (1.0 / g) if g > 0.0 else 1e12
        c_eff = (b / w) if w > 0.0 else 0.0
        l_eff = (-1.0 / (w * b)) if (w > 0.0 and b < 0.0) else (x_s / w if w > 0.0 else 0.0)
        return r_eff, c_eff, l_eff, z_ohm
    r_eff = r_s
    c_eff = (-1.0 / (w * x_s)) if (w > 0.0 and x_s < 0.0) else 0.0
    l_eff = (x_s / w) if w > 0.0 else 0.0
    return r_eff, c_eff, l_eff, z_ohm


class CapacitorDut(SimulatedDut):
    """Realistic series-RLC capacitor model (capacitance + ESR + ESL)."""

    def __init__(
        self,
        capacitance_f: float = 100e-6,
        esr_ohm: float = 0.45,
        esl_h: float = 20e-9,
    ):
        self.capacitance_f = float(capacitance_f)
        self.esr_ohm = float(esr_ohm)
        self.esl_h = float(esl_h)

    def measure(
        self,
        *,
        freq_hz: int,
        level_v: float,
        bias: bool,
        func: str,
        sec: str,
        circuit: str,
        range_mode: str,
        t_s: float,
    ) -> LcrReading:
        w = 2.0 * math.pi * float(freq_hz)
        x_s = w * self.esl_h - (1.0 / (w * self.capacitance_f))
        r_s = self.esr_ohm
        theta_deg = math.degrees(math.atan2(x_s, r_s))
        r_eff, c_eff, l_eff, z_ohm = _effective_series_or_parallel(r_s, x_s, w, circuit)

        chosen_func = ("L" if x_s > 0.0 else "C") if func == "AUTO" else func
        if chosen_func == "C":
            val, unit = c_eff, "F"
        elif chosen_func == "R":
            val, unit = r_eff, "Ohm"
        elif chosen_func == "L":
            val, unit = l_eff, "H"
        else:
            val, unit = z_ohm, "Ohm"

        sec_param, sec_val, sec_unit = _solve_secondary(
            sec, r=r_s, x=x_s, theta_deg=theta_deg, default_sec="D"
        )
        return LcrReading(
            t_s=t_s,
            freq_hz=freq_hz,
            state="stable",
            param=chosen_func,
            value=val,
            unit=unit,
            sec_param=sec_param,
            sec_value=sec_val,
            sec_unit=sec_unit,
            z_ohm=z_ohm,
            theta_deg=theta_deg,
        )


class ResistorDut(SimulatedDut):
    """Resistor model with small parasitic series inductance."""

    def __init__(self, resistance_ohm: float = 10.1858, inductance_h: float = 1e-7):
        self.resistance_ohm = float(resistance_ohm)
        self.inductance_h = float(inductance_h)

    def measure(
        self,
        *,
        freq_hz: int,
        level_v: float,
        bias: bool,
        func: str,
        sec: str,
        circuit: str,
        range_mode: str,
        t_s: float,
    ) -> LcrReading:
        w = 2.0 * math.pi * float(freq_hz)
        x_s = w * self.inductance_h
        r_s = self.resistance_ohm
        theta_deg = math.degrees(math.atan2(x_s, r_s))
        r_eff, c_eff, l_eff, z_ohm = _effective_series_or_parallel(r_s, x_s, w, circuit)

        chosen_func = "R" if func == "AUTO" else func
        if chosen_func == "R":
            val, unit = r_eff, "Ohm"
        elif chosen_func == "L":
            val, unit = l_eff, "H"
        elif chosen_func == "C":
            val, unit = c_eff, "F"
        else:
            val, unit = z_ohm, "Ohm"

        sec_param, sec_val, sec_unit = _solve_secondary(
            sec, r=r_s, x=x_s, theta_deg=theta_deg, default_sec="ESR"
        )
        return LcrReading(
            t_s=t_s,
            freq_hz=freq_hz,
            state="stable",
            param=chosen_func,
            value=val,
            unit=unit,
            sec_param=sec_param,
            sec_value=sec_val,
            sec_unit=sec_unit,
            z_ohm=z_ohm,
            theta_deg=theta_deg,
        )


class InductorDut(SimulatedDut):
    """Inductor model with DC series resistance (DCR)."""

    def __init__(self, inductance_h: float = 100e-6, dcr_ohm: float = 0.8):
        self.inductance_h = float(inductance_h)
        self.dcr_ohm = float(dcr_ohm)

    def measure(
        self,
        *,
        freq_hz: int,
        level_v: float,
        bias: bool,
        func: str,
        sec: str,
        circuit: str,
        range_mode: str,
        t_s: float,
    ) -> LcrReading:
        w = 2.0 * math.pi * float(freq_hz)
        x_s = w * self.inductance_h
        r_s = self.dcr_ohm
        theta_deg = math.degrees(math.atan2(x_s, r_s))
        r_eff, c_eff, l_eff, z_ohm = _effective_series_or_parallel(r_s, x_s, w, circuit)

        chosen_func = "L" if func == "AUTO" else func
        if chosen_func == "L":
            val, unit = l_eff, "H"
        elif chosen_func == "R":
            val, unit = r_eff, "Ohm"
        elif chosen_func == "C":
            val, unit = c_eff, "F"
        else:
            val, unit = z_ohm, "Ohm"

        sec_param, sec_val, sec_unit = _solve_secondary(
            sec, r=r_s, x=x_s, theta_deg=theta_deg, default_sec="Q"
        )
        return LcrReading(
            t_s=t_s,
            freq_hz=freq_hz,
            state="stable",
            param=chosen_func,
            value=val,
            unit=unit,
            sec_param=sec_param,
            sec_value=sec_val,
            sec_unit=sec_unit,
            z_ohm=z_ohm,
            theta_deg=theta_deg,
        )


class OpenFixtureDut(SimulatedDut):
    """Open test fixture producing `state='open'` and invalid `9.91e+37` sentinel numbers."""

    def measure(
        self,
        *,
        freq_hz: int,
        level_v: float,
        bias: bool,
        func: str,
        sec: str,
        circuit: str,
        range_mode: str,
        t_s: float,
    ) -> LcrReading:
        chosen_func = "Z" if func == "AUTO" else func
        unit = {"R": "Ohm", "Z": "Ohm", "C": "F", "L": "H"}.get(chosen_func, "Ohm")
        chosen_sec = "ESR" if sec == "AUTO" else sec
        sec_unit = {"ESR": "Ohm", "X": "Ohm", "THETA": "deg"}.get(chosen_sec, "")
        return LcrReading(
            t_s=t_s,
            freq_hz=freq_hz,
            state="open",
            param=chosen_func,
            value=None,
            unit=unit,
            sec_param=chosen_sec,
            sec_value=None,
            sec_unit=sec_unit,
            z_ohm=None,
            theta_deg=None,
        )


def _build_rgb565_bmp(width: int = 320, height: int = 240) -> bytes:
    """Build a valid top-down 320x240 RGB565 BMP matching OpenLCR `SCREEN?` (153,666 bytes)."""
    pixel_bytes = width * height * 2
    header_size = 14 + 40 + 12  # BITMAPFILEHEADER + BITMAPINFOHEADER + 3 RGB565 bitfield masks
    file_size = header_size + pixel_bytes
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, header_size)
    info_header = struct.pack(
        "<IIIHHIIIIII",
        40,             # biSize
        width,          # biWidth
        (1 << 32) - height,  # biHeight = -height (top-down) in unsigned 32-bit pack
        1,              # biPlanes
        16,             # biBitCount
        3,              # biCompression = BI_BITFIELDS
        pixel_bytes,    # biSizeImage
        2835,           # biXPelsPerMeter
        2835,           # biYPelsPerMeter
        0,              # biClrUsed
        0,              # biClrImportant
    )
    masks = struct.pack("<III", 0xF800, 0x07E0, 0x001F)
    pixels = b"\x00\x00" * (width * height)
    return file_header + info_header + masks + pixels


class FakeLCRLink:
    """In-process deterministic simulation of the FNIRSI LC1020E OpenLCR protocol."""

    def __init__(self, dut: SimulatedDut | None = None):
        self._identity: LcrIdentity = parse_idn(_DEFAULT_IDN)
        self._dut: SimulatedDut = dut if dut is not None else CapacitorDut()
        self._dut_queue: deque[SimulatedDut] = deque()
        self._lock = threading.RLock()
        self._closed = False
        self._t_s = 100.0

        # Active meter configuration
        self.freq_hz: int = 1000
        self.freq_auto: bool = True
        self.level_v: float = 0.3
        self.level_auto: bool = True
        self.speed: str = "MED"
        self.func: str = "AUTO"
        self.sec: str = "AUTO"
        self.circuit: str = "AUTO"
        self.range_mode: str = "AUTO"
        self.bias: bool = False
        self.bias_auto: bool = False
        self.bias_from: str = "1e-5"

        self.stream_enabled: bool = False
        self.rec_enabled: bool = False
        self.force_hold: bool = False
        self._last_err: tuple[int, str] = (0, "No error")

        self.log_rows: list[LcrReading] = []
        self.match_rows: list[str] = []
        self.hist_rows: list[str] = []

    @property
    def identity(self) -> LcrIdentity:
        return self._identity

    def set_dut(self, dut: SimulatedDut) -> None:
        """Replace the active DUT and clear any queued DUT transitions."""
        with self._lock:
            self._dut_queue.clear()
            self._dut = dut

    def queue_duts(self, duts: Iterable[SimulatedDut]) -> None:
        """Queue a deterministic sequence of DUTs popped one per measurement query."""
        with self._lock:
            self._dut_queue.extend(duts)

    def _require_open(self) -> None:
        if self._closed:
            raise DsoError("FakeLCRLink is closed")

    def _set_err(self, code: int, msg: str) -> None:
        self._last_err = (code, msg)

    def _next_reading(self) -> LcrReading:
        if self._dut_queue:
            self._dut = self._dut_queue.popleft()
        self._t_s += 0.25
        reading = self._dut.measure(
            freq_hz=self.freq_hz,
            level_v=self.level_v,
            bias=self.bias,
            func=self.func,
            sec=self.sec,
            circuit=self.circuit,
            range_mode=self.range_mode,
            t_s=self._t_s,
        )
        if self.bias_auto:                              # on for a large capacitor only, and seen in the next reading
            self.bias = reading.param == "C" and reading.value is not None and reading.value >= float(self.bias_from)
            self._lower_level_for_bias()
        if self.rec_enabled and reading.is_stable:
            self.log_rows.append(reading)
        return reading

    def _lower_level_for_bias(self) -> None:
        if self.bias and math.isclose(self.level_v, 0.6, abs_tol=1e-6):
            self.level_v = 0.3

    def _execute(self, cmd: str, *, allow_query: bool) -> str | None:
        self._require_open()
        text = cmd.strip()
        if not text:
            raise ValueError("command cannot be empty")
        parts = text.split(None, 1)
        head = parts[0].upper()
        arg = parts[1].strip() if len(parts) > 1 else None

        if head == "*IDN?":
            return self._identity.raw
        if head == "*OPC?":
            return "1"
        if head == "*CLS":
            self._last_err = (0, "No error")
            return None
        if head == "SYST:ERR?":
            code, msg = self._last_err
            self._last_err = (0, "No error")
            return f"{code},{msg}"
        if head == "MEAS:HEAD?":
            return MEAS_HEADER
        if head == "HELP?":
            return _HELP
        if head == "SYST:UART?":
            return "115200,0,0,0"
        if head in ("MEAS?", "MEAS:NEXT?", "MEAS:STAB?"):
            if self.force_hold:
                self._set_err(_HOLD_ERR_CODE, _HOLD_ERR_MSG)
                return f"ERR {_HOLD_ERR_CODE},{_HOLD_ERR_MSG}"
            return format_meas_row(self._next_reading())
        if head == "READ?":
            if self.force_hold:
                self._set_err(_HOLD_ERR_CODE, _HOLD_ERR_MSG)
                return f"ERR {_HOLD_ERR_CODE},{_HOLD_ERR_MSG}"
            r = self._next_reading()
            def _fmt(v: float | None) -> str:
                return "9.91e+37" if v is None else f"{v:.5e}"
            return f"{_fmt(r.value)},{_fmt(r.sec_value)},{_fmt(r.z_ohm)},{_fmt(r.theta_deg)},{1 if r.is_stable else 0}"

        # Configuration queries
        if head == "FREQ?":
            return str(self.freq_hz)
        if head == "FREQ:AUTO?":
            return "1" if self.freq_auto else "0"
        if head == "LEV?":
            return f"{self.level_v:g}"
        if head == "LEV:AUTO?":
            return "1" if self.level_auto else "0"
        if head == "SPEED?":
            return self.speed
        if head == "FUNC?":
            return self.func
        if head == "SEC?":
            return self.sec
        if head == "CIRC?":
            return self.circuit
        if head == "RANGE?":
            return self.range_mode
        if head == "BIAS?":
            return "1" if self.bias else "0"
        if head == "BIAS:AUTO?":
            return "1" if self.bias_auto else "0"
        if head == "BIAS:FROM?":
            return self.bias_from
        if head == "STREAM?":
            return "1" if self.stream_enabled else "0"
        if head == "REC?":
            return "1" if self.rec_enabled else "0"
        if head == "SORT:COUNT?":
            return "0,0,0,0,0,0,0,0"
        if head == "KEY?":
            return "0"

        # Setters
        if head == "FREQ":
            self._handle_set_freq(arg)
            return None
        if head == "FREQ:AUTO":
            self._handle_set_bool("freq_auto", arg)
            return None
        if head == "LEV":
            self._handle_set_level(arg)
            return None
        if head == "LEV:AUTO":
            self._handle_set_bool("level_auto", arg)
            return None
        if head == "SPEED":
            self._handle_set_enum("speed", arg, SUPPORTED_SPEEDS)
            return None
        if head == "FUNC":
            self._handle_set_enum("func", arg, SUPPORTED_FUNCS)
            return None
        if head == "SEC":
            self._handle_set_enum("sec", arg, SUPPORTED_SECS)
            return None
        if head == "CIRC":
            self._handle_set_enum("circuit", arg, SUPPORTED_CIRCUITS)
            return None
        if head == "RANGE":
            self._handle_set_enum("range_mode", arg, SUPPORTED_RANGES)
            return None
        if head == "BIAS":
            self._handle_set_bias(arg)
            return None
        if head == "BIAS:AUTO":
            self._handle_set_bool("bias_auto", arg)
            return None
        if head == "BIAS:FROM":
            self._handle_set_bias_from(arg)
            return None
        if head == "AUTO:ALL":
            self.freq_auto = True
            self.level_auto = True
            self.bias_auto = True
            self.speed = "AUTO"
            self.func = "AUTO"
            self.sec = "AUTO"
            self.circuit = "AUTO"
            self.range_mode = "AUTO"
            return None
        if head == "STREAM":
            self._handle_set_bool("stream_enabled", arg)
            return None
        if head == "REC":
            self._handle_set_bool("rec_enabled", arg)
            return None
        if head == "LOG:CLEAR":
            self.log_rows.clear()
            return None
        if head == "SORT:CLEAR":
            return None
        if head == "MATCH:CLEAR":
            self.match_rows.clear()
            return None
        if head == "DISP:HOME":
            return None
        if head == "KEY":
            if arg is None:
                self._set_err(-109, "missing parameter")
                return None
            key_name = arg.split()[0].upper()
            if key_name not in SUPPORTED_KEYS:
                self._set_err(-224, f"unknown key {key_name}")
            return None

        if head in _HELP.split():
            raise OpenLcrError(None, f"the simulated LC1020E does not do {head}: try it on the meter")
        self._set_err(-113, "undefined command")
        if allow_query and head.endswith("?"):
            return "ERR -113,undefined command"
        return None

    def _handle_set_bool(self, attr: str, arg: str | None) -> None:
        if arg is None:
            self._set_err(-109, "missing parameter")
            return
        if arg not in ("0", "1"):
            self._set_err(-224, f"illegal boolean parameter {arg!r}")
            return
        setattr(self, attr, arg == "1")

    def _handle_set_enum(self, attr: str, arg: str | None, allowed: tuple[str, ...]) -> None:
        if arg is None:
            self._set_err(-109, "missing parameter")
            return
        token = arg.upper()
        if token not in allowed:
            self._set_err(-224, f"illegal parameter value {arg!r}")
            return
        setattr(self, attr, token)

    def _handle_set_freq(self, arg: str | None) -> None:
        if arg is None:
            self._set_err(-109, "missing parameter")
            return
        token = arg.upper()
        if token == "AUTO":
            self.freq_auto = True
            return
        if token in _FREQ_TOKEN_TO_HZ:
            self.freq_hz = _FREQ_TOKEN_TO_HZ[token]
            self.freq_auto = False
            return
        if token.isdigit() and int(token) > 0:
            hz = int(token)
            self.freq_hz = min(SUPPORTED_FREQUENCIES, key=lambda f: (abs(f - hz), f))
            self.freq_auto = False
            return
        self._set_err(-224, f"illegal frequency value {arg!r}")

    def _handle_set_level(self, arg: str | None) -> None:
        if arg is None:
            self._set_err(-109, "missing parameter")
            return
        token = arg.upper()
        if token == "AUTO":
            self.level_auto = True
            return
        try:
            num = float(token)
        except ValueError:
            self._set_err(-224, f"illegal level value {arg!r}")
            return
        matched = next((v for v in SUPPORTED_LEVELS if math.isclose(num, v, abs_tol=1e-6)), None)
        if matched is None:
            self._set_err(-224, f"illegal level value {arg!r}")
            return
        if self.bias and math.isclose(matched, 0.6, abs_tol=1e-6):
            self._set_err(-221, "0.6 V is not available with bias")
            return
        self.level_v = matched
        self.level_auto = False

    def _handle_set_bias(self, arg: str | None) -> None:
        if arg is None:
            self._set_err(-109, "missing parameter")
            return
        token = arg.upper()
        if token == "AUTO":
            self.bias_auto, self.bias = True, False     # until it has seen what is connected
            return
        if token not in ("0", "1"):
            self._set_err(-224, f"illegal bias value {arg!r}")
            return
        self.bias_auto = False
        self.bias = token == "1"
        self._lower_level_for_bias()

    def _handle_set_bias_from(self, arg: str | None) -> None:
        if arg is None:
            self._set_err(-109, "missing parameter")
            return
        token = arg.lower()
        if token not in SUPPORTED_BIAS_THRESHOLDS:
            self._set_err(-224, f"illegal bias threshold {arg!r}")
            return
        self.bias_from = token

    def query(self, cmd: str, timeout_s: float | None = None) -> str:
        with self._lock:
            reply = self._execute(cmd, allow_query=True)
            if reply is None:
                raise ProtocolError(f"command {cmd!r} is not a query")
            return reply

    def write(self, cmd: str) -> None:
        with self._lock:
            self._execute(cmd, allow_query=False)

    def read_screen_bmp(self, timeout_s: float = 10.0) -> bytes:
        with self._lock:
            self._require_open()
            return _build_rgb565_bmp()

    def read_framed_block(
        self,
        cmd: str,
        begin_marker: str,
        end_marker: str,
        timeout_s: float = 10.0,
    ) -> list[str]:
        with self._lock:
            self._require_open()
            parts = cmd.strip().split(None, 1)
            head = parts[0].upper()
            arg = parts[1].strip().upper() if len(parts) > 1 else None

            if head == "LOG?" and begin_marker == LOG_BEGIN and end_marker == LOG_END:
                if not self.log_rows:
                    return []
                return [MEAS_HEADER, *(format_meas_row(r) for r in self.log_rows)]

            if head == "MATCH:LIST?" and begin_marker == MATCH_BEGIN and end_marker == MATCH_END:
                if not self.match_rows:
                    return []
                return [MATCH_HEADER, *self.match_rows]

            if head == "HIST?" and begin_marker == HIST_BEGIN and end_marker == HIST_END:
                if arg is not None and arg not in SUPPORTED_HIST_SPANS:
                    self._set_err(-224, f"invalid HIST span {arg!r}")
                    raise OpenLcrError(-224, f"invalid HIST span {arg!r}")
                if not self.hist_rows:
                    return []
                return [HIST_HEADER, *self.hist_rows]

            self._set_err(-113, f"undefined block query {cmd!r}")
            raise OpenLcrError(-113, f"undefined block query {cmd!r}")

    def close(self) -> None:
        with self._lock:
            self._closed = True


def FakeLCR(dut: SimulatedDut | None = None) -> OpenLCR:
    """Create an `OpenLCR` client backed by an in-process `FakeLCRLink`."""
    return OpenLCR(FakeLCRLink(dut=dut))
