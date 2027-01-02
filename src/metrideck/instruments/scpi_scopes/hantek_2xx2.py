"""Driver for the Hantek 2C42, 2C72, 2D42 and 2D72 handhelds with the open firmware `hantek2xx2-fw`.

Hantek's own firmware speaks another protocol and is not supported. The commands come from the documentation of the
open one, https://github.com/anarsoul/hantek2xx2-fw (its `docs/scpi.md`, version 0.1.0). It speaks SCPI over a USB
serial port, which is not isolated from the inputs.

- All channels of a capture come in one block (`WAV:FRAM?`), so they always belong together, and nothing is stopped.
- The scope and the multimeter work one at a time. `set_function` selects the multimeter, `run`, `single` and `auto`
  the scope.
- The signal generator of the 2D models is not controlled: it would have to go off by itself when a program dies.
- `FakeHantek2xx2` is a simulator written from the same documentation.
"""
from __future__ import annotations

import contextlib
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, NamedTuple

import numpy as np

from ...drivers.protocols import Measurement
from ...errors import DsoError, NoTrigger, ProtocolError, ScopeTimeout
from ...transport import FakeScpiTransport, Transport
from ...units import NOT_A_NUMBER, format_eng
from ...waveform import Capture, Trace
from .base import ScpiScopeBase, parse_scpi_bool, parse_scpi_float, steps_1_2_5
from .rigol_dho import RigolPreamble, decode_rigol_samples, parse_rigol_preamble, rigol_rails
from .siglent_hd import _ieee_block, _synth_waveform

log = logging.getLogger(__name__)

POINTS = 3072                   # of a whole capture, per channel
_LINE = 127                     # the longest line that the firmware takes, without its end
_REMOTE_SETTINGS_S = 0.5        # how old the settings of a live frame may be in the remote mode, which locks the keys
_LIVE_AGAIN_S = 2.0             # without a live frame for this long, the next one is asked for as any capture is
POINTS_PER_DIV = 100
CODES_PER_DIV = 25
MAX_WAIT_S = 20.0               # for the rest of a capture that is still being taken
_GIVE_UP_S = 2 * MAX_WAIT_S + 5
_AUTO_TIMEOUT_MS = 10_000       # `AUT` answers when it is finished, after up to 4 s
_BASE_VDIV = (0.01, 10.0)       # with a 1x probe
_TIMEBASE = (5e-9, 500.0)

# our name: (command, the number it has in the readings, unit)
DMM_FUNCTIONS: dict[str, tuple[str, int, str]] = {
    "VDC": ("VOLT:DC", 0, "V"),
    "VAC": ("VOLT:AC", 1, "V"),
    "MVDC": ("MVOL:DC", 8, "V"),
    "RES": ("RES", 2, "Ω"),
    "CONT": ("CONT", 3, "Ω"),
    "DIODE": ("DIOD", 4, "V"),
    "CAP": ("CAP", 5, "F"),
    "ADC": ("CURR:DC", 6, "A"),
    "AAC": ("CURR:AC", 7, "A"),
    "MADC": ("MCUR:DC", 10, "A"),
    "MAAC": ("MCUR:AC", 11, "A"),
}


class _Frame(NamedTuple):
    sequence: int
    samples: int                # that the capture has so far
    record: int                 # that it has when it is whole
    interval: float
    channels: dict[int, tuple[RigolPreamble, bytes]]


def parse_frame(raw: bytes) -> _Frame:
    """One `WAV:FRAM?` block: a line about the capture, a line with the preamble of each channel, and the samples."""
    head, _, rest = raw.partition(b"\n")
    try:
        fields = head.decode("ascii").split(",")
        sequence, count = int(fields[0]), int(fields[1])
        samples, interval, record = int(fields[2]), float(fields[3]), int(fields[4])
    except (ValueError, IndexError) as exc:         # (UnicodeDecodeError is a ValueError)
        raise ProtocolError(f"WAV:FRAM? starts with {head[:80]!r}") from exc
    if not (math.isfinite(interval) and interval > 0):
        raise ProtocolError(f"WAV:FRAM? says that its samples are {interval!r} s apart")
    preambles: list[tuple[int, RigolPreamble]] = []
    for _ in range(count):
        line, _, rest = rest.partition(b"\n")
        name, _, preamble = line.decode("ascii", errors="replace").partition(",")
        if not (m := re.fullmatch(r"CHAN([12])", name.strip().upper())):
            raise ProtocolError(f"WAV:FRAM? has {line[:80]!r} where the preamble of a channel should be")
        preambles.append((int(m.group(1)), _plain(parse_rigol_preamble(preamble))))
    if len(rest) != sum(pre.points for _ch, pre in preambles):
        raise ProtocolError(f"WAV:FRAM? has {len(rest)} samples, and its preambles say "
                            f"{sum(pre.points for _ch, pre in preambles)}")
    channels = {}
    for ch, pre in preambles:
        channels[ch], rest = (pre, rest[:pre.points]), rest[pre.points:]
    return _Frame(sequence, samples, record, interval, channels)


def _plain(pre: RigolPreamble) -> RigolPreamble:
    """Type 0 is one byte for each sample; the others are minima and maxima, which nothing here asks for."""
    if pre.fmt != 0 or pre.acq_type != 0:
        raise ProtocolError(f"the scope sends samples of format {pre.fmt} and type {pre.acq_type}, not single bytes")
    return pre


