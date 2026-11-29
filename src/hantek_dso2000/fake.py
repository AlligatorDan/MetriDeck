"""FakeTransport: a simulated DSO2D15 that speaks the same SCPI/USB protocol as the real unit.

It reproduces the quirks probed on hardware (docs/hardware-notes.md): illegal values are ignored,
some values clamp/snap, writes can be dropped, unknown queries time out, SINGle stops the scope
and AUTO does not restart it.
"""
from __future__ import annotations

import re
import time

import numpy as np

from . import hardware as hw
from .errors import ScopeTimeout
from .features import FEATURES, LEVEL_SOURCE, Setting
from .scpi import canon

_FEAT_BY_CANON = {canon(r.header): r for r in FEATURES.values() if r.index is None}
_INDEXED: dict[str, list[Setting]] = {}
for _r in FEATURES.values():
    if _r.index is not None:
        _INDEXED.setdefault(canon(_r.header), []).append(_r)


_DEPTH = canon(":DDS:MODE:DEPThordeviation")
_LEVEL_SOURCE = {canon(lv): canon(src) for lv, src in LEVEL_SOURCE.items()}
FEATURES_BY_CANON_DEFAULT = {canon(r.header): r.default for r in FEATURES.values() if r.index is None}


def _short(token: str) -> str:
    """SCPI short form of a mixed-case token: 'CHANnel1' -> 'CHAN1', 'PULSe' -> 'PULS'."""
    return "".join(c for c in token if not c.islower())


def _feature_value(row: Setting, arg: str) -> str | None:
    """The reply the unit would store for a write of `arg`, or None if it ignores the write."""
    a = arg.strip()
    if row.kind == "enum":
        for token in row.tokens.values():
            if a.upper() in (token.upper(), _short(token).upper()):
                return token
        return None
    if row.kind in ("bool01", "boolonoff"):
        b = _bool(a)
        if b is None:
            return None
        return ("1" if b else "0") if row.kind == "bool01" else ("ON" if b else "OFF")
    if row.kind == "text":
        parts = [x.strip().upper() for x in a.split(",")]
        return ",".join(parts) if 1 <= len(parts) <= 2 and all(x in ("H", "L", "X") for x in parts) else None
    v = _num(a)
    if v is None:
        return None
    if row.legal is not None and v not in row.legal:
        return None
    if not row.lo <= v <= row.hi:
        if not row.clamp:
            return None
        v = min(max(v, row.lo), row.hi)
    if row.kind == "int":
        return str(int(round(v)))
    d = row.default                     # reply in the unit's own format for this setting
    if "e" in d.lower():
        return f"{v:.6e}"
    if "." in d:
        return f"{v:.{len(d.split('.')[1])}f}"
    return f"{v:g}"

def _bool(arg: str) -> bool | None:
    a = arg.strip().upper()
    if a in ("1", "ON"):
        return True
    if a in ("0", "OFF"):
        return False
    return None


def _num(arg: str) -> float | None:
    try:
        return float(arg)
    except ValueError:
        return None


def _snap(value: float, step: float) -> float:
    n = int(value / step * (1 + 1e-12))  # truncate toward zero, like the real unit
    return round(n * step, 6)


def _member(value: float, legal) -> float | None:
    for v in legal:
        if abs(value - v) <= abs(v) * 1e-6:
            return v
    return None


