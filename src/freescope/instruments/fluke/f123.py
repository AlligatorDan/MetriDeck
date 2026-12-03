"""The Fluke 123 ScopeMeter: identity, status, readings, captures, TrendPlot, screenshots, setups,
front-panel actions and the clock.

Every command goes through the link's `exchange()`, so a different `FlukeLink` can carry the same model.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import socket
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from pathlib import Path

import numpy as np

from ...errors import DsoError, FlukeRejected, ProtocolError
from ...waveform import Capture, Trace
from .codec import (SampleBlock, SetupNode, TraceAdmin, decode_admin, decode_epson, decode_samples,
                    explain_error, parse_reading, parse_setup, png_bytes, sample_mask, setup_text,
                    split_waveform, status_flags)
from .link import FlukeLink, Reply, SerialLink
from .setup_map_123 import decode_positions, decode_scales, decode_settings

log = logging.getLogger(__name__)

# the QM number of each reading; 13-18 and 23-28 exist only while TrendPlot is on
_READING_NAMES = ("main", "sub", "max", "avg", "min", "max_time", "avg_time", "min_time")
READING_FIELDS: dict[str, int] = {f"{channel}.{name}": first + i
                                  for channel, first in (("A", 11), ("B", 21))
                                  for i, name in enumerate(_READING_NAMES)}
_MAIN_AND_SUB = tuple(name for name in READING_FIELDS if name.endswith((".main", ".sub")))
_NOT_AVAILABLE = 2             # the acknowledge for a reading the meter does not have in its present state

_INPUTS = {"A": 1, "B": 2}              # input -> capture channel
_NORMAL_TRACE = {"A": 11, "B": 21}      # QW numbers: the present trace
_MINMAX_TRACE = {"A": 10, "B": 20}      # its min/max record; the TrendPlot record while TrendPlot is on

_MODEL_ID = "fluke123"                  # the registry's model id, which a service link carries
_SETUP_REGISTERS = range(1, 11)
_SETUP_SUFFIX = ".fluke-setup.json"
_SETUP_FORMAT = 1

# IS status bits
_REMOTE, _TRIGGERED, _ON = 16, 4096, 8192


@dataclass(frozen=True)
class MeterStatus:
    word: int                  # the IS reply as sent
    flags: list[str]           # the names of its documented bits
    triggered: bool
    on: bool
    remote: bool


@dataclass(frozen=True)
class TrendRecord:
    """One input's TrendPlot as downloaded: a minimum and a maximum per time step. Each record has its own
    scaling and step: the meter rescales a running TrendPlot and doubles its step as the record fills."""

    channel: str                    # "A" or "B"
    unit: str
    step_s: float                   # seconds per pair
    # Meter-clock time of the first pair (None if the stamp is unreadable); that clock may never have been
    # set. Derived: the meter stamps a record with the time of its newest pair (on the bench the stamp
    # matched the meter clock at download), so this is meter_stamp - filled pairs x step_s.
    meter_start: datetime | None
    minimum: np.ndarray             # float; NaN (at both ends) where the meter has no value
    maximum: np.ndarray
    meter_stamp: datetime | None = None     # the record's own stamp: the time of its newest pair


@dataclass(frozen=True)
class SetupBlock:
    """A setup as the meter sent it. Only `raw`, unchanged, may ever go back to a meter."""

    raw: bytes                      # the whole QS reply: `#0`, the nodes, the final CR
    nodes: list[SetupNode]
    text: str                       # the readable words of the closing node


def _check_destination(path: Path) -> None:
    """Refuse a file that cannot be written, before anything slow is done for it."""
    if path.is_dir():
        raise IsADirectoryError(f"{path} is a folder, not a file")
    if not path.parent.is_dir():
        raise FileNotFoundError(f"the folder {path.parent} does not exist")


def _write_whole(path: Path, data: bytes) -> None:
    """Write `data` to a temporary file beside `path` and move it onto `path` only once it is all written, so
    a full disk or an interruption cannot destroy an earlier file. The temporary file is removed on failure,
    and that never hides the error that caused it."""
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(name).unlink()
        raise


class Fluke123:
    """A Fluke 123 at the end of an open link. Not thread safe."""

    MODEL = "Fluke 123"

    def __init__(self, link: FlukeLink):
        self._link = link
        # A link through the FreeScope service says which model it is: the service only opens a port whose
        # ID passed. Reading the identity there would queue for the meter, so it waits until it is wanted.
        if getattr(link, "model", None) != _MODEL_ID:
            if self.identity.split(";")[0].strip().upper() != self.MODEL.upper():
                raise ProtocolError(f"The meter identifies as {self.identity!r}, not as a {self.MODEL}")

    @cached_property
    def identity(self) -> str:
        return self._link.identity

    @cached_property
    def firmware(self) -> str:
        fields = self.identity.split(";")
        return fields[1].strip() if len(fields) > 1 else ""

    @property
    def service_lost(self) -> str | None:
        """Why the connection to the FreeScope service stopped working, or None while it is usable.

        A meter on a serial port this program opened itself has no connection of that kind to lose, and its
        link says so by not having one: `SerialLink.lost` is that link's baud state, kept for the service
        slot and the link's own callers, and reading it here would end a log over a meter whose speed the
        host merely cannot confirm."""
        return getattr(self._link, "service_lost", None)

    @classmethod
    def connect(cls, instrument: str = "fluke123", *, direct: bool = False, port: str | None = None,
                fake: bool = False, fake_mode: str = "scope", name: str | None = None, kind: str = "client",
                share: bool = False, wait_s: float | None = None,
                on_wait: Callable[[dict | None], None] | None = None,
                expect_port: str | None = None, cancel: threading.Event | None = None,
                on_socket: Callable[[socket.socket], None] | None = None) -> Fluke123:
        """The configured meter `instrument`, through the FreeScope service (started on demand), which lets
        several programs take turns. With `fake` a simulated meter of this program's own. With `direct` the
        serial port `port` is opened here, which is refused while the service has it open.

        `name`, `kind`, `share`, `wait_s` and `on_wait` are as for `Scope.open`: a `client` that does not
        `share` holds the meter until it is closed (and queues for it here); the others take it for one
        command, or for a `hold()`. `expect_port`: the serial port the caller believes the meter is on (it read
        the registry, or was told a port); the service refuses the connection if it has the meter on another.
        `cancel` and `on_socket` are as for `RemoteTransport.connect`."""
        if fake:
            return cls.open(None, fake=True, fake_mode=fake_mode)
        from ...service import launch
        from ...service.protocol import check_cancel
        from .remote import ServiceFlukeLink, refuse_port_held_by_service
        if direct:
            if port:
                refuse_port_held_by_service(port, cancel=cancel, on_socket=on_socket)
            check_cancel(cancel)
            return cls.open(port, fake=False, fake_mode=fake_mode)
        watched = {} if cancel is None and on_socket is None else {"cancel": cancel, "on_socket": on_socket}
        for attempt in range(2):
            check_cancel(cancel)
            ep = launch.ensure_service(**watched)
            try:
                link = ServiceFlukeLink.connect(
                    ep, instrument, name=name or Path(sys.argv[0]).stem or "python", kind=kind, share=share,
                    wait_s=wait_s, on_wait=on_wait, expect_port=expect_port, cancel=cancel, on_socket=on_socket)
            except DsoError as e:
                # the service may have idle-stopped between finding it and the hello: find/start it once more
                if attempt == 0 and str(e).startswith("lost connection to the scope service"):
                    continue
                raise
            try:
                return cls(link)
            except BaseException:
                link.close()                # never keep the meter locked for a link nobody gets
                raise
        raise AssertionError("unreachable")

    @classmethod
    def open(cls, port: str | None, *, fake: bool = False, fake_mode: str = "scope") -> Fluke123:
        """The meter on serial port `port`, or with `fake` a simulated one in `fake_mode`."""
        if fake:
            from .sim123 import fake_link
            return cls(fake_link(mode=fake_mode))
        if not port:
            raise ValueError("a serial port is required to open a Fluke 123 (for example COM6)")
        link = SerialLink(port)
        link.open()
        try:
            return cls(link)
        except BaseException:
            link.close()                    # never leave the port open (and the meter at 19200)
            raise

    @classmethod
    def switch_on(cls, port: str | None, *, fake: bool = False, fake_mode: str = "scope",
                  stay_open: bool = False) -> Fluke123 | None:
        """Switch on a meter that is off (SO; it only switches on while on its power adapter). A meter that is
        off hears nothing but SO, at 1200 baud, so the port is opened and SO sent without identifying it.
        After the settle time the port is closed and None returned, or, with `stay_open`, the meter is
        identified as `open()` does and returned. With `fake` the simulated meter starts off."""
        if fake:
            from .sim123 import fake_link
            link = fake_link(mode=fake_mode, identify=False, powered_off=True)
        else:
            if not port:
                raise ValueError("a serial port is required to open a Fluke 123 (for example COM6)")
            link = SerialLink(port)
            link.open(identify=False)
        try:
            link.power_on()
            if not stay_open:
                link.close()
                return None
            link.identify()
            return cls(link)
        except BaseException:
            link.close()
            raise

    def close(self) -> None:
        self._link.close()

    def hold(self, wait_s: float | None = None) -> contextlib.AbstractContextManager[None]:
        """Keep the meter for a job of several commands, so that no other program's command comes between
        them. Through the service, a meter that is not granted within `wait_s` (None: the `wait_s` given to
        `connect`) raises `ScopeBusy`. On a direct link there is nothing to take."""
        hold = getattr(self._link, "hold", None)
        return contextlib.nullcontext() if hold is None else hold(wait_s)

    def ask_release(self) -> bool:
        """Ask the meter's current holder to let go (True when it listens for release requests). Through the
        service only: a meter reached directly has no one to ask."""
        ask = getattr(self._link, "ask_release", None)
        return False if ask is None else ask()

    def override(self) -> dict | None:
        """Take the meter from its holder (FreeScope only), without waiting for it; `release()` lets go again.
        Nothing is sent to the meter. Returns the revoked holder, or None when nobody was revoked."""
        over = getattr(self._link, "override", None)
        return None if over is None else over()

    def release(self) -> None:
        """Let go of the meter taken by `override()` (a no-op otherwise)."""
        release = getattr(self._link, "release", None)
        if release is not None:
            release()

    def abort(self) -> None:
        """Cut the connection from another thread while a request is outstanding: nothing is waited for, and
        the service finishes the transaction it is in by itself."""
        abort = getattr(self._link, "abort", None)
        if abort is not None:
            abort()

    def __enter__(self) -> Fluke123:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---- identity and status ----------------------------------------------------------------------

    def interface_version(self) -> str:
        return self._line("CV")

    def status(self) -> MeterStatus:
        word = self._word("IS")
        return MeterStatus(word, status_flags(word), triggered=bool(word & _TRIGGERED),
                           on=bool(word & _ON), remote=bool(word & _REMOTE))

    def error_word(self) -> tuple[int, str]:
        """The ST error word and its meaning. Reading it clears it on the meter."""
        word = self._word("ST")
        return word, explain_error(word)

    # ---- readings ---------------------------------------------------------------------------------

    def reading(self, name: str) -> float | None:
        """One of `READING_FIELDS`. None when the meter has no value; `FlukeRejected` when it refuses."""
        self._check_reading_names((name,))
        # A real 123 sometimes refuses a good QM with acknowledge 1 in TrendPlot, then accepts it.
        return parse_reading(self._line(f"QM {READING_FIELDS[name]}", retry_rejected=True))

    def readings(self, names: Iterable[str] | None = None) -> dict[str, float | None]:
        """The named readings; by default each input's main and sub reading, and the TrendPlot
        statistics while TrendPlot is on. A reading the meter does not have is None."""
        if names is not None:
            names = tuple(names)
            self._check_reading_names(names)
        values: dict[str, float | None] = {}
        with self.hold():
            if names is None:
                names = tuple(READING_FIELDS) if self.trend_active() else _MAIN_AND_SUB
            for name in names:
                try:
                    values[name] = self.reading(name)
                except FlukeRejected as e:
                    if e.ack != _NOT_AVAILABLE:
                        raise
                    values[name] = None
        return values

    def trend_active(self) -> bool:
        """True while TrendPlot is on, which is when the meter accepts its statistics."""
        try:
            self.reading("A.max")
        except FlukeRejected as e:
            if e.ack != _NOT_AVAILABLE:
                raise
            return False
        return True

    @staticmethod
    def _check_reading_names(names: Iterable[str]) -> None:
        unknown = [name for name in names if name not in READING_FIELDS]
        if unknown:
            raise ValueError(f"unknown reading {', '.join(map(repr, unknown))}; "
                             f"choose from {', '.join(READING_FIELDS)}")

    # ---- captures ---------------------------------------------------------------------------------

    def capture(self, channels: str = "A", *, minmax: bool = False) -> tuple[Capture, dict[str, str]]:
        """The present trace of input "A", "B" or both ("AB"; A is channel 1, B channel 2), and the
        settings to store with it. With `minmax` each trace carries its min/max envelope and `volts` is
        the midpoint. A trace with any overloaded or invalid sample is refused. The two inputs are
        downloaded one after the other.

        While TrendPlot is on the meter still gives the present trace, but its min/max record is then the
        TrendPlot: use `trend()` for that.
        """
        if channels not in ("A", "B", "AB"):
            raise ValueError(f'channels must be "A", "B" or "AB", not {channels!r}')
        traces: dict[int, Trace] = {}
        with self.hold():                       # the status and both traces, with nothing in between
            triggered = self.status().triggered
            settings = {"Instrument": self.MODEL, "Fluke identity": self.identity}
            for letter in channels:
                admin, block = self._waveform((_MINMAX_TRACE if minmax else _NORMAL_TRACE)[letter])
                if admin.is_trend:
                    raise ProtocolError("TrendPlot is on: use trend() to download the TrendPlot record, "
                                        "or capture without min/max for the present trace")
                if block.minmax != minmax:
                    raise ProtocolError(f"Fluke Channel {letter} came back {'with' if block.minmax else 'without'} "
                                        "min/max pairs, which was not asked for")
                channel = _INPUTS[letter]
                traces[channel] = self._trace(letter, admin, block)
                settings[f"Channel {channel} label"] = letter
                settings[f":CHANnel{channel}:COUPling"] = "DC" if admin.dc else "AC"
                # one of each per capture: the first input's
                settings.setdefault("Fluke first sample (s from trigger)", f"{admin.x_zero:g}")
                settings.setdefault("Fluke waveform clock",
                                    f"{admin.stamp:%Y%m%d %H%M%S}" if admin.stamp else "unreadable")
            raw_setup = self.setup().raw
        if len({(len(trace.volts), trace.srate, trace.trigger_index) for trace in traces.values()}) > 1:
            raise ProtocolError("Fluke inputs A and B came back with different timebases (was the meter's "
                                "setup changed during the transfer?). Try again.")
        scales = decode_scales(raw_setup)
        positions = decode_positions(raw_setup)
        for channel, trace in traces.items():
            if trace.unit == "V" and channel in scales:
                settings[f":CHANnel{channel}:SCALe"] = f"{scales[channel]:g}"
            if channel in positions:
                settings[f":CHANnel{channel}:POSition"] = f"{positions[channel]:g}"
        settings.update(decode_settings(raw_setup))
        return Capture(traces, triggered, fresh=None), settings

    def trend(self, channel: str) -> TrendRecord:
        """The TrendPlot record of input "A" or "B", while TrendPlot is on."""
        if channel not in _INPUTS:
            raise ValueError(f'channel must be "A" or "B", not {channel!r}')
        admin, block = self._waveform(_MINMAX_TRACE[channel])
        if not admin.is_trend:
            raise ProtocolError("TrendPlot is not on")
        if not block.minmax:
            raise ProtocolError("Fluke TrendPlot record does not hold min/max pairs")
        pairs = self._scaled(admin, block).reshape(-1, 2)
        pairs[~sample_mask(block, trend=True).reshape(-1, 2).all(axis=1)] = np.nan
        # Pairs that hold no value keep their slots in the time grid, so the record spans up to the last
        # filled slot, not as many slots as there are filled pairs.
        populated = np.flatnonzero((block.values.reshape(-1, 2) != block.invalid).all(axis=1))
        filled = int(populated[-1]) + 1 if len(populated) else 0
        start =admin.stamp - timedelta(seconds=filled * admin.x_resolution) if admin.stamp else None
        return TrendRecord(channel, admin.y_unit, admin.x_resolution, start,
                           minimum=pairs[:, 0].copy(), maximum=pairs[:, 1].copy(), meter_stamp=admin.stamp)

    def _waveform(self, number: int) -> tuple[TraceAdmin, SampleBlock]:
        # A 123 that is busy re-acquiring refuses a good QW, then accepts it.
        payload = self._link.exchange(f"QW {number}", Reply.BLOCKS, retry_rejected=True)
        admin_data, sample_data = split_waveform(payload)
        if admin_data is None or sample_data is None:
            raise ProtocolError(f"Fluke returned only part of the waveform for QW {number}")
        admin, block = decode_admin(admin_data), decode_samples(sample_data)
        if not (admin.x_resolution > 0 and admin.y_resolution > 0):
            raise ProtocolError(f"Fluke waveform resolution must be positive (x {admin.x_resolution:g}, "
                                f"y {admin.y_resolution:g})")
        if admin.x_unit != "s":
            raise ProtocolError(f"Fluke waveform is not a time trace (its x unit is {admin.x_unit})")
        return admin, block

    @staticmethod
    def _scaled(admin: TraceAdmin, block: SampleBlock) -> np.ndarray:
        return admin.y_zero + block.values.astype(float) * admin.y_resolution

    @classmethod
    def _trace(cls, letter: str, admin: TraceAdmin, block: SampleBlock) -> Trace:
        if not sample_mask(block, trend=False).all():
            raise ProtocolError(f"Fluke Channel {letter} contains overloaded or invalid samples. "
                                "Check its range and try again.")
        values, envelope = cls._scaled(admin, block), None
        if block.minmax:
            envelope = values[0::2].copy(), values[1::2].copy()
            values = (envelope[0] + envelope[1]) / 2
        if len(values) < 2:
            raise ProtocolError(f"Fluke Channel {letter} waveform has fewer than 2 samples")
        # FreeScope keeps the trigger as a sample index; capture() keeps the exact time in its settings.
        return Trace(_INPUTS[letter], values, 1.0 / admin.x_resolution, 0.0, -admin.y_zero,
                     trigger_offset=round(-admin.x_zero / admin.x_resolution),
                     sample_resolution=admin.y_resolution, unit=admin.y_unit, envelope=envelope)

    # ---- screen -----------------------------------------------------------------------------------

    def screenshot(self) -> np.ndarray:
        """The meter's screen as a 240 x 240 bool image, True = ink. The transfer takes about 20 s."""
        return decode_epson(self._link.exchange("QP 0,0", Reply.SCREEN, retry_rejected=True))

    def save_screenshot(self, path: str | Path) -> Path:
        """Save the screen as a PNG, adding ".png" to a name without it, and return the file's path.
        Nothing is written unless the whole screen arrived, and an earlier file stays unless the new one is
        written whole."""
        path = Path(path)
        if path.suffix.lower() != ".png":
            path = path.with_name(path.name + ".png")
        _check_destination(path)                # before the transfer, which takes about 20 s
        _write_whole(path, png_bytes(self.screenshot()))
        return path

    # ---- setups -----------------------------------------------------------------------------------

    def setup(self, register: int | None = None) -> SetupBlock:
        """The present setup, or the one stored in register 1 to 10."""
        command = "QS" if register is None else f"QS {self._register(register)}"
        try:
            raw = self._link.exchange(command, Reply.SETUP, retry_rejected=True)
        except FlukeRejected as e:
            # On the bench every empty register answered acknowledge 2 with error word 0. Any other word is a
            # different refusal and keeps the meter's own explanation.
            if register is not None and e.ack == _NOT_AVAILABLE:
                if e.error_word == 0:
                    raise FlukeRejected(command, e.ack, 0, f"setup register {register} is empty") from e
                if e.error_word is None:
                    raise FlukeRejected(command, e.ack, None, f"setup register {register} may be empty (the "
                                        "meter's error word could not be read to say why it refused)") from e
            raise
        nodes = parse_setup(raw)
        return SetupBlock(raw, nodes, setup_text(nodes))

    def settings(self) -> dict[str, str]:
        """The present settings that the bench session decoded (setup_map_123); a code never seen
        on the bench shows as "unknown (0x..)"."""
        return decode_settings(self.setup().raw)

    def save_setup(self, path: str | Path) -> Path:
        """Save the present setup to a file, adding ".fluke-setup.json" to a name without it, and
        return the file's path. Nothing is written unless the whole setup arrived, and
        an earlier file stays unless the new one is written whole."""
        path = Path(path)
        if not path.name.lower().endswith(_SETUP_SUFFIX):
            path = path.with_name(path.name + _SETUP_SUFFIX)
        _check_destination(path)
        block = self.setup()
        saved = {"format": _SETUP_FORMAT, "model": self.MODEL, "firmware": self.firmware,
                 "saved": datetime.now().isoformat(timespec="seconds"), "text": block.text,
                 "settings": decode_settings(block.raw), "raw_hex": block.raw.hex(),
                 "sha256": hashlib.sha256(block.raw).hexdigest()}
        _write_whole(path, json.dumps(saved, indent=2, ensure_ascii=False).encode("utf-8"))
        return path

    def load_setup(self, path: str | Path) -> None:
        """Give the meter the setup in a file from `save_setup`, byte for byte. `ValueError`, with
        nothing sent, unless the file is unchanged and from this model and firmware."""
        self._link.program_setup(self._read_setup_file(Path(path)))

    def _read_setup_file(self, path: Path) -> bytes:
        """The setup block in the file. The manual warns that a wrong or altered block can crash the
        meter, so every check is made here, before the meter hears anything."""
        def refuse(reason: str) -> ValueError:
            return ValueError(f"{path.name} was not sent to the meter: {reason}")

        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, RecursionError) as e:         # not UTF-8, or not JSON
            raise refuse(f"it is not a Fluke setup file ({e})") from e
        if not isinstance(saved, dict):
            raise refuse("it is not a Fluke setup file")
        version, model, firmware = (saved.get(key) for key in ("format", "model", "firmware"))
        if type(version) is not int or version != _SETUP_FORMAT:        # True and 1.0 equal 1
            raise refuse(f"unknown setup file format {version!r} (this FreeScope reads {_SETUP_FORMAT})")
        if model != self.MODEL:
            raise refuse(f"it is for a {model!r}, and the connected meter is a {self.MODEL}")
        if not self.firmware or firmware != self.firmware:
            raise refuse(f"it was saved with firmware {firmware!r}, and the connected meter has "
                         f"{self.firmware!r}; they must be the same")
        try:
            raw = bytes.fromhex(saved.get("raw_hex"))
        except (TypeError, ValueError) as e:
            raise refuse("its setup block (raw_hex) is missing or unreadable") from e
        if saved.get("sha256") != hashlib.sha256(raw).hexdigest():
            raise refuse("its setup block does not match its sha256: the file was changed or damaged")
        try:
            parse_setup(raw)
        except ProtocolError as e:
            raise refuse(f"its setup block is damaged ({e})") from e
        return raw

    # ---- actions ----------------------------------------------------------------------------------

    def auto_set(self) -> None:
        self._do("AS")

    def default_setup(self) -> None:
        self._link.settle_command("DS")

    def reset(self) -> None:
        self._link.settle_command("RI")

    def arm(self) -> None:
        """Arm the trigger for a single shot."""
        self._do("AT")

    def force_trigger(self) -> None:
        self._do("TA")

    def clear_memory(self) -> None:
        """Clear all the meter's memories."""
        self._do("CM")

    def power_off(self) -> None:
        """Switch the meter off (GD). It goes back to 1200 baud first, and nothing is sent afterwards: the
        meter is off and at 1200, so closing leaves it alone. To switch it on again use `switch_on()`, which
        works on a meter that is off. Per the manual; not verified on a real meter."""
        self._link.power_off()

    def keypad(self, locked: bool) -> None:
        """Lock the keypad (remote; F4 stays live) or hand it back."""
        self._do("GR" if locked else "GL")

    def store_setup(self, register: int) -> None:
        self._do(f"SS {self._register(register)}")

    def recall_setup(self, register: int) -> None:
        self._do(f"RS {self._register(register)}")

    @staticmethod
    def _register(register: int) -> int:
        if isinstance(register, bool) or not isinstance(register, int) or register not in _SETUP_REGISTERS:
            raise ValueError(f"setup register must be 1 to 10, not {register!r}")
        return int(register)

    # ---- clock ------------------------------------------------------------------------------------

    def clock(self) -> datetime:
        """The meter's clock, as naive local time. Date and time are separate commands, so the date
        is read again after the time; if midnight passed in between, the time is read again and
        paired with the new date."""
        with self.hold():
            date, clock, after = self._line("RD"), self._line("RT"), self._line("RD")
            if after != date:
                date, clock = after, self._line("RT")
        try:
            year, month, day = (int(part) for part in date.split(","))
            hour, minute, second = (int(part) for part in clock.split(","))
            return datetime(year, month, day, hour, minute, second)
        except ValueError as e:
            raise ProtocolError(f"Fluke returned an unreadable clock: date {date!r}, time {clock!r}") from e

    def sync_clock(self, now: datetime | None = None) -> datetime:
        """Set the meter's clock to `now` (default: this computer's local time, to the second) and
        return what it showed before."""
        with self.hold():
            previous = self.clock()
            if now is None:
                now = datetime.now()        # taken after the reads above, which take a while
            self._do(f"WD {now.year},{now.month},{now.day}")
            self._do(f"WT {now.hour},{now.minute},{now.second}")
        return previous

    # ---- transactions -----------------------------------------------------------------------------

    def _do(self, command: str) -> None:
        self._link.exchange(command, Reply.ACK)

    def _line(self, command: str, *, retry_rejected: bool = True) -> str:
        # Every query here only reads, and a real 123 now and then refuses one (ack 1) that it then
        # accepts, so retrying is safe and the default. ST is the exception: asking again would clear it.
        return self._link.exchange(command, Reply.LINE, retry_rejected=retry_rejected).decode("ascii", "replace")

    def _word(self, command: str) -> int:
        """A reply that is one unsigned number."""
        text = self._line(command, retry_rejected=command != "ST").strip()
        if not text.isdecimal():
            raise ProtocolError(f"Fluke returned an unreadable {command} reply {text!r}")
        return int(text)