class _Live(NamedTuple):
    replies: list[str]          # its settings
    read_at: float              # when they were read
    at: float                   # when the frame was
    shape: list[tuple]          # what it shows of its settings


class Hantek2xx2(ScpiScopeBase):
    """A Hantek 2C42, 2C72, 2D42 or 2D72 that runs `hantek2xx2-fw`, on its USB serial port."""

    model_id = "hantek-2xx2"
    display_name = "Hantek 2C/2D (hantek2xx2-fw)"
    connection = "serial"
    idn_match = r"(?i)^hantek2xx2-fw,"
    channel_count = 2
    vdiv_choices = steps_1_2_5(0.01, 100.0)         # up to 10 V at the input, with a 10x probe
    timebase_choices = steps_1_2_5(*_TIMEBASE)
    memory_depths = (str(POINTS),)
    probe_choices = (1, 10, 100, 1000)
    max_points = POINTS
    reading_fields = ("primary",)
    functions = tuple(DMM_FUNCTIONS)        # of the multimeter
    has_remote_mode = True

    def __init__(self, transport: Transport, *, channel_count: int = 2, model_id: str | None = None,
                 display_name: str | None = None, verify_idn: bool = False) -> None:
        self.model_id = model_id or self.model_id
        self.display_name = display_name or self.display_name
        self._sequence: int | None = None                       # of the last frame that was read
        self._live: _Live | None = None         # the last live frame
        self._remote_link: Transport | None = None              # the connection that the remote mode was turned on with
        super().__init__(transport, channel_count=channel_count, verify_idn=verify_idn)

    @classmethod
    def open(cls, endpoint: str | None = None, *, channel_count: int = 2, model_id: str | None = None,
             display_name: str | None = None, fake: bool = False, timeout_ms: int = 5000,
             options: dict[str, Any] | None = None, instrument_id: str | None = None) -> Hantek2xx2:
        """`endpoint`: the serial port (`COM6`, `/dev/ttyACM0`), or `tcp://127.0.0.1:5025` for the simulator of the
        firmware's author."""
        if fake:
            return FakeHantek2xx2.create_driver()
        opts = dict(options or {})
        link, follow_service = cls._open_transport(endpoint, timeout_ms=timeout_ms, options=opts,
                                                   instrument_id=instrument_id, model=model_id or cls.model_id)
        try:
            scope = cls(link, channel_count=channel_count, model_id=model_id, display_name=display_name,
                        verify_idn=not opts.get("skip_idn_check", False))
            follow_service(scope)
            return scope
        except BaseException:
            link.close()
            raise

    # ---- commands, and whether the scope took them ------------------------------------------------------------
    def _send(self, *commands: str, what: str) -> None:
        """Commands in one line with the question whether they went well, so that an older error is not taken for
        theirs."""
        reply = self.transport.query(";".join(["*CLS", *commands, "SYST:ERR?"]))
        code, _, words = reply.partition(",")
        if code.strip().lstrip("+") == "0":
            return
        if code.strip() == "-221":
            words = "not possible with the present settings of the scope"
        elif code.strip() == "-222":
            words = "out of range"
        elif code.strip() == "100":
            words = "no signal found"
        raise DsoError(f"{self.display_name}: {what}: {words.strip().strip(chr(34)) or repr(reply)}")

    def _ask(self, *queries: str) -> list[str]:
        """The answers to several questions, in as few lines as the firmware takes. Each line costs as much time as
        a single question: the scope answers between two parts of its screen."""
        lines: list[list[str]] = [[]]
        for query in queries:
            if lines[-1] and len(";".join([*lines[-1], query])) > _LINE:
                lines.append([])
            lines[-1].append(query)
        replies: list[str] = []
        for line in lines:
            found = self.transport.query(";".join(line)).split(";")
            if len(found) != len(line):
                raise ProtocolError(f"{self.display_name}: {len(found)} answers to {len(line)} questions: {found!r}")
            replies += found
        return replies

    def _step(self, value: Any, smallest: float, largest: float, unit: str, what: str) -> float:
        """One of the steps of a knob. The scope would round another value, or take the end of its range, and say
        nothing."""
        number = float(value)
        if not (math.isfinite(number) and number > 0):
            raise ValueError(f"{what} must be positive, got {value!r}")
        steps = steps_1_2_5(smallest, largest)
        nearest = min(steps, key=lambda step: abs(math.log(step / number)))
        if abs(nearest - number) > 1e-3 * nearest:
            raise ValueError(f"{what} {format_eng(number, unit)}: the scope has steps of 1, 2 and 5 from "
                             f"{format_eng(steps[0], unit)} to {format_eng(steps[-1], unit)}; the nearest is "
                             f"{format_eng(nearest, unit)}")
        return nearest

    # ---- settings ----------------------------------------------------------------------------------------------
    def channel_enabled(self, channel: int) -> bool:
        return parse_scpi_bool(self.transport.query(f"CHAN{self._check_channel(channel)}:DISP?"))

    def set_channel(self, channel: int, *, enabled: bool | None = None, vdiv: float | None = None,
                    offset: float | None = None, coupling: str | None = None, probe: float | None = None,
                    bwlimit: str | None = None) -> None:
        """`offset`: how far 0 V is above the middle of the screen, up to 4 divisions. V/div and offset are those at
        the probe tip. One channel is always on."""
        ch = self._check_channel(channel)
        coup = bw = None
        if coupling is not None and (coup := str(coupling).strip().upper()) not in ("DC", "AC", "GND"):
            raise ValueError(f"coupling must be DC, AC, or GND, got {coupling!r}")
        if bwlimit is not None:
            bw = {"FULL": "OFF"}.get(word := str(bwlimit).strip().upper(), word)
            if bw not in ("OFF", "20M"):
                raise ValueError(f"bwlimit must be OFF/FULL or 20M, got {bwlimit!r}")
        if probe is not None and float(probe) not in self.probe_choices:
            raise ValueError(f"probe must be 1, 10, 100 or 1000, got {probe!r}")
        if offset is not None and not math.isfinite(float(offset)):
            raise ValueError(f"offset must be finite, got {offset!r}")
        with self._hold_session():
            if vdiv is not None:                # checked before anything is changed
                times = float(probe) if probe is not None else parse_scpi_float(self.transport.query(f"CHAN{ch}:PROB?"))
                vdiv = self._step(vdiv, _BASE_VDIV[0] * times, _BASE_VDIV[1] * times, "V", f"CH{ch} V/div")
            if enabled is not None:
                self._send(f"CHAN{ch}:DISP {'ON' if enabled else 'OFF'}",
                           what=f"switch CH{ch} {'on' if enabled else 'off (one channel is always on)'}")
            if probe is not None:
                self._send(f"CHAN{ch}:PROB {float(probe):g}", what=f"CH{ch} probe")
            if vdiv is not None:
                self._send(f"CHAN{ch}:SCAL {vdiv:.6g}", what=f"CH{ch} V/div")
            if offset is not None:
                self._send(f"CHAN{ch}:OFFS {float(offset):.7g}", what=f"CH{ch} offset {format_eng(float(offset), 'V')}")
            if coup is not None:
                self._send(f"CHAN{ch}:COUP {coup}", what=f"CH{ch} coupling")
            if bw is not None:
                self._send(f"CHAN{ch}:BWL {bw}", what=f"CH{ch} bandwidth limit")

    def set_timebase(self, s_per_div: float, *, delay_s: float | None = None) -> None:
        """`delay_s`: the time at the middle of the screen, counted from the trigger, up to 9 divisions."""
        scale = self._step(s_per_div, *_TIMEBASE, "s", "time base")
        if delay_s is not None and not math.isfinite(float(delay_s)):
            raise ValueError(f"timebase delay must be finite, got {delay_s!r}")
        with self._hold_session():
            self._send(f"TIM:SCAL {scale:.6g}", what="time base")
            if delay_s is not None:
                self._send(f"TIM:OFFS {float(delay_s):.7g}", what=f"delay {format_eng(float(delay_s), 's')}")

    def set_memory_depth(self, depth: str | int) -> None:
        """Fixed: 3072 points for each channel."""
        if str(depth).strip() != str(POINTS):
            raise ValueError(f"the memory depth of this scope is always {POINTS} points, not {depth!r}")

    def set_trigger(self, *, source: str | int | None = None, slope: str | None = None, level: float | None = None,
                    mode: str | None = None) -> None:
        commands = []
        if source is not None:
            m = re.fullmatch(r"(?:CHANNEL|CHAN|CH|C)?([0-9]+)", str(source).strip().upper())
            if m is None:
                raise ValueError(f"the trigger source is CH1 or CH2, not {source!r}")
            commands.append((f"TRIG:EDGE:SOUR CHAN{(ch := self._check_channel(int(m.group(1))))}",
                             f"trigger on CH{ch}, which has to be on"))
        if slope is not None:
            word = {"RISING": "POS", "POS": "POS", "FALLING": "NEG", "NEG": "NEG", "ALTERNATE": "RFAL",
                    "RFAL": "RFAL"}.get(str(slope).strip().upper())
            if word is None:
                raise ValueError(f"invalid trigger slope {slope!r}")
            commands.append((f"TRIG:EDGE:SLOP {word}", "trigger slope"))
        if mode is not None:
            word = {"AUTO": "AUTO", "NORMAL": "NORM", "NORM": "NORM", "SINGLE": "SING",
                    "SING": "SING"}.get(str(mode).strip().upper())
            if word is None:
                raise ValueError(f"invalid trigger mode {mode!r}")
            commands.append((f"TRIG:SWE {word}", "trigger mode"))
        if level is not None and not math.isfinite(float(level)):
            raise ValueError(f"trigger level must be finite, got {level!r}")
        with self._hold_session():
            for command, what in commands:
                self._send(command, what=what)
            if level is not None:
                self._send(f"TRIG:EDGE:LEV {float(level):.7g}", what=f"trigger level {format_eng(float(level), 'V')}")

    def run(self) -> None:
        self._send("SYST:MODE SCOP", "RUN", what="run")

    def stop(self) -> None:
        self._send("STOP", what="stop")

    def single(self) -> None:
        self._send("SYST:MODE SCOP", "SING", what="single")

    def auto(self) -> None:
        """Find V/div, time base and trigger for the signals. `DsoError` if there is none; nothing is changed then."""
        with self._hold_session():
            link = self.transport
            before = getattr(link, "timeout_ms", None)
            if before is not None:
                link.timeout_ms = max(before, _AUTO_TIMEOUT_MS)
            try:
                self._send("SYST:MODE SCOP", "AUT", what="auto")
            finally:
                if before is not None:
                    link.timeout_ms = before

    def settings(self) -> dict[str, str]:
        """The settings under the names that MetriDeck uses for every scope."""
        with self._hold_session():
            return self._named_settings(self._setting_replies())

    def _setting_queries(self) -> list[tuple[str, str, Callable[[str], Any]]]:
        """(our name, the question, how its answer is read)"""
        found: list[tuple[str, str, Callable[[str], Any]]] = [
            (":TIMebase:SCALe", "TIM:SCAL?", parse_scpi_float),
            (":ACQuire:MDEPth", "ACQ:MDEP?", str.strip),
            (":TRIGger:EDGE:SOURce", "TRIG:EDGE:SOUR?", str.strip),
            (":TRIGger:EDGE:SLOPe", "TRIG:EDGE:SLOP?", str.strip),
            (":TRIGger:EDGE:LEVel", "TRIG:EDGE:LEV?", parse_scpi_float),
            (":TRIGger:MODE", "TRIG:SWE?", str.strip)]
        for ch in range(1, self.channel_count + 1):
            key, name = f":CHANnel{ch}", f"CHAN{ch}"
            found += [(f"{key}:DISPlay", f"{name}:DISP?", lambda reply: "ON" if parse_scpi_bool(reply) else "OFF"),
                      (f"{key}:SCALe", f"{name}:SCAL?", parse_scpi_float),
                      (f"{key}:OFFSet", f"{name}:OFFS?", parse_scpi_float),
                      (f"{key}:COUPling", f"{name}:COUP?", str.strip),
                      (f"{key}:PROBe", f"{name}:PROB?", parse_scpi_float),
                      (f"{key}:BWLimit", f"{name}:BWL?", str.strip)]
        return found

    def _setting_replies(self) -> list[str]:
        return self._ask(*(query for _key, query, _parse in self._setting_queries()))

    def _named_settings(self, replies: list[str]) -> dict[str, str]:
        """An answer that makes no sense is left out, and so is what a channel that is off is set to."""
        out = {"Model": self.display_name, ":TRIGger:TYPE": "EDGE"}         # it has no other trigger
        for (key, _query, parse), reply in zip(self._setting_queries(), replies, strict=True):
            channel, _, name = key.rpartition(":")
            if channel.startswith(":CHANnel") and name != "DISPlay" and out.get(f"{channel}:DISPlay") != "ON":
                continue
            with contextlib.suppress(ProtocolError):
                out[key] = str(parse(reply))
        return out

    # ---- waveforms -----------------------------------------------------------------------------------------------
    def capture(self, channels: list[int] | tuple[int, ...] | None = None, *, depth: int | None = None) -> Capture:
        """A new capture of the channels that are on, or of `channels`.

        `fresh` is False if there is none: the scope is stopped, or waits for a trigger. It is then the capture that
        the scope holds. At 100 ms/div and slower this waits until the capture is whole, but not longer than 20 s."""
        depth = self._check_depth(depth)
        with self._hold_session():
            if (mode := self.selected()) != "SCOP":
                screen = {"DMM": "the multimeter", "GEN": "the signal generator"}.get(mode, mode)
                raise DsoError(f"{self.display_name}: {screen} is selected, and the scope is stopped meanwhile. Press "
                               "Scope on the instrument, or start the scope with Run (run() in Python)")
            wanted = self._wanted_channels(channels)
            self.transport.write("WAV:STAR 1;WAV:STOP 3072;WAV:POIN 0")         # the whole capture, every sample
            running = self._trigger_state() != "STOP"
            frame = self._new_frame(wanted[0]) if running else self._frame()
            fresh = running and frame is not None
            parts = frame.channels if frame is not None else self._held(wanted)
            missing = [f"CH{ch}" for ch in wanted if ch not in parts or not parts[ch][0].points]
            if missing and running and frame is None:
                raise NoTrigger(f"{self.display_name}: the scope waits for a trigger, and has no capture from before")
            if missing:
                raise DsoError(f"{self.display_name}: the scope has no capture of {' and '.join(missing)}")
            return self._as_capture({ch: parts[ch] for ch in wanted}, depth, fresh)

    def live_frame(self, *, depth: int | None = None, reread: bool = False) -> tuple[Capture, dict[str, str]]:
        """The next capture and its settings, for a program that shows one after the other.

        `capture` asks about ten things first, to be sure that its capture is new and has the present settings. Here
        the frame before says that: the settings are read after each frame, and if they are still those of the frame
        before, this one was made with them. In every other case, and with `reread`, it is a capture as any other.

        In the remote mode nobody can turn a knob, so the settings are read again only twice a second, or if the frame
        shows a change: what another program has changed and the frame does not show can be that old."""
        depth = self._check_depth(depth)
        with self._hold_session():
            seen, self._live = self._live, None
            if seen is not None and not reread and time.monotonic() - seen.at < _LIVE_AGAIN_S:
                with contextlib.suppress(DsoError):             # `capture` finds out what is wrong, and says it
                    before, frame = self._sequence, self._frame()
                    # the same number: it was stopped. Fewer samples: a slow capture that is still being taken
                    if (frame is not None and frame.sequence != before
                            and all(pre.points == frame.record for pre, _raw in frame.channels.values())):
                        cap = self._as_capture(frame.channels, depth, True)
                        now = time.monotonic()
                        keep = self.remote_mode and now - seen.read_at < _REMOTE_SETTINGS_S
                        if self._shape(cap) == seen.shape and (keep or self._setting_replies() == seen.replies):
                            self._live = seen._replace(at=now, read_at=seen.read_at if keep else now)
                            return cap, self._named_settings(seen.replies)
            capture = self.capture(depth=depth)
            try:
                replies = self._setting_replies()
            except DsoError as exc:
                return capture, self._why_no_settings(exc)
            if capture.fresh:
                now = time.monotonic()
                self._live = _Live(replies, now, now, self._shape(capture))
            return capture, self._named_settings(replies)

    @staticmethod
    def _shape(cap: Capture) -> list[tuple]:
        return [(ch, tr.vdiv, tr.offset, tr.srate) for ch, tr in sorted(cap.traces.items())]

    def live_pause_s(self, cap: Capture) -> float:
        return 0.0                              # a frame stops nothing, and the next one is waited for

    @property
    def remote_mode(self) -> bool:
        return self._remote_link is not None and self._remote_link is self._transport

    def set_remote_mode(self, on: bool) -> None:
        """In the remote mode the scope sends up to about 60 captures a second instead of 20, and does not draw its
        traces meanwhile. It ends with the connection, also if this program is killed."""
        with self._hold_session():
            link = self.transport
            # the scope ends it when its port is closed; the service keeps the port open
            on_leave = getattr(link, "on_leave", lambda _cmd: True)
            if on and not on_leave("SYST:REM OFF"):
                raise DsoError(f"{self.display_name}: the MetriDeck service that runs is from an older version and "
                               "cannot end the remote mode by itself. Quit it and start MetriDeck again")
            self._send(f"SYST:REM {'ON' if on else 'OFF'}", what="remote mode")
            self._remote_link = link if on else None
            if not on:
                on_leave(None)

    def _as_capture(self, parts: dict[int, tuple[RigolPreamble, bytes]], depth: int | None, fresh: bool) -> Capture:
        # only a capture with a trigger has times before 0
        return Capture(traces={ch: self._trace(ch, pre, raw, depth) for ch, (pre, raw) in parts.items()},
                       triggered=any(pre.xorig != 0 for pre, _raw in parts.values()), fresh=fresh)

    def _trace(self, ch: int, pre: RigolPreamble, raw: bytes, depth: int | None) -> Trace:
        volts = decode_rigol_samples(raw, pre)
        step = 1 if depth is None else max(1, math.ceil(len(volts) / depth))
        return Trace(channel=ch, volts=volts[::step], srate=float(f"{1.0 / pre.xinc / step:.9g}"),
                     vdiv=float(f"{pre.yinc * CODES_PER_DIV:.6g}"), offset=float(f"{pre.yorig * pre.yinc:.6g}"),
                     trigger_offset=int(round(-pre.xorig / pre.xinc / step)), sample_resolution=pre.yinc,
                     rails=rigol_rails(pre))             # its samples are the same bytes (`fmt` 0)

    def _trigger_state(self) -> str:
        return self.transport.query("TRIG:STAT?").strip().upper()

    def _frame(self) -> _Frame | None:
        """The next capture, or the next part of a slow one. None if there was none within a second; that is no
        error."""
        try:
            raw = self._query_binary("WAV:FRAM?")
        except ProtocolError as exc:
            if "b'NAN" in str(exc):             # an answer in words, where the samples should be
                return None
            raise
        frame = parse_frame(raw)
        self._sequence = frame.sequence
        return frame

    def _new_frame(self, channel: int) -> _Frame | None:
        """A whole capture that is newer than this call. None if the scope waits for a trigger.

        `WAV:SNAP` would ask for the same. But if no capture comes, it stays in force, and the one from before cannot
        be read any more."""
        record_s = parse_scpi_float(self.transport.query("TIM:SCAL?"), what="time base") * POINTS / POINTS_PER_DIV
        if record_s > MAX_WAIT_S and self._trigger_state() != "RUN":        # (roll mode has a whole one at any time)
            raise self._too_slow(record_s)
        # one that is still being taken has the settings of now, as every change starts it again: it counts as new
        self.transport.write(f"WAV:SOUR CHAN{channel}")
        preamble = self.transport.query("WAV:PRE?").split(",")
        old = self.transport.query("WAV:SEQ?").strip() if preamble[2:3] == [str(POINTS)] else None
        start = time.monotonic()
        before: tuple[int, int] | None = None
        while (waited := time.monotonic() - start) < _GIVE_UP_S:
            frame = self._frame()
            if frame is None:
                state = self._trigger_state()       # `WAIT` also while the first part of a slow capture is taken
                if state == "STOP" or state == "WAIT" and waited >= record_s:
                    return None
                continue
            if str(frame.sequence) == old:
                continue
            if frame.samples >= frame.record:
                return frame
            if (frame.sequence, frame.samples) == before and self._trigger_state() == "STOP":
                return frame                        # stopped at the instrument: there will not be more of it
            before = frame.sequence, frame.samples
            if (left := (frame.record - frame.samples) * frame.interval) > MAX_WAIT_S:
                raise self._too_slow(left)
        raise ScopeTimeout(f"{self.display_name}: no whole capture within {_GIVE_UP_S:.0f} s")

    def _too_slow(self, seconds: float) -> DsoError:
        return DsoError(f"{self.display_name}: at this time base a whole capture takes {seconds:.0f} s, and MetriDeck "
                        f"waits for {MAX_WAIT_S:.0f} s at most. Stop the scope once it has one, and capture then")

    def _held(self, wanted: list[int]) -> dict[int, tuple[RigolPreamble, bytes]]:
        """The capture from before, while the scope waits for the next trigger. The channels are read one after the
        other, so the number of the capture has to stay the same."""
        for _attempt in range(3):
            number = self.transport.query("WAV:SEQ?")
            parts = {}
            for ch in wanted:
                self.transport.write(f"WAV:SOUR CHAN{ch}")
                preamble = self.transport.query("WAV:PRE?")
                if preamble.strip().upper() == "NAN":
                    continue
                pre = _plain(parse_rigol_preamble(preamble))
                if pre.points < POINTS:         # the beginning of the next one
                    continue
                raw = self._query_binary("WAV:DATA?")
                if len(raw) != pre.points:
                    break
                parts[ch] = pre, raw
            else:
                if self.transport.query("WAV:SEQ?") == number:
                    return parts
        raise DsoError(f"{self.display_name}: the scope kept making new captures while the last one was read")

    # ---- the multimeter --------------------------------------------------------------------------------------------
    def selected(self) -> str:
        """What the instrument is now: "SCOP", "DMM" or "GEN". This changes nothing."""
        return self.transport.query("SYST:MODE?").strip().upper()

    def set_function(self, function: str) -> None:
        """Select the multimeter and what it measures (`DMM_FUNCTIONS`). The scope is stopped until `run()`."""
        known = DMM_FUNCTIONS.get(str(function).strip().upper())
        if known is None:
            raise ValueError(f"unknown function {function!r} for {self.display_name} (choose from: "
                             f"{', '.join(DMM_FUNCTIONS)})")
        with self._hold_session():
            self._send(f"CONF:{known[0]}", "SYST:MODE DMM", what=f"multimeter {function}")

    def read_measurement(self, field_name: str = "primary") -> Measurement:
        """The next reading of the multimeter, which makes about three a second."""
        if field_name not in self.reading_fields:
            raise ValueError(f"{self.display_name} has one reading, 'primary', not {field_name!r}")
        with self._hold_session():
            if self.selected() != "DMM":
                raise DsoError(f"{self.display_name}: the multimeter is not selected. Press DMM on the instrument, or "
                               "choose a function")
            for _attempt in range(2):                   # the first one after a new function takes longer
                self.transport.query("READ?")           # waits for it; what it is comes with the next question
                raw = self.transport.query("SYST:DMM:RES?")
                fields = [part.strip() for part in raw.split(",")]
                if fields[2:3] != ["1"]:
                    break
        try:
            number, status = int(fields[0]), int(fields[2])
            held, relative = fields[7] == "1", fields[8] == "1"
            name, unit = next((name, unit) for name, (_cmd, code, unit) in DMM_FUNCTIONS.items() if code == number)
        except (ValueError, IndexError, StopIteration) as exc:
            raise ProtocolError(f"{self.display_name}: SYST:DMM:RES? answered {raw!r}") from exc
        if held:
            raise DsoError(f"{self.display_name}: the reading is held. Press Run/Stop on the instrument")
        value = parse_scpi_float(fields[1], what="multimeter reading") if status == 0 else None
        return Measurement(value=value, unit=unit, mode=f"{name} relative" if relative else name, overload=status == 6,
                           raw=raw)