class FakeTransport:
    """Simulated scope. `state` holds canonical keys like 'CHAN1:SCAL' -> python values."""

    def __init__(self, seed: int = 0, hang: bool = False):
        self.seed = seed
        self.hang = hang
        self.timeout_ms = 3000
        self.drop_writes = 0          # drop the next N setting writes (simulates ignored writes)
        self.closed = False
        self._out: list[bytes] = []
        self.log: list[str] = []      # every command written, in order
        self.feat: dict[str, str] = {(canon(r.header) if r.index is None else f"{canon(r.header)}#{r.index}"): r.default
                                     for r in FEATURES.values()}
        # AM depth and FM deviation share one command but are stored separately by the unit
        self.feat.update({f"{_DEPTH}@AM": "100", f"{_DEPTH}@FM": "500"})
        self.arb: dict[int, np.ndarray] = {}   # ARB slot -> 4096 uploaded codes
        self.depth = hw.POINTS_PER_CHANNEL     # :ACQuire:POINts
        self.glitches: list[tuple[float, float]] = []   # (s from trigger, width s): CH1 inverted there
        self.delay_per_packet = 0.0            # seconds slept before each data packet (timeout tests)
        self.fail_at_packet: int | None = None  # raise ScopeTimeout once, at this packet of a transfer
        self.stale_points_next = False         # serve one frame at the default depth (a stale frame)
        # an abandoned transfer and a depth change (probe 10, docs/hardware-notes.md s.8): the old transfer's
        # packets keep coming until it ends, but a run-cycle before that leaves only empty packets (`jammed`).
        # Setting that transfer's own depth again and run-cycling resumes it at its cursor. Reopening USB
        # changes nothing here.
        self.jammed = False
        self._xfer_depth: int | None = None    # the depth the current (or abandoned) transfer started at
        self.state: dict[str, object] = {
            "CHAN1:DISP": True, "CHAN1:SCAL": 10.0, "CHAN1:OFFS": 0.0, "CHAN1:COUP": "DC", "CHAN1:PROB": 1.0,
            "CHAN2:DISP": False, "CHAN2:SCAL": 5.0, "CHAN2:OFFS": -10.0, "CHAN2:COUP": "DC", "CHAN2:PROB": 1.0,
            "TIM:SCAL": 5e-3, "TIM:POS": 0.0,
            "TRIG:SWE": "AUTO", "TRIG:EDG:SOUR": "CHANnel1", "TRIG:EDG:LEV": 0.0, "TRIG:EDG:SLOP": "RISIng",
            "MEAS:ENAB": True,
            "DDS:SWIT": False, "DDS:TYPE": "RAMP", "DDS:FREQ": 1e6, "DDS:AMP": 0.8, "DDS:OFFS": 0.0, "DDS:DUTY": 50.0,
            "RUNN": True,
        }

    # ---- Transport protocol -------------------------------------------------------------
    def write(self, cmd: str) -> None:
        if self.hang:
            raise ScopeTimeout("fake scope is hanging")
        cmd = cmd.strip()
        self.log.append(cmd)
        head, _, arg = cmd.partition(" ")
        if head.endswith("?"):
            reply = self._query(canon(head[:-1]), arg.strip())
            if reply is not None:
                self._out.append(reply if isinstance(reply, bytes) else (reply + "\n").encode())
            return
        if self.drop_writes > 0:
            self.drop_writes -= 1
            return
        key = canon(head)
        if key == "TRIG:FORC":                        # releases one frame while waiting; keeps running
            self._forced = True
            return
        was_running = bool(self.state["RUNN"])
        self._set(key, arg.strip())
        self._ensure_wave_state()
        if key == "RUNN":
            if was_running and not self.state["RUNN"] and self._frame is None:
                self._frame = self._generate()       # freeze what's on screen
            elif not was_running and self.state["RUNN"]:
                self._run_cycled()
                self.empty_packets += 1               # new acquisition not ready yet
                self._stale_next = False
                self._forced = False                  # a restart re-arms: a forced frame is gone
        elif key == "TRIG:SWE" and self.state["TRIG:SWE"] == "SINGle" and not self.state["RUNN"]:
            self._frame = self._generate()            # the single shot that just happened
        elif key != "ACQ:POIN":
            self._stale_next = True                   # next frame still shows the old settings
        # (a depth change: the next new transfer is at the new depth, an unfinished one carries on)

    def write_raw(self, data: bytes) -> None:
        """Binary writes: only the ARB upload. A block that isn't exactly 4096 points hangs, like the real scope."""
        if self.hang:
            raise ScopeTimeout("fake scope is hanging")
        head = b":DDS:ARB:DAC16:BIN #"
        if not data.startswith(head):
            self.write(data.decode("ascii", errors="replace"))
            return
        nd = int(data[len(head):len(head) + 1])
        size = int(data[len(head) + 1:len(head) + 1 + nd])
        payload = data[len(head) + 1 + nd:]
        if size != 8192 or len(payload) != 8192:
            self.hang = True
            return
        slot = str(self.state["DDS:TYPE"])
        if slot.startswith("ARB"):
            self.arb[int(slot[3])] = np.frombuffer(payload, "<u2").copy()

    def read_raw(self) -> bytes:
        if self.hang or not self._out:
            raise ScopeTimeout(f"scope did not answer within {self.timeout_ms} ms")
        return self._out.pop(0)

    def query(self, cmd: str) -> str:
        self.write(cmd)
        return self.read_raw().decode("ascii", errors="replace").strip()

    def close(self) -> None:
        """Close the session. The fake's unit keeps an unfinished transfer and a jam across a reopen (as in
        probe 10 B/D; a reopen sometimes coincided with recovery on the bench, which isn't modelled). The same object may be handed out again (a factory that reopens sets `closed = False`)."""
        self.closed = True

    def _run_cycled(self) -> None:
        """Acquisition restarted (:RUNning ON after OFF)."""
        if not self.pending_offset or self._xfer_depth is None:
            return
        if self.jammed:
            if self.depth == self._xfer_depth:
                self.jammed = False                    # probe 10 C/E, 9d G: the old transfer resumes
        elif self.depth != self._xfer_depth:
            self.jammed = True                         # probe 9d F/G: empty packets only from now on

    # ---- helpers ------------------------------------------------------------------------
    def channel_has_signal(self, ch: int) -> bool:
        if ch == 1:
            return True                       # bench: CH1 is wired to the 1 kHz square output
        return bool(self.state["DDS:SWIT"]) and self.state["DDS:TYPE"] != "DC"

    _MODE_SOURCE = {"PULSe": "TRIG:PULSE:SOUR", "SLOPe": "TRIG:SLOPE:SOUR", "TV": "TRIG:TV:SOUR",
                    "TIMeout": "TRIG:TIMEOUT:SOUR", "INTerval": "TRIG:INTERVAL:SOUR", "UNDerthrow": "TRIG:UNDER_AM:SOUR",
                    "UART": "TRIG:UART:SOUR", "LIN": "TRIG:LIN:SOUR", "CAN": "TRIG:CAN:SOUR", "IIC": "TRIG:IIC:SCL:SOUR",
                    "SPI": "TRIG:SPI:SCL:SOUR"}

    def _level_key(self, key: str) -> str:
        """Trigger levels are kept per source channel, like the unit."""
        return f"{key}@{self.feat[_LEVEL_SOURCE[key]]}"

    def _trig_channel(self) -> int:
        """Source of the active trigger mode (pattern: CH1)."""
        mode = self.feat["TRIG:MODE"]
        if mode == "PATTern":
            return 1
        src = self.feat[self._MODE_SOURCE[mode]] if mode in self._MODE_SOURCE else self.state["TRIG:EDG:SOUR"]
        return 1 if str(src).upper().endswith("1") else 2

    # ---- queries ------------------------------------------------------------------------
    def _query(self, key: str, arg: str):
        if key == _DEPTH:
            return self.feat[f"{key}@{self.feat['DDS:MODE:TYPE']}"]
        if key in _LEVEL_SOURCE:
            return self.feat.get(self._level_key(key), FEATURES_BY_CANON_DEFAULT[key])
        if key in _FEAT_BY_CANON:
            return self.feat[key]
        if key in _INDEXED:
            k = f"{key}#{arg.strip()}"
            return self.feat.get(k) if arg.strip() else "0"     # past the last index: times out
        s = self.state
        if key == "*IDN":
            return "undefined, DSO2D15, FAKE0001, 3.0.0(230831.00)"
        m = re.match(r"^CHAN([12]):(DISP|SCAL|OFFS|COUP|PROB)$", key)
        if m:
            v = s[key]
            return {"DISP": lambda: "1" if v else "0", "SCAL": lambda: f"{v:.3e}", "OFFS": lambda: f"{v:g}",
                    "COUP": lambda: v, "PROB": lambda: f"{v:.3e}"}[m.group(2)]()
        if key in ("TIM:SCAL", "TIM:POS"):
            return f"{s[key]:.6e}"
        if key in ("TRIG:SWE", "TRIG:EDG:SOUR", "TRIG:EDG:SLOP"):
            return str(s[key])
        if key == "TRIG:EDG:LEV":
            return f"{s[key]:.6e}"
        if key == "TRIG:MODE":
            return "EDGE"
        if key == "TRIG:STAT":
            return "TRIGed" if self.channel_has_signal(self._trig_channel()) else "NOTRIG"
        if key in ("MEAS:ENAB", "DDS:SWIT", "RUNN"):
            return "ON" if s[key] else "OFF"
        if key == "DDS:TYPE":
            return str(s[key])
        if key in ("DDS:FREQ", "DDS:AMP", "DDS:OFFS"):
            return f"{s[key]:.6e}"
        if key == "DDS:DUTY":
            return f"{s[key]:g}"
        if key == "ACQ:POIN":
            return str(self.depth)
        if key == "ACQ:SRAT":
            return "500000"                   # stale on the real unit too
        return self._extra_query(key, arg)

    def _extra_query(self, key: str, arg: str):
        """Waveform packets; anything else unknown -> None (times out, like the real unit)."""
        if key == "PRIV:WAV:DATA:ALL":
            return self._waveform_packet()
        m = re.match(r"^MEAS:CHAN([12]):ITEM$", key)
        if m and arg:
            return self._measure(int(m.group(1)), arg.strip().upper())
        return None

    _TOKENS = {v.upper(): k for k, v in hw.MEASURE_ITEMS.items()}

    def _has_signal(self, ch: int) -> bool:
        if self.state[f"CHAN{ch}:COUP"] == "GND":
            return False
        return self.channel_has_signal(ch)

    def _measured_period(self, ch: int) -> tuple[float | None, float | None]:
        """The (period in s, duty in %) the unit measures on a channel, or (None, None) without a signal.

        The unit's measurement engine works from the trigger, not from the picture on screen: a period is
        still measured at a timebase too fast to show one (the bench reads 1.000e-03 s at 500 ns/div).
        """
        if not self._has_signal(ch):
            return None, None
        if ch == 1:
            return 1e-3, 50.0                     # the bench's 1 kHz square
        f = float(self.state["DDS:FREQ"])
        if f <= 0:
            return None, None
        return 1.0 / f, float(self.state["DDS:DUTY"])

    def _trigger_time(self, points: int, srate: float):
        """Seconds from the trigger (the middle sample), with a little jitter.

        The unit's record is centred on the trigger (docs/hardware-notes.md section 11), so the signal shows
        its full range at every timebase. The jitter is under one sample: the trigger point is the crossing
        itself, and a bigger one would move the edge out of a short record (a flat line again).
        """
        tt = (np.arange(points) - points // 2) / srate
        return tt + self._rng.uniform(-0.5, 0.5) / srate

    def _measure(self, ch: int, token: str) -> str | None:
        """Answer :MEASure:CHANnel<n>:ITEM? like firmware 3.0.0 (placeholders included)."""
        import numpy as np

        from .waveform import Trace
        self._ensure_wave_state()
        if not self.state[f"CHAN{ch}:DISP"]:
            return "0.000e+00"
        friendly = self._TOKENS.get(token)
        if friendly is None:
            known_bad = {"VRMS", "MAREA", "MPAREA", "PWIDTH", "NWIDTH", "RDELAY", "FDELAY", "RPHASE", "FPHASE",
                         "TVMAX", "TVMIN", "PSLEWRATE", "NSLEWRATE", "VLOWER", "VARIANCE", "PVRMS", "PEDGES", "NEDGES"}
            return "1.000e+03" if token in known_bad else None
        vdiv, off = float(self.state[f"CHAN{ch}:SCAL"]), float(self.state[f"CHAN{ch}:OFFS"])
        chans = [c for c in (1, 2) if self.state[f"CHAN{c}:DISP"]]
        # the same rate the frame the unit hands out has: points / (16 x timebase), capped
        srate = hw.capped_srate(hw.POINTS_PER_CHANNEL, float(self.state["TIM:SCAL"]), len(chans))
        t = self._trigger_time(hw.POINTS_PER_CHANNEL, srate)
        counts = np.clip(np.round((self._signal(ch, t) + off) * hw.COUNTS_PER_DIV / vdiv), -128, 127)
        tr = Trace(ch, counts * vdiv / hw.COUNTS_PER_DIV - off, srate, vdiv, off)
        top, base = float(np.percentile(tr.volts, 98)), float(np.percentile(tr.volts, 2))
        period, duty = self._measured_period(ch)
        # overshoot/preshoot: how far the signal goes past the top/base level, in % of the swing. The
        # simulator's edges are ideal, so it is 0 here; the unit's real square overshoots by ~1.6 %
        # (docs/hardware-notes.md section 1) - a bench check must not rely on the simulator's value.
        swing = top - base
        overshoot = (tr.vmax() - top) / swing * 100 if swing else 0.0
        preshoot = (base - tr.vmin()) / swing * 100 if swing else 0.0
        values = {
            "vmax": tr.vmax(), "vmin": tr.vmin(), "vpp": tr.vpp(), "vtop": top, "vbase": base, "vamp": top - base,
            "vavg": tr.mean(), "vmid": (top + base) / 2, "overshoot": overshoot, "preshoot": preshoot,
            "period": period, "freq": None if not period else 1.0 / period,
            "rise": tr.rise_time(), "fall": tr.fall_time(),
            "duty": duty, "nduty": None if duty is None else 100 - duty,
            "pwidth": None if period is None or duty is None else period * duty / 100,
            "nwidth": None if period is None or duty is None else period * (100 - duty) / 100,
        }
        v = values[friendly]
        return f"{(v or 0.0):.3e}"

    # ---- waveform simulation ------------------------------------------------------------
    _EMPTY = b"#9000000000"

    def _ensure_wave_state(self) -> None:
        if not hasattr(self, "_rng"):
            import numpy as np
            self._rng = np.random.default_rng(self.seed)
            self._frame: tuple[bytes, bytes] | None = None   # (meta, data) of the last acquisition
            self._cur: tuple[bytes, bytes] | None = None     # frame being transferred
            self._stale_next = False

    @property
    def pending_offset(self) -> int:
        return getattr(self, "_pending", 0)

    @pending_offset.setter
    def pending_offset(self, value: int) -> None:
        self._ensure_wave_state()
        self._pending = value
        if value and self._cur is None:
            self._cur = self._generate()
        if value and self._xfer_depth is None:
            self._xfer_depth = self.depth

    @property
    def empty_packets(self) -> int:
        return getattr(self, "_empties", 0)

    @empty_packets.setter
    def empty_packets(self, value: int) -> None:
        self._empties = value

    def _waits_for_trigger(self) -> bool:
        if self.state["TRIG:SWE"] not in ("NORMal", "SINGle"):
            return False
        return not self.channel_has_signal(self._trig_channel()) or not self._pulse_condition_met()

    def _pulse_condition_met(self) -> bool:
        """Pulse-width trigger on the CH1 bench square (500 us high / 500 us low). Other modes always match."""
        f = self.feat
        if f["TRIG:MODE"] != "PULSe" or self._trig_channel() != 1:
            return True
        width, actual = float(f["TRIG:PULSE:WIDTH"]), 500e-6
        tol = 0.05 * width                              # the manual's 5 % pulse-width tolerance
        return {"GREAt": actual > width, "LESS": actual < width, "EQUAl": abs(actual - width) <= tol,
                "NEQUal": abs(actual - width) > tol}[f["TRIG:PULSE:WHEN"]]

    def _waveform_packet(self) -> bytes:
        self._ensure_wave_state()
        if self.empty_packets > 0:
            self.empty_packets -= 1
            return self._EMPTY
        if self.jammed:
            return self._EMPTY
        if self.pending_offset == 0:
            if self.state["RUNN"]:
                if self._waits_for_trigger():
                    if not getattr(self, "_forced", False):
                        return self._EMPTY
                    self._forced = False
                if self._stale_next and self._frame is not None:
                    self._stale_next = False          # first frame after a change is stale
                else:
                    self._frame = self._generate()
                    self._stale_next = False
            elif self._frame is None:
                self._frame = self._generate()
            if self._frame is None:
                return self._EMPTY
            self._cur = self._frame
            self._xfer_depth = self.depth
        assert self._cur is not None
        meta, data = self._cur
        total, off = len(data), self.pending_offset
        if self.delay_per_packet:
            time.sleep(self.delay_per_packet)
        if self.fail_at_packet is not None and off // hw.PACKET_PAYLOAD == self.fail_at_packet:
            self.fail_at_packet = None
            raise ScopeTimeout("simulated USB timeout mid-transfer")
        chunk = data[off:off + hw.PACKET_PAYLOAD]
        self._pending = off + len(chunk) if off + len(chunk) < total else 0
        head = b"#9" + f"{hw.HEADER_LEN + len(chunk):09d}{total:09d}{off:09d}".encode()
        return head + meta + chunk

    def _signal(self, ch: int, t):
        import numpy as np
        s = self.state
        if ch == 1:
            v = np.where((t * 1000.0) % 1.0 < 0.5, 4.98, 0.0)   # real unit: VTOP 4.96, VPP 5.12
        elif not self.channel_has_signal(2):
            v = np.zeros_like(t)
        else:
            f, amp, off, duty = (float(s["DDS:FREQ"]), float(s["DDS:AMP"]), float(s["DDS:OFFS"]),
                                 float(s["DDS:DUTY"]) / 100.0)
            ph = (t * f) % 1.0
            shape = s["DDS:TYPE"]
            if shape == "SQUAre":
                v = np.where(ph < duty, amp / 2, -amp / 2)
            elif shape == "RAMP":
                v = amp * (ph - 0.5)
            elif shape == "EXP":
                v = amp * (np.exp(-5 * ph) - 0.5)
            elif shape == "NOISe":
                v = self._rng.normal(0, amp / 6, len(t))
            else:  # SINE and ARBn
                v = amp / 2 * np.sin(2 * np.pi * ph)
            v = v + off
        coup = s[f"CHAN{ch}:COUP"]
        if coup == "GND":
            v = np.zeros_like(t)
        elif coup == "AC":
            v = v - v.mean()
        return v * float(s[f"CHAN{ch}:PROB"])

    def _generate(self) -> tuple[bytes, bytes] | None:
        import struct

        import numpy as np
        s = self.state
        chans = [c for c in (1, 2) if s[f"CHAN{c}:DISP"]]
        if not chans:
            return None
        points = min(self.depth, 4_000_000) if len(chans) == 2 else self.depth
        if self.stale_points_next:
            self.stale_points_next = False
            points = hw.POINTS_PER_CHANNEL
        srate = hw.capped_srate(points, float(s["TIM:SCAL"]), len(chans))
        t = self._trigger_time(points, srate)
        counts = {}
        for c in chans:
            vdiv, off = float(s[f"CHAN{c}:SCAL"]), float(s[f"CHAN{c}:OFFS"])
            sig = self._signal(c, t)
            if c == 1 and self.glitches:
                tt = (np.arange(points) - points // 2) / srate
                for at, width in self.glitches:
                    # the inversion starts one sample before the glitch: a glitch that lands on an edge of
                    # the square would only move that edge (inverting one level gives the level outside)
                    g = (tt >= at - 1 / srate) & (tt < at + width)
                    sig[g] = 4.98 - sig[g]               # invert the square there: a short opposite pulse
            if self.feat[f"CHAN{c}:INVERT"] == "1":
                sig = -sig                              # the unit sends inverted channels inverted
            raw = (sig + off) * hw.COUNTS_PER_DIV / vdiv + self._rng.integers(-1, 2, len(t))
            counts[c] = np.clip(np.round(raw), -128, 127).astype(np.int8)
        if len(chans) == 1:
            data = counts[chans[0]].tobytes()
        else:
            n = points // hw.BLOCK
            data = np.stack([counts[c].reshape(n, hw.BLOCK) for c in chans], axis=1).tobytes()
        vdivs = [f"{float(s[f'CHAN{c}:SCAL']):.1e}".encode() if c <= 2 else b"1.0e+00" for c in (1, 2, 3, 4)]
        enable = [b"1" if c in chans else b"0" for c in (1, 2, 3, 4)]
        meta = struct.pack("cc16x7s7s7s7scccc9s6s9x9s6s10x", b"0", b"0", *vdivs, *enable,
                           f"{srate:.3e}".encode(), b"000001", b"+0.00e+00", b"000013")
        return meta, data

    # ---- settings -----------------------------------------------------------------------
    def _set(self, key: str, arg: str) -> None:
        if key in _FEAT_BY_CANON:
            v = _feature_value(_FEAT_BY_CANON[key], arg)
            if v is not None:
                self.feat[f"{key}@{self.feat['DDS:MODE:TYPE']}" if key == _DEPTH
                          else self._level_key(key) if key in _LEVEL_SOURCE else key] = v
            return
        if key in _INDEXED:
            idx, sep, val = arg.partition(",")       # only "i,v" works; the manual's "i v" is ignored
            k = f"{key}#{idx.strip()}"
            if sep and k in self.feat:
                v = _feature_value(_INDEXED[key][0], val)
                if v is not None:
                    self.feat[k] = v
            return
        if key == "ACQ:POIN":
            n = _num(arg)
            if n is not None and int(n) in hw.DEPTHS:
                two = self.state["CHAN1:DISP"] and self.state["CHAN2:DISP"]
                new = 4_000_000 if two and int(n) == 8_000_000 else int(n)
                self.depth = new                       # an unfinished transfer carries on at its own total
            return
        s = self.state
        m = re.match(r"^CHAN([12]):(DISP|SCAL|OFFS|COUP|PROB)$", key)
        if m:
            ch, what = m.group(1), m.group(2)
            if what == "DISP":
                b = _bool(arg)
                if b is not None:
                    s[key] = b
            elif what == "SCAL":
                v = _num(arg)
                probe = float(s[f"CHAN{ch}:PROB"])
                legal = _member(v, [x * probe for x in hw.CH_SCALES_1X]) if v is not None else None
                if legal is not None:
                    s[key] = legal
            elif what == "OFFS":
                v = _num(arg)
                if v is not None:
                    lo, hi = hw.RANGES["ch_offset"]
                    s[key] = _snap(min(max(v, lo), hi), float(s[f"CHAN{ch}:SCAL"]) / hw.COUNTS_PER_DIV)
            elif what == "COUP":
                if arg.upper() in hw.COUPLINGS:
                    s[key] = arg.upper()
            elif what == "PROB":
                v = _num(arg)
                legal = _member(v, hw.PROBES) if v is not None else None
                if legal is not None:
                    old = float(s[key])
                    s[f"CHAN{ch}:SCAL"] = float(s[f"CHAN{ch}:SCAL"]) * legal / old
                    s[key] = legal
            return
        if key == "TIM:SCAL":
            v = _num(arg)
            legal = _member(v, hw.TIMEBASES) if v is not None else None
            if legal is not None:
                s[key] = legal
        elif key == "TIM:POS":
            v = _num(arg)
            if v is not None:
                s[key] = v
        elif key == "TRIG:SWE":
            a = arg.upper()
            for token in hw.SWEEPS.values():
                if a in (token.upper(), token[:4].upper()):
                    s[key] = token
                    if token == "SINGle" and self.channel_has_signal(self._trig_channel()):
                        s["RUNN"] = False      # triggers immediately, then stops
                    break
        elif key == "TRIG:EDG:SOUR":
            if arg.upper() in ("CHANNEL1", "CHAN1"):
                s[key] = "CHANnel1"
            elif arg.upper() in ("CHANNEL2", "CHAN2"):
                s[key] = "CHANnel2"
        elif key == "TRIG:EDG:LEV":
            v = _num(arg)
            if v is not None:
                lo, hi = hw.RANGES["trigger_level"]
                step = float(s[f"CHAN{self._trig_channel()}:SCAL"]) / hw.COUNTS_PER_DIV
                s[key] = _snap(min(max(v, lo), hi), step)
        elif key == "TRIG:EDG:SLOP":
            for token in hw.SLOPES.values():
                if arg.upper() in (token.upper(), token[:4].upper()):
                    s[key] = token
        elif key in ("MEAS:ENAB", "DDS:SWIT", "RUNN"):
            b = _bool(arg)
            if b is not None:
                s[key] = b
        elif key == "DDS:TYPE":
            for token in hw.DDS_SHAPES.values():
                if arg.upper() in (token.upper(), token[:4].upper()):
                    s[key] = token
        elif key in ("DDS:FREQ", "DDS:AMP", "DDS:OFFS", "DDS:DUTY"):
            v = _num(arg)
            if v is not None:
                rng = {"DDS:FREQ": "dds_freq", "DDS:AMP": "dds_amp", "DDS:OFFS": "dds_offset", "DDS:DUTY": "dds_duty"}[key]
                lo, hi = hw.RANGES[rng]
                s[key] = min(max(v, lo), hi)
        else:
            self._extra_set(key, arg)

    def _extra_set(self, key: str, arg: str) -> None:
        """Unknown setting commands are silently ignored, like the real unit."""