# ---- the simulator -------------------------------------------------------------------------------------------------

class FakeHantek2xx2:
    """A 2D72 with this firmware, from its documentation. A test can take the signal away (`signal = False`), and choose
    how many samples a slow capture gets with each part (`part`)."""

    def __init__(self, *, model_name: str = "2D72", points: int = POINTS) -> None:
        self.model_name = model_name
        self.points = points
        self.signal = True              # that crosses the trigger level
        self.part = 1024
        self.mode, self.running, self.sequence = "SCOP", True, 7
        self.errors: list[str] = []
        self.unknown: list[str] = []
        self.timebase, self.delay = 500e-6, 0.0
        self.trig_source, self.trig_slope, self.trig_level, self.trig_sweep = "CHAN1", "POS", 0.0, "AUTO"
        self.wf_source, self.wf_start, self.wf_stop, self.wf_points = 1, 1, POINTS, 0
        self.ch_state: dict[int, dict[str, Any]] = {
            ch: {"on": True, "vdiv": 1.0, "offset": 0.0, "coupling": "DC", "probe": 1.0, "bwl": "OFF"} for ch in (1, 2)}
        self.held = self._take()        # what the scope holds: {channel: (preamble, samples)}
        self.samples = points           # that the capture being taken has so far
        self.sent: tuple[int, int] | None = None        # the last part that `WAV:FRAM?` gave
        self.function, self.reading, self.hold, self.relative = "VOLT:DC", 1.234, False, False
        self.remote = False

    # ---- captures
    def _take(self) -> dict[int, tuple[RigolPreamble, bytes]]:
        found = {}
        for ch, st in self.ch_state.items():
            if not st["on"]:
                continue
            xinc, yinc = self.timebase / 100, st["vdiv"] / CODES_PER_DIV
            pre = RigolPreamble(fmt=0, acq_type=0, points=self.points, count=1, xinc=xinc,
                                xorig=-(self.points // 2) * xinc if self.signal else 0.0, xref=0.0, yinc=yinc,
                                yorig=float(round(st["offset"] / yinc)), yref=128.0)
            volts = _synth_waveform(ch, self.points, 1.0 / xinc) * (1.0 if self.signal else 0.0)
            found[ch] = pre, np.clip(np.round(volts / yinc + pre.yorig + 128), 0, 255).astype(np.uint8).tobytes()
        return found

    def _next(self) -> bool:
        """The scope goes on by one capture, or by one part of a slow one, once it has sent what it holds. False: it
        waits for a trigger."""
        if not self.running or self.mode != "SCOP" or self.samples and self.sent != (self.sequence, self.samples):
            return self.samples > 0
        if not self.signal and self.trig_sweep != "AUTO":
            return False
        if self.samples >= self.points:
            self.sequence, self.samples = self.sequence + 1, 0
            self.held = self._take()
        self.samples = min(self.points, self.samples + (self.part if self.timebase >= 0.0999 else self.points))
        if self.samples >= self.points and self.trig_sweep == "SING":
            self.running = False
        return True

    def _so_far(self, ch: int) -> tuple[RigolPreamble, bytes]:
        pre, raw = self.held[ch]
        raw = raw[:self.samples][self.wf_start - 1:self.wf_stop]
        return replace(pre, points=len(raw)), raw

    @staticmethod
    def _preamble(pre: RigolPreamble) -> str:
        return (f"{pre.fmt},{pre.acq_type},{pre.points},{pre.count},{pre.xinc:.6e},{pre.xorig:.6e},{pre.xref:g},"
                f"{pre.yinc:.6e},{pre.yorig:g},{pre.yref:g}")

    def _frame(self) -> str | bytes:
        if not self._next() or not self.held:
            return "NAN"
        self.sent = self.sequence, self.samples
        parts = {ch: self._so_far(ch) for ch in self.held}
        lines = [f"{self.sequence},{len(parts)},{self.samples},{self.timebase / 100:.6e},{self.points}",
                 *(f"CHAN{ch},{self._preamble(pre)}" for ch, (pre, _raw) in parts.items())]
        return _ieee_block(("\n".join(lines) + "\n").encode() + b"".join(raw for _pre, raw in parts.values()))

    def _state(self) -> str:
        if not self.running or self.mode != "SCOP":
            return "STOP"
        return "TD" if self.signal else "AUTO" if self.trig_sweep == "AUTO" else "WAIT"

    # ---- commands
    def handle(self, line: str) -> str | bytes | None:
        """The answers to one line of commands: those of several questions come in one line."""
        replies = [reply for part in line.split(";") if part.strip() and (reply := self._one(part.strip())) is not None]
        if len(replies) == 1:
            return replies[0]
        return ";".join(str(reply) for reply in replies) if replies else None

    def _fail(self, code: int, words: str, asked: bool = False) -> str | None:
        self.errors.append(f'{code},"{words}"')
        return "NAN" if asked else None

    def _one(self, text: str) -> str | bytes | None:
        head, _, value = text.partition(" ")
        head, value = head.upper(), value.strip().upper()
        if m := re.fullmatch(r"CHAN(\d):(\w+)(\??)", head):
            return self._channel(int(m.group(1)), m.group(2), value, bool(m.group(3)))
        if head.endswith("?"):
            return self._query(head, text)
        if head == "*CLS":
            self.errors.clear()
        elif head == "SYST:MODE":
            self.mode = {"SCOPE": "SCOP"}.get(value, value)
        elif head in ("RUN", "SING", "AUT"):
            if self.mode != "SCOP":
                return self._fail(-221, "Settings conflict")
            if head == "AUT" and not self.signal:
                return self._fail(100, "No signal")
            if head == "SING":
                self.trig_sweep = "SING"
            elif head == "AUT":
                self.trig_sweep = "AUTO"
            self.running, self.samples = True, self.points
        elif head == "STOP":
            self.running = False
        elif head == "SYST:REM":
            self.remote = value in ("ON", "1")
        elif head == "TIM:SCAL":
            self.timebase = self._nearest(float(value), *_TIMEBASE)
            if self.running and self.timebase >= 0.0999:        # a slow capture begins again
                self.sequence, self.samples, self.held = self.sequence + 1, 0, self._take()
        elif head == "TIM:OFFS":
            if abs(float(value)) > 9 * self.timebase:
                return self._fail(-222, "Data out of range")
            self.delay = float(value)
        elif head == "TRIG:SWE":
            self.trig_sweep = value
        elif head == "TRIG:EDGE:SOUR":
            if not self.ch_state[int(value[-1])]["on"]:
                return self._fail(-221, "Settings conflict")
            self.trig_source = value
        elif head == "TRIG:EDGE:SLOP":
            self.trig_slope = value
        elif head == "TRIG:EDGE:LEV":
            on = self.ch_state[int(self.trig_source[-1])]
            if abs(float(value) + on["offset"]) > 4 * on["vdiv"]:
                return self._fail(-222, "Data out of range")
            self.trig_level = float(value)
        elif head == "WAV:SOUR":
            self.wf_source = int(value[-1])
        elif head == "WAV:STAR":
            self.wf_start = int(value)
        elif head == "WAV:STOP":
            self.wf_stop = min(POINTS, int(value))
        elif head == "WAV:POIN":
            self.wf_points = int(value)
        elif head.startswith("CONF:") and head[5:] in {cmd for cmd, _code, _unit in DMM_FUNCTIONS.values()}:
            self.function, self.hold, self.relative = head[5:], False, False
        else:
            return self._not_known(text)
        return None

    def _query(self, head: str, text: str) -> str | bytes | None:
        plain = {"*IDN?": f"hantek2xx2-fw,{self.model_name},CNSIM0000001,v0.1.0-fake", "SYST:MODE?": self.mode,
                 "TIM:SCAL?": f"{self.timebase:.6e}", "TIM:OFFS?": f"{self.delay:.6e}", "ACQ:MDEP?": str(POINTS),
                 "TRIG:SWE?": self.trig_sweep, "TRIG:EDGE:SOUR?": self.trig_source, "TRIG:EDGE:SLOP?": self.trig_slope,
                 "TRIG:EDGE:LEV?": f"{self.trig_level:.6e}", "TRIG:STAT?": self._state(), "WAV:SEQ?": str(self.sequence)}
        if head in plain:
            return plain[head]
        if head == "SYST:ERR?":
            return self.errors.pop(0) if self.errors else '0,"No error"'
        if head == "WAV:FRAM?":
            return self._frame()
        if head in ("WAV:PRE?", "WAV:DATA?"):
            if self.wf_source not in self.held:
                return self._fail(-230, "Data corrupt or stale", asked=True)
            pre, raw = self._so_far(self.wf_source)
            return self._preamble(pre) if head == "WAV:PRE?" else _ieee_block(raw)
        if head in ("READ?", "SYST:DMM:RES?"):
            return self._dmm(head)
        return self._not_known(text)

    def _dmm(self, head: str) -> str | None:
        status = 1 if self.mode != "DMM" else 6 if self.reading is None else 0
        if head == "READ?":
            if status == 1:
                return self._fail(-230, "Data corrupt or stale", asked=True)
            return f"{NOT_A_NUMBER if status == 6 else self.reading:.6e}"
        code = next(code for cmd, code, _unit in DMM_FUNCTIONS.values() if cmd == self.function)
        value = f"{self.reading:.6e}" if status == 0 else "NAN"
        return f"{code},{value},{status},NAN,0,0,1,{int(self.hold)},{int(self.relative)},4711,1570333871"

    def _not_known(self, text: str) -> str | None:
        self.unknown.append(text)
        log.warning("the simulated %s does not know %r", self.model_name, text)
        return self._fail(-113, "Undefined header", asked=text.endswith("?"))

    def _channel(self, ch: int, name: str, value: str, asked: bool) -> str | None:
        key = {"DISP": "on", "SCAL": "vdiv", "OFFS": "offset", "COUP": "coupling", "PROB": "probe", "BWL": "bwl"}.get(name)
        if key is None:
            return self._not_known(f"CHAN{ch}:{name}{'?' if asked else ''}")
        if ch not in self.ch_state:
            return self._fail(-114, "Header suffix out of range", asked)
        st = self.ch_state[ch]
        if asked:
            now = st[key]
            return str(int(now)) if key == "on" else now if isinstance(now, str) else f"{now:.6e}"
        if key == "on":
            other = 3 - ch
            if value in ("OFF", "0") and not self.ch_state[other]["on"]:
                return self._fail(-221, "Settings conflict")
            st["on"] = value in ("ON", "1")
            if not self.ch_state[int(self.trig_source[-1])]["on"]:
                self.trig_source = f"CHAN{3 - int(self.trig_source[-1])}"
        elif key == "probe":
            if float(value) not in (1, 10, 100, 1000):
                return self._fail(-224, "Illegal parameter value")
            times = float(value) / st["probe"]
            st.update(probe=float(value), vdiv=st["vdiv"] * times, offset=st["offset"] * times)
        elif key == "vdiv":
            new = self._nearest(float(value), _BASE_VDIV[0] * st["probe"], _BASE_VDIV[1] * st["probe"])
            st.update(vdiv=new, offset=st["offset"] * new / st["vdiv"])         # the position stays, in divisions
        elif key == "offset":
            if abs(float(value)) > 4 * st["vdiv"]:
                return self._fail(-222, "Data out of range")
            st["offset"] = float(value)
        else:
            st[key] = value
        return None

    @staticmethod
    def _nearest(value: float, smallest: float, largest: float) -> float:
        return min(steps_1_2_5(smallest, largest) or (largest,), key=lambda step: abs(step - value))

    @classmethod
    def create_driver(cls, **kwargs: Any) -> Hantek2xx2:
        sim = cls(**kwargs)
        scope = Hantek2xx2(FakeScpiTransport(sim.handle, resource_name="fake://hantek-2xx2"), verify_idn=True)
        scope._fake_sim = sim  # type: ignore[attr-defined]
        return scope
