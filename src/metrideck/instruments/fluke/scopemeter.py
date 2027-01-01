"""A Fluke ScopeMeter at the end of an open link: identity, status, readings, captures, TrendPlot,
screenshots, setups, front-panel actions and the clock.

Every number and rule that differs between ScopeMeter families comes from the class's `PROFILE` (see
`profiles.py`), so this one class drives any of them; `f123.Fluke123` is this class bound to `PROFILE_123`.
Every command goes through the link's `exchange()`, so a different `FlukeLink` can carry the same model.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from functools import cached_property
from pathlib import Path

import numpy as np

from ...errors import DisplayChanged, DsoError, FlukeError, FlukeRejected, ProtocolError, RecordingWouldStop, ScopeTimeout
from ...names import program_name
from ...waveform import Capture, Trace
from .codec import (WAVEFORM_FRAMINGS, ReadingInfo, SampleBlock, SetupNode, TraceAdmin, decode_admin,
                    decode_epson, decode_fbrle2d, decode_samples, edit_setup, explain_error, parse_reading,
                    parse_reading_table, parse_setup, png_bytes, sample_mask, setup_text, split_waveform, status_flags)
from .link import FlukeLink, Reply, SerialLink
from .profiles import PROFILES, SERIES_II_READING_SOURCES, FlukeProfile
from .setup_map_123 import WRITABLE_123, decode_positions, decode_scales, decode_settings
from .setup_map_190 import (AUTO_NODE_190, AUTO_OFF_190, DEPENDENT_NODES_190, READING_SLOT_MAP_190, WRITABLE_190,
                            auto_on_190, decode_positions as decode_positions_190, decode_reading_slots_190,
                            decode_scales as decode_scales_190, decode_settings as decode_settings_190,
                            encode_dmm_190, encode_reading_slot_190, encode_scope_view_190,
                            parse_dmm_function_190, parse_reading_spec_190, screen_seconds_190)
from .setup_map_199c import (DEPENDENT_NODES_199C, WRITABLE_199C, decode_positions as decode_positions_199c,
                             decode_reading_slots_199c, decode_scales as decode_scales_199c,
                             decode_settings as decode_settings_199c, encode_reading_slot_199c,
                             parse_reading_spec_199c, write_blocker_199c, AUTO_NODE_199C, AUTO_OFF_199C,
                             auto_on_199c, auto_register_help_199c, screen_seconds_199c)
from .units import _TIME_UNITS, _eng
from .writable import SetReadbackError, WritableSetting, choices, parse_value

log = logging.getLogger(__name__)

_NOT_AVAILABLE = 2             # the acknowledge for a reading the meter does not have in its present state
_PARAMETER_COUNT = 32           # error word bit 32: "invalid number of parameters" (codec ERROR_BITS)

# The phase of a settings write, attached as `.phase` to every exception that leaves `set_settings`, `set_dmm` or
# `exit_dmm` after its backup was written (final review finding 7, with the phase fix): the write ended before any
# PS was sent, a PS is going out or has gone with its outcome unknown (an interrupt or a lost acknowledge
# mid-send), or a PS was acknowledged and its read-back has not verified it yet. A caller can tell an unsent write
# from a sent setup that awaits verification - and from one whose fate is unknown - by this alone.
PHASE_BEFORE_PS = "before PS"
PHASE_RECALLED = "setup register recalled to leave AUTO, PS not sent"   # the meter changed; the backup has its setup
PHASE_PS_UNCERTAIN = "PS sent or sending, outcome uncertain"
PHASE_PS_SENT = "PS sent, not verified"

# IS status bits
_REMOTE, _TRIGGERED, _ON = 16, 4096, 8192
_HOLD = 256                    # IS bit 8: the 190 family's "Instrument in HOLD" (190 reference p. 23)
_RECORDING = 4                 # IS bit 4: a TrendPlot is recording (the 199C's "Recording", fixtures/199c/README.md)

# What a caller says when a meter's display is held: every value it answers may be one it froze rather than
# one it is measuring now. One sentence, said the same way by the CLI, the panel and a log row.
HELD_MESSAGE = "the meter display is held (frozen) — Arm or press HOLD/RUN to continue"

_SETUP_SUFFIX = ".fluke-setup.json"
_SETUP_FORMAT = 1

# What one TrendPlot step holds, as `FlukeProfile.trend_tuple` names it: the samples per step. A step this
# MetriDeck cannot lay out into minimum and maximum is refused by name rather than read as a pair.
_TREND_TUPLES: dict[str, int] = {"minmax": 2, "min_avg_max": 3}


def _slot_words(info: ReadingInfo | None, sources: dict[int, str]) -> str:
    """One display slot of a `QM` table, in words, for the refusal that compares two of those tables. `sources`
    is the profile's `reading_sources`: what its meter's source numbers mean."""
    if info is None:
        return "no reading"
    source = sources.get(info.source, f"source {info.source}")
    return source if info.valid else f"{source}, empty"


def _slot_difference(before: ReadingInfo | None, after: ReadingInfo | None, sources: dict[int, str]) -> str:
    """How one display slot differs between two `QM` tables: its source and whether it is filled in words, and
    any other field of the table that moved (unit, characteristic, presentation, resolution) by name, so a
    change that keeps the source still says what changed."""
    words = f"{_slot_words(before, sources)} then {_slot_words(after, sources)}"
    if before is None or after is None:
        return words
    others = [f"{field} {getattr(before, field)} then {getattr(after, field)}"
              for field in ("unit", "characteristic", "presentation", "resolution")
              if getattr(before, field) != getattr(after, field)]
    if _slot_words(before, sources) == _slot_words(after, sources):
        return ", ".join(others)
    return ", ".join([words, *others])


def _table_change(before: dict[int, ReadingInfo], after: dict[int, ReadingInfo],
                  sources: dict[int, str] = SERIES_II_READING_SOURCES) -> str:
    """What the two `QM` slot tables of one acquisition disagree about: the slots they describe differently,
    as the meter's own reading numbers, sources and whichever other field moved. `sources` names the meter's
    source numbers: a Series II's unless the caller's profile says otherwise."""
    return "; ".join(f"slot {number}: {_slot_difference(before.get(number), after.get(number), sources)}"
                     for number in sorted(set(before) | set(after)) if before.get(number) != after.get(number))


DIFFERENT_SWEEPS = ("at this timebase the meter sends the sweep it is drawing, and inputs A and B came from "
                    "different sweeps: capture one input, or Freeze the meter and capture again")


def _one_sweep(traces: dict[int, Trace], screen_s: float, *, held: bool) -> tuple[dict[int, Trace], str | None]:
    """The traces of one capture checked against the screen they should fill (hardware-notes 199C-7), and the
    `Fluke partial sweep` words when they fall short. From about 100 ms/div the meter sends only what the sweep
    in progress has drawn, so inputs downloaded one after the other can differ in length. When they do on the
    same clock: a held display froze one sweep, and the traces are cut to the shorter one; a running display
    gave different sweeps, which is refused. Inputs on different clocks are left to the caller's check."""
    expected = {channel: round(screen_s * trace.srate) for channel, trace in traces.items()}
    shortest = min(len(trace.volts) for trace in traces.values())
    lengths_differ = len({len(trace.volts) for trace in traces.values()}) > 1
    one_clock = len({(trace.srate, trace.trigger_index) for trace in traces.values()}) == 1
    if lengths_differ and one_clock and any(shortest < steps for steps in expected.values()):
        if not held:
            raise ProtocolError(DIFFERENT_SWEEPS)
        traces = {channel: _cut(trace, shortest) for channel, trace in traces.items()}
    for channel, trace in traces.items():
        steps = len(trace.volts)
        if steps < expected[channel]:
            drawn = _eng(_decimal_s(steps / trace.srate), _TIME_UNITS)
            screen = _eng(_decimal_s(screen_s), _TIME_UNITS)
            return traces, f"{steps} of {expected[channel]} samples ({drawn} of {screen})"
    return traces, None


def _cut(trace: Trace, steps: int) -> Trace:
    """The first `steps` steps of a trace, its min/max envelope cut with it."""
    envelope = None if trace.envelope is None else (trace.envelope[0][:steps], trace.envelope[1][:steps])
    return replace(trace, volts=trace.volts[:steps], envelope=envelope)


def _decimal_s(seconds: float) -> Decimal:
    """A time in seconds as the Decimal `_eng` shows, without the float's last-digit noise (0.4065, not 0.40650001)."""
    return Decimal(f"{seconds:.6g}")


_wall_time = time.time      # module-level so tests can inject a fake clock
_sleep = time.sleep
_CLOCK_LEAD_S = 0.9         # sync_clock sends WT this long before the second it carries


@dataclass(frozen=True)
class SetupMap:
    """The decoders that read one model family's setup nodes: the volt scales and trace positions to keep with
    a capture, and the settings a `settings()` call answers with."""

    scales: Callable[[bytes], dict[int, float]]
    positions: Callable[[bytes], dict[int, float]]
    settings: Callable[[bytes], dict[str, str]]
    writable: Mapping[str, WritableSetting] = field(default_factory=dict)
    write_blocker: Callable[[dict[int, bytes]], str | None] | None = None
    dependent_nodes: frozenset[int] = frozenset()
    # Where the family's Trigger level divisions are measured from (final review finding 3): "source_zero"
    # - the source trace's own zero, the 199C - or "screen_centre" - screen centre, the 123, whose level
    # counts run from the middle of the screen with the source's position between it and the trace zero.
    level_origin: str = "source_zero"
    # The time one screen spans, read from a setup (seconds; None when unreadable). A family that has it gets the
    # partial-sweep rule in `capture()` (hardware-notes 199C-7): from about 100 ms/div a 199C sends the sweep it is
    # drawing, so a trace with fewer steps than the screen holds is labelled, and two such inputs are checked.
    screen_seconds: Callable[[bytes], float | None] | None = None


# Which map reads a model's setup nodes, by the name `FlukeProfile.setup_map` gives it (None, a model with no map,
# is never a key). The 123's is decoded from the bench (`setup_map_123`) and the 199C's from its recorded replies
# (`setup_map_199c`); a model with no map keeps its setup as it came, and is told so when its settings are asked for.
_SETUP_MAPS: dict[str | None, SetupMap] = {
    "123": SetupMap(
        decode_scales,
        decode_positions,
        decode_settings,
        writable=WRITABLE_123,
        dependent_nodes=frozenset({17, 27}),
        level_origin="screen_centre",     # F3: its trigger level counts run from screen centre (setup_map_123)
    ),
    "199c": SetupMap(
        decode_scales_199c,
        decode_positions_199c,
        decode_settings_199c,
        writable=WRITABLE_199C,
        write_blocker=write_blocker_199c,
        dependent_nodes=DEPENDENT_NODES_199C,
        screen_seconds=screen_seconds_199c,
    ),
    "190-2ch": SetupMap(
        decode_scales_190,
        decode_positions_190,
        decode_settings_190,
        writable=WRITABLE_190,
        dependent_nodes=DEPENDENT_NODES_190,
        # its recorded scope trace (sim_data/190-2ch) fills the screen node 111 gives: the 199C's rule fits it
        screen_seconds=screen_seconds_190,
    ),
}


@dataclass(frozen=True)
class SetResult:
    """The decoded settings read back after `set_settings()`, and the backup file written before `PS`. A
    `configure_reading` that found the meter already set as asked wrote and sent nothing: `backup` is None."""

    settings: dict[str, str]
    backup: Path | None
    left_auto: int | None = None      # the register recalled to turn a 199C's AUTO off first, when one was


def writable_names(model_id: str) -> tuple[str, ...]:
    """The writable setting names a model's table holds, in table order, for checking names before a meter
    is opened. Empty for a model with no writable table, and for a model id this MetriDeck has no
    profile for."""
    profile = PROFILES.get(model_id)
    setup_map = _SETUP_MAPS.get(profile.setup_map) if profile is not None else None
    return tuple(setup_map.writable) if setup_map is not None else ()


def writable_choices(model_id: str, settings: dict[str, str]) -> dict[str, tuple[str, ...]]:
    """The picking choices for a model's writable settings, from settings already decoded, with no meter
    traffic. The desk's settings form uses it after a write, whose read-back has changed a probe or a range:
    the choices that depend on them are rebuilt from what the meter now says, before the next write goes
    out. Empty for a model with no writable table."""
    profile = PROFILES.get(model_id)
    setup_map = _SETUP_MAPS.get(profile.setup_map) if profile is not None else None
    if setup_map is None or not setup_map.writable:
        return {}
    current = {str(name): str(value) for name, value in settings.items()}
    return {name: choices(setting, current) for name, setting in setup_map.writable.items()}


def writable_grid(model_id: str, name: str) -> tuple[Decimal, Decimal, Decimal] | None:
    """The (low, high, step) division grid one of a model's writable settings resolves against, from the
    model's own data with no meter traffic (final review finding 4): None for a model with no writable
    table, a setting its table does not name, or a setting with no grid. The desk's settings form uses it
    for Position and Level limits and steps instead of hard-coded ones."""
    profile = PROFILES.get(model_id)
    setup_map = _SETUP_MAPS.get(profile.setup_map) if profile is not None else None
    setting = setup_map.writable.get(name) if setup_map is not None else None
    return setting.grid if setting is not None else None


def level_origin(model_id: str) -> str:
    """Where a model's Trigger level divisions are measured from (final review finding 3): "source_zero" -
    the source trace's own zero, the 199C - or "screen_centre" - screen centre, the 123. A model with no
    setup map keeps the default, "source_zero"."""
    profile = PROFILES.get(model_id)
    setup_map = _SETUP_MAPS.get(profile.setup_map) if profile is not None else None
    return setup_map.level_origin if setup_map is not None else "source_zero"


@dataclass(frozen=True)
class MeterStatus:
    """What the meter's `IS` word says, in words this program's caller can act on.

    `display_held` is the acquisition HOLD of a model that has one (`FlukeProfile.has_hold`: IS bit 8, 190
    reference p. 23): its display, its readings and its traces are frozen where they are, so a value read now
    may be an old one. It is not the MetriDeck meter lock (`hold()`), which is about other programs. A model
    with no HOLD is always False, whatever its status word's bit 8 means for it."""

    word: int                  # the IS reply as sent
    flags: list[str]           # the names of its documented bits
    triggered: bool
    on: bool
    remote: bool
    display_held: bool = False
    recording: bool = False    # a TrendPlot is recording, as IS bit 4 says for a model whose probe reads it (the
                               # 199C); a model that says nothing of the kind is never recording here


@dataclass(frozen=True)
class TrendRecord:
    """One input's TrendPlot as downloaded: a minimum and a maximum per time step. Each record has its own
    scaling and step: the meter rescales a running TrendPlot and doubles its step as the record fills."""

    channel: str                    # the channel's name: "A" or "B" (a 123), "R1" or "R2" (a 199C)
    unit: str
    step_s: float                   # seconds per pair
    # Meter-clock time of the first pair (None if the stamp is unreadable, or if the model's profile says its
    # stamp is neither the end nor the start of its filled grid - `FlukeProfile.trend_stamp`: "unknown" for a
    # Fluke 190 Series II, whose reference never relates the stamp to the grid; a 199C's stamp is its first pair,
    # so it is that pair's time). That clock may never have been set.
    # Derived for a 123: the meter stamps a record with the time of its newest pair (on the bench the stamp
    # matched the meter clock at download), so this is meter_stamp - filled pairs x step_s.
    meter_start: datetime | None
    minimum: np.ndarray             # float; NaN (at both ends) where the meter has no value
    maximum: np.ndarray
    # The record's raw stamp, as the meter sent it. Which step it marks (the first or the newest) depends on the
    # profile's `trend_stamp`; `meter_start` is the first step's time worked out from it, where the model allows that.
    meter_stamp: datetime | None = None


@dataclass(frozen=True)
class Reading:
    """One reading as the meter answered it: its value, and what the meter says that value is.

    `source` is the input the meter reports for it, which is the point for a model that names its readings by
    display slot (a 190 Series II's R1-R4): MetriDeck does not choose what is in a slot, the meter does. A
    model that names its readings by input (a 123's "A.main") carries the same answer in its name. `unit` is
    what the model's slot table reports; a model with no slot table has none to report, so it is None. `valid`
    is about the value: False whenever there is none, whether the meter marked the slot invalid in its table,
    refused the command, or answered it with its no-reading number."""

    name: str
    value: float | None
    source: str
    unit: str | None = None
    valid: bool = True

    def __post_init__(self) -> None:
        # the invariant holds however a Reading is made: no value is never a valid one
        if self.value is None and self.valid:
            object.__setattr__(self, "valid", False)


@dataclass(frozen=True)
class SetupBlock:
    """A setup as the meter sent it. Only `raw`, unchanged, may ever go back to a meter."""

    raw: bytes                      # the whole QS reply: `#0`, the nodes, the final CR
    nodes: list[SetupNode]
    text: str                       # the readable words of the closing node


@dataclass(frozen=True)
class MemoryRegister:
    """One occupied setup/memory register stored on the meter (`QS <n>`). `readable=False`: the meter would
    not show it (`QS <n>` refused with "invalid number of parameters", or answered with the live setup on a
    `qs_shows_live` model), so it may hold a setup, and its text, settings and node count are not known."""

    register: int
    text: str
    settings: dict[str, str]
    nodes: int
    readable: bool = True


def _id_model_field(field: str) -> str:
    """A meter's own model field, in the one spelling a comparison can use: case aside, and with hyphen and
    space taken as the same separator.

    **Which spelling a Series II puts on the wire is not verified on hardware.** The 2012 reference writes its
    type numbers in prose (`Fluke-190-502', `Fluke-190-504', p. 5) and never prints a Series II `ID` reply,
    which is why `profiles._series_190_ii_is` accepts either shape as an assumption to check on the bench.
    This comparison is deliberately as forgiving as that identity check, so the first real `ID` reply settles
    the spelling without anything here having to change."""
    return " ".join(field.replace("-", " ").upper().split())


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


class FlukeScopeMeter:
    """A ScopeMeter at the end of an open link, driven by its profile. Not thread safe.

    A subclass says only which model it is by default (its `PROFILE`, `MODEL` and the instrument `connect`
    looks for when it is not told) and which link opens a port to it: everything else is here, read from the
    profile. A link that already knows the model it reached - one through the MetriDeck service, or a serial
    port opened for a profile - is driven by *that* profile, so a model registered in `profiles.PROFILES` needs
    no subclass to be read.
    """

    PROFILE: FlukeProfile           # each model's class names its own; see profiles.py
    MODEL = ""                      # what this class's model is called, for a caller that has no meter yet

    def __init__(self, link: FlukeLink):
        self._link = link
        # The link's own profile wins over this class's: through the service it is the model the hello reply
        # named, looked up in profiles.PROFILES, which is how a model with no class of its own is driven.
        # A link that names no model (a port opened here, a simulated meter) is asked what it is, and the
        # answer must name this one; reading the identity through the service would queue for the meter, so
        # a link that does name one is believed.
        self._profile = getattr(link, "profile", None) or type(self).PROFILE
        if getattr(link, "model", None) != self._profile.model_id and not self._profile.id_match(self.identity):
            raise ProtocolError(f"The meter identifies as {self.identity!r}, not as a {self.display_name}")

    @property
    def profile(self) -> FlukeProfile:
        """The model this meter drives: every number and rule below comes from it."""
        return self._profile

    @property
    def display_name(self) -> str:
        """What this meter is called in a sentence, a saved setup file and an error."""
        return self._profile.display_name

    def _not_supported(self, what: str) -> ProtocolError:
        """The answer when this MetriDeck has the rule for a feature but not this model's variant of it: named
        by what is missing and which meter wanted it, rather than quietly doing another model's thing."""
        return ProtocolError(f"{what} is not yet supported for {self.display_name}")

    @cached_property
    def identity(self) -> str:
        return self._link.identity

    @cached_property
    def id_model(self) -> str:
        """The first field of the `ID` reply: what the meter calls itself, `Fluke-190-504` for the simulated
        one here. A family whose members differ from each other is saved and re-checked by that, because the
        profile's name covers them all (`FlukeProfile.id_model_in_setup`)."""
        return self.identity.split(";")[0].strip()

    @cached_property
    def firmware(self) -> str:
        fields = self.identity.split(";")
        return fields[1].strip() if len(fields) > 1 else ""

    @property
    def service_lost(self) -> str | None:
        """Why the connection to the MetriDeck service stopped working, or None while it is usable.

        A meter on a serial port this program opened itself has no connection of that kind to lose, and its
        link says so by not having one: `SerialLink.lost` is that link's baud state, kept for the service
        slot and the link's own callers, and reading it here would end a log over a meter whose speed the
        host merely cannot confirm."""
        return getattr(self._link, "service_lost", None)

    @property
    def service_taken_over(self) -> str | None:
        """Why the connection to the MetriDeck service was taken over, or None - and None for a meter on a
        serial port this program opened itself, which has no such connection."""
        return getattr(self._link, "service_taken_over", None)

    @classmethod
    def connect(cls, instrument: str | None = None, *, direct: bool = False, port: str | None = None,
                fake: bool = False, fake_mode: str = "scope", name: str | None = None, kind: str = "client",
                share: bool = False, wait_s: float | None = None,
                on_wait: Callable[[dict | None], None] | None = None,
                expect_port: str | None = None, cancel: threading.Event | None = None,
                on_socket: Callable[[socket.socket], None] | None = None) -> FlukeScopeMeter:
        """The configured meter `instrument` (default: this model's own id in the instrument registry),
        through the MetriDeck service (started on demand), which lets several programs take turns. With
        `fake` a simulated meter of this program's own. With `direct` the serial port `port` is opened here,
        which is refused while the service has it open.

        `name`, `kind`, `share`, `wait_s` and `on_wait` are as for `Scope.open`: a `client` that does not
        `share` holds the meter until it is closed (and queues for it here); the others take it for one
        command, or for a `hold()`. `expect_port`: the serial port the caller believes the meter is on (it read
        the registry, or was told a port); the service refuses the connection if it has the meter on another.
        `cancel` and `on_socket` are as for `RemoteTransport.connect`.

        `instrument` defaults to this class's own model id, which is why a model's class gives `connect` its own
        default (see `f123.Fluke123`): that is the id Plans 1-4 call it with. Through the service the model of
        the slot, which its hello reply carries, chooses the profile: nothing is sent to the meter to find out,
        and no lock is taken."""
        instrument = instrument if instrument is not None else cls.PROFILE.model_id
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
                    ep, instrument, name=name or program_name(), kind=kind, share=share,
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
    def open(cls, port: str | None, *, fake: bool = False, fake_mode: str = "scope") -> FlukeScopeMeter:
        """The meter on serial port `port`, or with `fake` a simulated one in `fake_mode`."""
        if fake:
            from .sim123 import fake_link
            return cls(fake_link(mode=fake_mode))
        if not port:
            raise ValueError(f"a serial port is required to open a {cls.MODEL} (for example COM6)")
        link = cls.serial_link(port)
        link.open()
        try:
            return cls(link)
        except BaseException:
            link.close()                    # never leave the port open (and the meter at its transfer speed)
            raise

    @classmethod
    def serial_link(cls, port: str) -> FlukeLink:
        """The serial link for this model on `port`, not yet opened. A model's own module may override this to
        name the `SerialLink` it imports, which is the name its tests replace."""
        return SerialLink(port, profile=cls.PROFILE)

    @classmethod
    def switch_on(cls, port: str | None, *, fake: bool = False, fake_mode: str = "scope",
                  stay_open: bool = False) -> FlukeScopeMeter | None:
        """Switch on a meter that is off (SO; it only switches on while on its power adapter). A meter that is
        off hears nothing but SO, at 1200 baud, so the port is opened and SO sent without identifying it.
        After the settle time the port is closed and None returned, or, with `stay_open`, the meter is
        identified as `open()` does and returned. With `fake` the simulated meter starts off."""
        if fake:
            from .sim123 import fake_link
            link = fake_link(mode=fake_mode, identify=False, powered_off=True)
        else:
            if not port:
                raise ValueError(f"a serial port is required to open a {cls.MODEL} (for example COM6)")
            link = cls.serial_link(port)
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
        """Take the meter from its holder (MetriDeck only), without waiting for it; `release()` lets go again.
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

    def __enter__(self) -> FlukeScopeMeter:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---- identity and status ----------------------------------------------------------------------

    def interface_version(self) -> str:
        """The remote interface version (CV). A model whose profile says it has no `CV` is not asked at all:
        the answer is "" and nothing is sent."""
        return "" if not self.profile.has_cv else self._line("CV")

    def status(self) -> MeterStatus:
        word = self._word("IS")
        return MeterStatus(word, status_flags(word, framing=self.profile.framing),
                           triggered=bool(word & _TRIGGERED),
                           on=bool(word & _ON), remote=bool(word & _REMOTE),
                           # bit 8 is only the frozen display for a model whose status table says so: a 123
                           # gives that bit no name at all, and is never shown as held
                           display_held=self.profile.has_hold and bool(word & _HOLD),
                           recording=self.profile.trend_probe == "is_recording" and bool(word & _RECORDING))

    def error_word(self) -> tuple[int, str]:
        """The ST error word and its meaning. Reading it clears it on the meter."""
        word = self._word("ST")
        return word, explain_error(word)

    # ---- readings ---------------------------------------------------------------------------------

    def reading(self, name: str) -> float | None:
        """One of `PROFILE.reading_fields`. None when the meter has no value; `FlukeRejected` when it
        refuses."""
        self._check_reading_names((name,))
        # A real 123 sometimes refuses a good QM with acknowledge 1 in TrendPlot, then accepts it.
        return parse_reading(self._line(f"QM {self.profile.reading_fields[name]}", retry_rejected=True))

    def readings(self, names: Iterable[str] | None = None) -> dict[str, float | None]:
        """The named readings; by default each input's main and sub reading, and the TrendPlot
        statistics while TrendPlot is on. A reading the meter does not have is None."""
        if names is not None:
            names = tuple(names)
            self._check_reading_names(names)
        values: dict[str, float | None] = {}
        with self.hold():
            if names is None:
                every = tuple(self.profile.reading_fields)
                plain = self._main_and_sub()
                # The statistics that exist only while TrendPlot runs are asked for only while it runs. A model
                # whose readings are all there either way - a 190 Series II's four display slots - is not asked
                # whether TrendPlot is on, which for that model would be a waveform download.
                names = every if len(plain) == len(every) or self.trend_active() else plain
            for name in names:
                try:
                    values[name] = self.reading(name)
                except FlukeRejected as e:
                    if e.ack != _NOT_AVAILABLE:
                        raise
                    values[name] = None
        return values

    def _main_and_sub(self) -> tuple[str, ...]:
        """The readings a meter that is not trend-recording still has: each input's main and sub one. A model
        that names its readings by display slot (a 190 Series II's R1-R4) has no such suffix to select on, and
        all of its slots hold a reading whether or not TrendPlot runs, so they are all of them."""
        named = tuple(name for name in self.profile.reading_fields if name.endswith((".main", ".sub")))
        return named or tuple(self.profile.reading_fields)

    def _slot_sources(self) -> dict[int, ReadingInfo]:
        """What `QM` with no numbers says about every reading this meter has, by reading number: which input
        is in each display slot, in what unit, and whether the meter has a valid value for it (190 reference
        pp. 29-31)."""
        return {info.number: info for info in parse_reading_table(self._line("QM"), framing=self.profile.framing)}

    @property
    def reads_slots(self) -> bool:
        """Whether this model names its readings by display slot rather than by input, which decides how a log
        reads them: a model that names them by slot (a 190 Series II's R1-R4) cannot say what is in a slot from
        its name, so its values come bracketed by the `QM` source table (`readings_with_sources()`), while a
        model that names them by input (a 123's "A.main") is read by name, exactly as it always was. Decided by
        the profile's reading names and inputs, never by a model name."""
        fields, inputs = self.profile.reading_fields, self.profile.inputs
        return not all(name.partition(".")[0] in inputs for name in fields)

    def reading_sources(self) -> dict[str, str]:
        """Which input each of this meter's readings reads, keyed by the profile's reading names.

        A model that names its readings by input (a 123's "A.main") is answered from the name, and nothing is
        sent. A model that names them by display slot (a 190 Series II's R1-R4) cannot be answered that way -
        the meter, not MetriDeck, chooses what is in each slot - so its `QM` reply with no numbers is asked
        for. A slot the meter does not report is left out: there is no reading there to name.

        `readings_with_sources()` is the same answer together with the values."""
        fields, inputs = self.profile.reading_fields, self.profile.inputs
        if all(name.partition(".")[0] in inputs for name in fields):
            return {name: name.partition(".")[0] for name in fields}
        sources = {number: self.profile.reading_sources.get(info.source, f"source {info.source}")
                   for number, info in self._slot_sources().items()}
        return {name: sources[number] for name, number in fields.items() if number in sources}

    def readings_with_sources(self) -> dict[str, Reading]:
        """Every reading this meter has, each with the input the meter says it reads.

        One acquisition, so a value and the source the meter gives it cannot come from two different states of
        the meter. A model that names its readings by display slot (a 190 Series II) is asked three times,
        because no Fluke query answers a value and its source together: `QM` for the slot table, `QM <no>` for
        the values, and `QM` for the slot table again (ruling T2-c). If the two tables disagree the meter moved
        its displays while the values were being read, and the whole acquisition is taken again; a second
        disagreement is refused, because every source in the answer would be a guess about which table it
        belongs to. A slot the meter does not report at all is left out; one it reports and then refuses a
        value for, or answers with its no-reading number, comes back with no value and `valid=False`. The
        statistics that exist only while TrendPlot runs are asked for only while it runs.

        A model that names its readings by input (a 123) is not asked what it is reading: the name says so,
        and its `QM <no>` reply carries neither unit nor validity flag."""
        fields, inputs = self.profile.reading_fields, self.profile.inputs
        by_input = all(name.partition(".")[0] in inputs for name in fields)
        for attempt in (1, 2):
            with self.hold():
                if by_input:
                    every, plain = tuple(fields), self._main_and_sub()
                    names = every if len(plain) == len(every) or self.trend_active() else plain
                    return {name: self._reading_as_named(name) for name in names}
                before = self._slot_sources()
                readings: dict[str, Reading] = {}
                for name in fields:
                    info = before.get(fields[name])
                    if info is not None:
                        readings[name] = self._reading_in_slot(name, info)   # the meter reports nothing here otherwise
                after = self._slot_sources()
            if before == after:
                return readings
            if attempt == 1:
                log.info("%s: its display slots changed while its readings were being read; taking them again",
                         self.display_name)
        raise DisplayChanged(f"{self.display_name}'s readings changed while they were being read "
                             f"({_table_change(before, after, self.profile.reading_sources)}); "
                             "its acquisition was not reported")

    def _reading_as_named(self, name: str) -> Reading:
        """One reading of a model that names its readings by input: the name is the source, its `QM <no>` reply
        has neither a unit nor a validity flag, so `valid` says only whether a value came with it."""
        value = self._reading_value(name)
        return Reading(name, value, name.partition(".")[0], None, value is not None)

    def _reading_in_slot(self, name: str, info: ReadingInfo) -> Reading:
        """One reading of a model that names them by display slot, with what the meter's own `QM` table says
        that slot holds."""
        value = self._reading_value(name)
        if not info.valid:                      # the meter says that this number is none: nobody is to take it for one
            value = None
        return Reading(name, value, self.profile.reading_sources.get(info.source, f"source {info.source}"), info.unit,
                       info.valid and value is not None)

    def cursor_readings(self) -> dict[int, Reading]:
        """Active cursor readings (`QM` slots `>= 60`, e.g. `61, 62, 71..76` on a Fluke 190 Series II).

        Returns `{}` when cursors are off or the meter reports no valid cursor slots."""
        with self.hold():
            table = self._slot_sources()
            out: dict[int, Reading] = {}
            for number in sorted(n for n in table if n >= 60):
                info = table[number]
                if not info.valid:
                    continue
                try:
                    val = parse_reading(self._line(f"QM {number}", retry_rejected=True))
                except FlukeRejected as e:
                    if e.ack != _NOT_AVAILABLE:
                        raise
                    val = None
                source = self.profile.reading_sources.get(info.source, f"source {info.source}")
                out[number] = Reading(f"C{number}", val, source, info.unit, val is not None)
            return out

    def dmm_reading(self) -> dict[str, Reading]:
        """Read the dedicated 4 mm DMM / multimeter input (`QM 11` absolute, `QM 19` relative when active).

        Requires the meter to be in dedicated DMM mode (source 5 = External on 190-2ch); use `set_dmm()` first."""
        if self.profile.setup_map != "190-2ch":
            raise self._not_supported("dedicated DMM input readings")
        with self.hold():
            table = self._slot_sources()
            info11 = table.get(11)
            if info11 is None or info11.source != 5:
                raise FlukeError(
                    f"{self.display_name} is not in dedicated DMM mode (call set_dmm() or `fluke dmm set` first)"
                )
            out: dict[str, Reading] = {}
            for key, num in (("absolute", 11), ("relative", 19)):
                info = table.get(num)
                if info is None:
                    continue
                if not info.valid:
                    if key == "absolute":
                        out[key] = Reading(key, None, "External", info.unit, False)
                    continue
                try:
                    val = parse_reading(self._line(f"QM {num}", retry_rejected=True))
                except FlukeRejected as e:
                    if e.ack != _NOT_AVAILABLE:
                        raise
                    val = None
                out[key] = Reading(key, val, "External", info.unit, val is not None)
            return out

    @contextlib.contextmanager
    def _sent_and_read_back(self, raw: bytes, backup_path: Path) -> Iterator[SetupBlock]:
        """`PS` of `raw` after its backup was written, and the setup the meter has then, for the caller to verify.
        Whatever leaves this, from the send to the verification, carries the phase and the backup's path."""
        phase = PHASE_BEFORE_PS

        def _mark_sent() -> None:
            nonlocal phase
            phase = PHASE_PS_UNCERTAIN

        try:
            self._program_setup_guarded(raw, mark_sent=_mark_sent)
            phase = PHASE_PS_SENT
            yield self.setup()
        except BaseException as err:
            with contextlib.suppress(AttributeError):
                err.backup = backup_path  # type: ignore[attr-defined]
                err.phase = phase  # type: ignore[attr-defined]
            raise

    def set_dmm(
        self,
        function: str,
        backup_dir: Path,
        *,
        relative: bool = False,
        probe: str | None = None,
    ) -> SetResult:
        """Switch a Fluke 190-2ch into dedicated 4 mm DMM mode with `function` (backed up and verified)."""
        if backup_dir is None:
            raise FlukeError("a backup directory is required before configuring DMM mode")
        if self.profile.setup_map != "190-2ch":
            raise self._not_supported("dedicated DMM input configuration")
        canonical = parse_dmm_function_190(function)
        setup_map = _SETUP_MAPS["190-2ch"]
        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("PS")
            pre_block = self.setup()
            pre_nodes = {node.id: node.data for node in pre_block.nodes}
            edits = encode_dmm_190(canonical, pre_nodes, relative=relative, probe=probe)
            already_configured = (
                pre_nodes.get(40) == b"\x02"
                and pre_nodes.get(67, b"")[:3] == edits[67][:3]
                and pre_nodes.get(60) == edits[60]
                and pre_nodes.get(63) == edits[63]
                and 84 not in edits
                and 115 not in edits
            )
            if already_configured:
                return SetResult(settings=setup_map.settings(pre_block.raw), backup=None)
            edited_raw = edit_setup(pre_block.raw, edits)
            backup_path = self._write_backup(pre_block, backup_dir)
            with self._sent_and_read_back(edited_raw, backup_path) as post_block:
                post_nodes = {node.id: node.data for node in post_block.nodes}
                if post_nodes.get(40) != b"\x02" or post_nodes.get(67, b"")[:3] != edits[67][:3]:
                    raise SetReadbackError(
                        f"DMM ({canonical})", 67, backup_path,
                        wanted=canonical, readback=setup_map.settings(post_block.raw).get("DMM function"),
                    )
                for node, what in ((60, "DMM relative and auto range"), (63, "DMM probe")):
                    if post_nodes.get(node) != edits[node]:
                        raise SetReadbackError(what, node, backup_path, wanted=edits[node].hex(),
                                               readback=(post_nodes.get(node) or b"").hex() or None)
                return SetResult(settings=setup_map.settings(post_block.raw), backup=backup_path)

    def exit_dmm(self, backup_dir: Path) -> SetResult:
        """Switch a Fluke 190-2ch out of dedicated DMM mode back to Scope mode (backed up and verified)."""
        if backup_dir is None:
            raise FlukeError("a backup directory is required before switching modes")
        if self.profile.setup_map != "190-2ch":
            raise self._not_supported("dedicated DMM mode exit")
        setup_map = _SETUP_MAPS["190-2ch"]
        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("PS")
            pre_block = self.setup()
            pre_nodes = {node.id: node.data for node in pre_block.nodes}
            edits = encode_scope_view_190(pre_nodes)
            edited_raw = edit_setup(pre_block.raw, edits)
            if edited_raw == pre_block.raw:
                return SetResult(settings=setup_map.settings(pre_block.raw), backup=None)
            backup_path = self._write_backup(pre_block, backup_dir)
            with self._sent_and_read_back(edited_raw, backup_path) as post_block:
                post_nodes = {node.id: node.data for node in post_block.nodes}
                if post_nodes.get(40) != b"\x01":
                    raise SetReadbackError("View", 40, backup_path, wanted="Scope",
                                           readback=setup_map.settings(post_block.raw).get("View"))
                if 43 in edits and post_nodes.get(43) != edits[43]:
                    raise SetReadbackError("View (meter screen)", 43, backup_path, wanted=edits[43].hex(),
                                           readback=(post_nodes.get(43) or b"").hex() or None)
                return SetResult(settings=setup_map.settings(post_block.raw), backup=backup_path)

    def _reading_value(self, name: str) -> float | None:
        """A reading's value, None when the meter has none - which includes refusing it as not available, the
        answer `readings()` turns into None as well."""
        try:
            return self.reading(name)
        except FlukeRejected as e:
            if e.ack != _NOT_AVAILABLE:
                raise
            return None

    def trend_active(self) -> bool:
        """True while TrendPlot is on, which is when the meter accepts its statistics.

        `PROFILE.trend_probe` is how a model says so. "qm13" asks the first statistic that only exists while
        TrendPlot runs (QM 13 on the 123) and reads a refusal as the recording being off. "qw_admin" - the 190
        Series II, whose QM table has no such statistic - downloads the administration block of the first
        input's TrendPlot trace (`QW 11,S`, p. 41) and reads its `trace_result`: only a record the TrendPlot
        function made has its TrendPlot flag set (p. 67). "is_recording" - the 199C - reads IS bit 4."""
        probe = self.profile.trend_probe
        if probe == "qw_admin":
            try:
                return self._admin_block(self.profile.trend_trace[self.profile.inputs[0]]).is_trend
            except FlukeRejected as e:
                if e.ack != _NOT_AVAILABLE:
                    raise
                return False
        if probe == "is_recording":
            # The 199C says it outright in its status word (IS bit 4), and that is all this asks: a `QW` header probe
            # would end a recording a meter is making, and a stopped record is found by the download itself, which
            # takes one slot or none (`datalog.trend._records`). So a stopped record reads False here.
            return bool(self._word("IS") & _RECORDING)
        if probe != "qm13":
            raise self._not_supported(f"the {probe!r} TrendPlot probe")
        statistic = next((name for name in self.profile.reading_fields
                          if not name.endswith((".main", ".sub"))), None)
        if statistic is None:
            raise ProtocolError(f"{self.display_name} has no TrendPlot statistics to ask for")
        try:
            self.reading(statistic)
        except FlukeRejected as e:
            if e.ack != _NOT_AVAILABLE:
                raise
            return False
        return True

    def _check_reading_names(self, names: Iterable[str]) -> None:
        fields = self.profile.reading_fields
        unknown = [name for name in names if name not in fields]
        if unknown:
            raise ValueError(f"unknown reading {', '.join(map(repr, unknown))}; "
                             f"choose from {', '.join(fields)}")

    # ---- captures ---------------------------------------------------------------------------------

    def capture(
        self,
        channels: str = "A",
        *,
        minmax: bool = False,
        raw_setup: bytes | None = None,
    ) -> tuple[Capture, dict[str, str]]:
        """The present trace of one input, or of several at once by joining their letters in the profile's
        order ("AB" for a 123, "AC" for the outer pair of a 190 Series II): the profile's inputs in order, so
        A is channel 1 and B channel 2, and the settings to store with them. With `minmax` each trace carries
        its min/max envelope and `volts` is the midpoint. A trace with any overloaded or invalid sample is
        refused. The inputs are downloaded one after the other.

        While TrendPlot is on the meter still gives the present trace, but its min/max record is then the
        TrendPlot: use `trend()` for that.

        A 190 Series II asks no question back: in every way of acquiring except `waveform options = normal`
        with glitch detect off, and in Scoperecord mode as well, its scope trace number answers an 8-bit
        min/max pair (p. 41). Those pairs are kept as the envelope, as if `minmax` had been asked for; what is
        refused for that model is asking for a min/max record by number, which page 41 gives it none of.
        """
        inputs = self.profile.inputs
        wanted = "".join(letter for letter in inputs if letter in channels)
        if not channels or channels != wanted:
            quoted = ", ".join(f'"{letter}"' for letter in inputs)
            raise ValueError(f'channels must be {quoted} or "{"".join(inputs)}", not {channels!r}')
        traces: dict[int, Trace] = {}
        with self.hold():                       # the status and both traces, with nothing in between
            status = self.status()
            triggered = status.triggered
            settings = {"Instrument": self.display_name, "Fluke identity": self.identity}
            for letter in channels:
                admin, block = self._waveform(self._trace_number(letter, minmax))
                if admin.is_trend:
                    raise ProtocolError("TrendPlot is on: use trend() to download the TrendPlot record, "
                                        "or capture without min/max for the present trace")
                if block.triplets:
                    # A TrendPlot step is a min/max/average triplet (p. 41), which is not a trace MetriDeck
                    # lays out as one: it is a record, and `trend()` is the way to it.
                    raise ProtocolError(f"Fluke Channel {letter} came back as a min/max/average trace: "
                                        "use trend() for that record")
                if block.minmax != minmax and not (block.minmax and self.profile.framing == "190"):
                    raise ProtocolError(f"Fluke Channel {letter} came back {'with' if block.minmax else 'without'} "
                                        "min/max pairs, which was not asked for")
                # A 190 Series II answers its scope trace number with 8-bit min/max pairs in every scope
                # configuration except `waveform options = normal` with glitch detect off, and in Scoperecord
                # mode as well (p. 41). Those pairs are the same record a 123 min/max capture keeps, so they
                # are kept here rather than refused - what is refused for a 190 is asking for a min/max
                # record by number, which page 41 gives none.
                channel = inputs.index(letter) + 1
                traces[channel] = self._trace(letter, admin, block)
                settings[f"Channel {channel} label"] = letter
                # A 190 administration block carries no coupling, so no coupling is claimed for it.
                if admin.dc is not None:
                    settings[f":CHANnel{channel}:COUPling"] = "DC" if admin.dc else "AC"
                # one of each per capture: the first input's
                settings.setdefault("Fluke first sample (s from trigger)", f"{admin.x_zero:g}")
                settings.setdefault("Fluke waveform clock",
                                    f"{admin.stamp:%Y%m%d %H%M%S}" if admin.stamp else "unreadable")
            if raw_setup is None:
                raw_setup = self.setup().raw
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        partial = None
        screen_s = setup_map.screen_seconds(raw_setup) if setup_map and setup_map.screen_seconds else None
        if screen_s is not None:
            traces, partial = _one_sweep(traces, screen_s, held=status.display_held)
        if len({(len(trace.volts), trace.srate, trace.trigger_index) for trace in traces.values()}) > 1:
            joined = " and ".join(inputs)
            raise ProtocolError(f"Fluke inputs {joined} came back with different timebases (was the meter's "
                                "setup changed during the transfer?). Try again.")
        # The scales, positions and settings kept with a capture come from the map of the model's family; a
        # family with no map here keeps its capture without them rather than with the 123's words.
        if setup_map is not None:
            scales = setup_map.scales(raw_setup)
            positions = setup_map.positions(raw_setup)
            for channel, trace in traces.items():
                if trace.unit == "V" and channel in scales:
                    settings[f":CHANnel{channel}:SCALe"] = f"{scales[channel]:g}"
                if channel in positions:
                    settings[f":CHANnel{channel}:POSition"] = f"{positions[channel]:g}"
            settings.update(setup_map.settings(raw_setup))
        if partial is not None:
            settings["Fluke partial sweep"] = partial
        return Capture(traces, triggered, fresh=None), settings

    def _trace_number(self, letter: str, minmax: bool) -> int:
        """The QW number of one input's present trace, or of its min/max record."""
        numbers = self.profile.minmax_trace if minmax else self.profile.normal_trace
        if letter not in numbers:
            raise ValueError(f"{'min/max' if minmax else 'normal'} capture is not available on {self.display_name} "
                             f"for input {letter!r}")
        return numbers[letter]

    def trend(self, channel: str, *, stop_recording: bool = False) -> TrendRecord:
        """The TrendPlot record of one channel, while TrendPlot is on: an input's (A, B) for a 123 or a 190, a
        reading's (R1, R2) for a 199C (`PROFILE.trend_trace`).

        On a meter whose TrendPlot a query ends (`queries_stop_recording`, the 199C) a recording still running is
        refused with `RecordingWouldStop`. `stop_recording=True` is the caller's own word that the recording may
        end here: the download ends it, and the meter is left in HOLD."""
        # A model whose TrendPlot records are by input (the 123, the 190s) is checked against its inputs, as it always
        # was; a model whose records are by reading (the 199C's R1 and R2) is checked against its own record keys.
        trend_keys = tuple(self.profile.trend_trace)
        channels = self.profile.inputs if set(trend_keys) <= set(self.profile.inputs) else trend_keys
        if channel not in channels:
            quoted = " or ".join(f'"{name}"' for name in channels)
            raise ValueError(f'channel must be {quoted}, not {channel!r}')
        width = _TREND_TUPLES.get(self.profile.trend_tuple, 0)
        if width not in (2, 3):
            # A step of a shape this MetriDeck has no layout for is refused here, before the download, rather
            # than read as something else's step.
            raise self._not_supported(f"a {self.profile.trend_tuple} TrendPlot step")
        admin, block = self._waveform(self.profile.trend_trace[channel], trend=True, allow_stop=stop_recording)
        if not admin.is_trend:
            raise ProtocolError("TrendPlot is not on")
        if not block.minmax or block.triplets != (width == 3):
            wanted = "min/max/average triplets" if width == 3 else "min/max pairs"
            raise ProtocolError(f"Fluke TrendPlot record does not hold {wanted}")
        steps = self._scaled(admin, block).reshape(-1, width)
        usable = sample_mask(block, trend=True).reshape(-1, width)
        if self.profile.trend_tuple == "min_avg_max":
            # A Series II's step is three values whose order the reference names two ways - "Min/Max/Average"
            # where it defines the format byte and "Min/Average/Max" in the note on the count (pp. 67-68; the recorded
            # ones of a 199C and a 190-202 are the former) - so
            # its minimum and maximum are its smallest and largest usable value, whichever place they arrive in,
            # and an average always lies between the two. A marker inside a step costs that value and not the
            # step: only a step with nothing usable in it is read as no value. The average is not kept: a
            # TrendRecord is a minimum and a maximum.
            any_value = usable.any(axis=1)
            minimum = np.where(any_value, np.min(np.where(usable, steps, np.inf), axis=1), np.nan)
            maximum = np.where(any_value, np.max(np.where(usable, steps, -np.inf), axis=1), np.nan)
        else:
            # A 123's step is a pair, and its manual states it as one: the first value is the minimum and the
            # second the maximum, read by place, and one marker makes both ends NaN. That is how Plans 1-4 read
            # a 123 record and how the recorded ones read, so nothing about an accepted 123 reply changes here.
            filled = usable.all(axis=1)
            minimum = np.where(filled, steps[:, 0], np.nan)
            maximum = np.where(filled, steps[:, 1], np.nan)
        # Steps that hold no value keep their slots in the time grid, so the record spans up to the last
        # step that is not the invalid marker, not as many slots as there are usable steps. A Series II step
        # with a value in it counts as filled even when another of its three values is the marker, as it does
        # for its minimum and maximum above; a 123 pair counts only when whole, as it always has.
        not_marker = block.values.reshape(-1, width) != block.invalid
        filled_steps = not_marker.any(axis=1) if self.profile.trend_tuple == "min_avg_max" else not_marker.all(axis=1)
        populated = np.flatnonzero(filled_steps)
        last = int(populated[-1]) + 1 if len(populated) else 0
        # Only a model whose stamp marks the end of its filled grid (`trend_stamp == "end"`: measured on a 123
        # bench) gets a derived first-step time. The 2012 Series II reference defines the stamp's fields
        # (p. 67) but never says how the stamp relates to the sample grid, so for that family the raw stamp
        # is kept and no start is invented (review I4); the export times such a record from each input's own
        # first step instead.
        # A 199C's stamp is its record's first step (qw11_trend.bin), so it is the start itself.
        if self.profile.trend_stamp == "start":
            start = admin.stamp
        elif self.profile.trend_stamp == "end" and admin.stamp:
            start = admin.stamp - timedelta(seconds=last * admin.x_resolution)
        else:
            start = None
        return TrendRecord(channel, admin.y_unit, admin.x_resolution, start,
                           minimum=minimum, maximum=maximum, meter_stamp=admin.stamp)

    def _waveform(self, number: int, *, trend: bool = False,
                  allow_stop: bool = False) -> tuple[TraceAdmin, SampleBlock]:
        """`QW <number>`: a whole trace, administration and samples. `trend` says the trace asked for is a
        TrendPlot record, which decides what the meter's `111` sample format holds (see `decode_samples`).
        `allow_stop` is `_waveform_part`'s: only a download the caller asked to end a recording passes it."""
        admin, block = self._waveform_part(number, "", trend=trend, allow_stop=allow_stop)
        if admin is None or block is None:
            raise ProtocolError(f"Fluke returned only part of the waveform for QW {number}")
        return admin, block

    def _admin_block(self, number: int) -> TraceAdmin:
        """`QW <number>,S`: the administration block of one trace, and no samples (190 reference p. 41). This
        is how a Series II is asked whether a TrendPlot record exists before its samples are downloaded."""
        admin, _ = self._waveform_part(number, ",S")
        if admin is None:
            raise ProtocolError(f"Fluke returned no administration block for QW {number},S")
        return admin

    def _waveform_part(self, number: int, part: str = "", *,
                       trend: bool = False, allow_stop: bool = False) -> tuple[TraceAdmin | None, SampleBlock | None]:
        """`QW <number><part>`, where "" asks for both blocks, ",S" for the administration block alone and
        ",V" for the samples alone (190 reference p. 41). Whichever was not asked for is None; a caller that
        needs both takes `_waveform`. `allow_stop` lets this request end a TrendPlot recording on a meter whose
        query does (`_check_not_recording`); nothing else does."""
        if self.profile.framing not in WAVEFORM_FRAMINGS:
            raise self._not_supported(f"the {self.profile.framing!r} block framing")
        parts = {",S": ("administration",), ",V": ("sample",)}.get(part, ("administration", "sample"))
        # A 123 that is busy re-acquiring refuses a good QW, then accepts it. A guarded QW (a 199C's) is sent once,
        # unless `allow_stop` says the caller asked for this download (see `_query`).
        payload = self._query(f"QW {number}{part}", Reply.BLOCKS, retry_rejected=True, allow_stop=allow_stop)
        admin_data, sample_data = split_waveform(payload, framing=self.profile.framing, parts=parts)
        admin = decode_admin(admin_data, framing=self.profile.framing) if admin_data is not None else None
        if admin is not None:
            if not (admin.x_resolution > 0 and admin.y_resolution > 0):
                raise ProtocolError(f"Fluke waveform resolution must be positive (x {admin.x_resolution:g}, "
                                    f"y {admin.y_resolution:g})")
            if admin.x_unit != "s":
                raise ProtocolError(f"Fluke waveform is not a time trace (its x unit is {admin.x_unit})")
        block = (decode_samples(sample_data, framing=self.profile.framing, trend=trend)
                 if sample_data is not None else None)
        return admin, block

    @staticmethod
    def _scaled(admin: TraceAdmin, block: SampleBlock) -> np.ndarray:
        return admin.y_zero + block.values.astype(float) * admin.y_resolution

    def _trace(self, letter: str, admin: TraceAdmin, block: SampleBlock) -> Trace:
        if not sample_mask(block, trend=False).all():
            raise ProtocolError(f"Fluke Channel {letter} contains overloaded or invalid samples. "
                                "Check its range and try again.")
        values, envelope = self._scaled(admin, block), None
        if block.minmax:
            envelope = values[0::2].copy(), values[1::2].copy()
            values = (envelope[0] + envelope[1]) / 2
        if len(values) < 2:
            raise ProtocolError(f"Fluke Channel {letter} waveform has fewer than 2 samples")
        # MetriDeck keeps the trigger as a sample index; capture() keeps the exact time in its settings.
        return Trace(self.profile.inputs.index(letter) + 1, values, 1.0 / admin.x_resolution, 0.0, -admin.y_zero,
                     trigger_offset=round(-admin.x_zero / admin.x_resolution),
                     sample_resolution=admin.y_resolution, unit=admin.y_unit, envelope=envelope)

    # ---- screen -----------------------------------------------------------------------------------

    def screenshot(self) -> np.ndarray:
        """The meter's screen as a `(height, width)` bool image (Epson) or `(height, width, 3)` uint8 RGB
        image (FBRLE2D), sized from the profile."""
        fmt, width, height = self.profile.screen
        if self.profile.screen_encoding == "fbrle2d":
            return decode_fbrle2d(self._query(f"QP 0,{fmt},B", Reply.SCREEN, retry_rejected=True), width, height)
        return decode_epson(self._query(f"QP {fmt},0", Reply.SCREEN, retry_rejected=True), width, height)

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

    @staticmethod
    def _is_empty_register_error(err: FlukeRejected) -> bool:
        """True when `err` is the meter saying a stored setup register is empty: acknowledge 2 with error
        word 0 (bench-verified on the Fluke 123, V02.04, `docs/hardware-notes.md`).

        Error word 32 ("invalid number of parameters") is not "empty": the 199C refused `QS 1`-`QS 15` that way
        on 2026-12-08, registers 1 and 15 included, which held setups (they answered on 2026-12-05 and `RS`
        still recalled them). That is `_is_unshown_register_error`."""
        return err.ack == _NOT_AVAILABLE and err.error_word == 0

    @staticmethod
    def _is_unshown_register_error(err: FlukeRejected) -> bool:
        """True when the meter would not show a stored setup register and did not say it was empty:
        acknowledge 2 with error word 32 ("invalid number of parameters"), as the 199C answered `QS 1`-`QS 15`
        on 2026-12-08 whether they held a setup or not. What the register holds is not known."""
        return err.ack == _NOT_AVAILABLE and err.error_word == _PARAMETER_COUNT

    def setup(self, register: int | None = None) -> SetupBlock:
        """The present setup, or the one stored in a register this model has."""
        command = "QS" if register is None else f"QS {self._register(register, self.profile.qs_registers)}"
        try:
            raw = self._query(command, Reply.SETUP, retry_rejected=True)
        except FlukeRejected as e:
            if register is not None and e.ack == _NOT_AVAILABLE:
                if self._is_empty_register_error(e):
                    raise FlukeRejected(command, e.ack, e.error_word, f"setup register {register} is empty") from e
                if self._is_unshown_register_error(e):
                    raise FlukeRejected(command, e.ack, e.error_word,
                                        f"the meter would not show setup register {register} ({e.explanation}), "
                                        "so whether it holds a setup is not known") from e
                if e.error_word is None:
                    raise FlukeRejected(command, e.ack, None, f"setup register {register} may be empty (the "
                                        "meter's error word could not be read to say why it refused)") from e
            raise
        nodes = parse_setup(raw)
        # `screen_text_in_setup`: a model whose setup does not carry the readable words of the screen gets an
        # empty text rather than words read out of another model's node.
        text = setup_text(nodes) if self.profile.screen_text_in_setup else ""
        return SetupBlock(raw, nodes, text)

    def settings(self) -> dict[str, str]:
        """The present settings this MetriDeck decodes for the model's family (for the 123, those the bench
        session decoded in `setup_map_123`); a code never seen on the bench shows as "unknown (0x..)". A family
        with no map here is refused by name, not answered with another family's words."""
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        if setup_map is None:
            raise self._not_supported(f"the setup settings of framing {self.profile.framing!r}")
        return setup_map.settings(self.setup().raw)

    def settings_from(self, block: SetupBlock) -> dict[str, str]:
        """The settings decoded from a setup block already read (ruling R7-4): one guarded snapshot can
        answer the settings table, the form's choices and the write blocker without asking the meter
        again. The same words `settings()` answers with its own read."""
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        if setup_map is None:
            raise self._not_supported(f"the setup settings of framing {self.profile.framing!r}")
        return setup_map.settings(block.raw)

    def _setup_file_bytes(self, block: SetupBlock) -> bytes:
        """Serialize a setup block to `save_setup`'s JSON format."""
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        saved = {"format": _SETUP_FORMAT, "model": self.display_name, "firmware": self.firmware,
                 "saved": datetime.now().isoformat(timespec="seconds"), "text": block.text,
                 "settings": {} if setup_map is None else setup_map.settings(block.raw),
                 "raw_hex": block.raw.hex(), "sha256": hashlib.sha256(block.raw).hexdigest()}
        if self.profile.id_model_in_setup:
            # which member of the family this came from. The profile's name covers them all, and a block made
            # for one can crash another, so the meter's own words are kept with it.
            saved["id_model"] = self.id_model
        return json.dumps(saved, indent=2, ensure_ascii=False).encode("utf-8")

    def save_setup(self, path: str | Path) -> Path:
        """Save the present setup to a file, adding ".fluke-setup.json" to a name without it, and
        return the file's path. Nothing is written unless the whole setup arrived, and
        an earlier file stays unless the new one is written whole."""
        path = Path(path)
        if not path.name.lower().endswith(_SETUP_SUFFIX):
            path = path.with_name(path.name + _SETUP_SUFFIX)
        _check_destination(path)
        _write_whole(path, self._setup_file_bytes(self.setup()))
        return path

    def _write_backup(self, block: SetupBlock, backup_dir: Path) -> Path:
        """Save a pre-PS setup backup in `backup_dir` and prune older backups to keep the newest 50."""
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = backup_dir / f"{stamp}{_SETUP_SUFFIX}"
        index = 1
        while path.exists():
            path = backup_dir / f"{stamp}-{index}{_SETUP_SUFFIX}"
            index += 1
        _write_whole(path, self._setup_file_bytes(block))
        existing = sorted(
            (p for p in backup_dir.iterdir() if p.is_file() and p.name.endswith(_SETUP_SUFFIX)),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
        )
        for old in existing[:-50]:
            with contextlib.suppress(OSError):
                old.unlink()
        return path

    def writable_settings(self, block: SetupBlock | None = None) -> dict[str, tuple[str, ...]]:
        """The writable setting names and their current picking choices for this model. With `block`, the
        choices are rescaled by that setup already read (ruling R7-4) and the meter is not asked again;
        without, from the meter's present setup, as always."""
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        if setup_map is None:
            raise self._not_supported(f"writing settings for {self.display_name}")
        if not setup_map.writable:
            return {}
        raw = block.raw if block is not None else self.setup().raw
        current = setup_map.settings(raw)
        return {name: choices(setting, current) for name, setting in setup_map.writable.items()}

    def write_blocker(self, block: SetupBlock | None = None) -> str | None:
        """The model's write-blocker message for the present setup, or None when writes are allowed.
        A model with no write blocker is not asked for one; on a model whose
        TrendPlot a query ends the guard checks IS first, so a recording meter is never asked. With
        `block`, the blocker is applied to that setup already read (ruling R7-4) and the meter is not
        asked again; without, the present setup is read here, under the recording guard as it was."""
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        if setup_map is None or setup_map.write_blocker is None:
            return None
        if block is None:
            raw = self._query("QS", Reply.SETUP, retry_rejected=True)
            nodes = {node.id: node.data for node in parse_setup(raw)}
        else:
            nodes = {node.id: node.data for node in block.nodes}
        return setup_map.write_blocker(nodes)

    def _auto_way_out(self, setup_map: SetupMap, pre_nodes: dict[int, bytes],
                      auto_off_register: int | None) -> int | None:
        """How a write meets the model's write blocker, decided before anything is written or sent. None: the
        meter takes writes as it is. A register: a 199C in AUTO that `_leave_auto` takes out of AUTO by recalling
        that register, because the caller named one. Otherwise a `FlukeError`: the blocker's own refusal.

        The register is not read first: the bench 199C answers `QS n` with its live setup, not with what register
        n holds (`docs/hardware-notes.md` 199C-6, 2026-12-14). `QS 15` showed AUTO on while register 15 held a
        setup with AUTO off, so judging the register by it refused a way out that worked. (It refused `QS 1` to
        `QS 14` outright, "invalid number of parameters", as on 2026-12-08.) The register is judged by what the
        meter has after the recall instead: `_leave_auto` reports a recall that left AUTO on, naming the backup,
        and an `RS` the meter refuses, as for an empty register, changes nothing."""
        if setup_map.write_blocker is None:
            return None
        blocker = setup_map.write_blocker(pre_nodes)
        if blocker is None:
            return None
        if auto_off_register is None or self.profile.setup_map != "199c" or AUTO_NODE_199C not in pre_nodes:
            raise FlukeError(blocker)
        return self._register(auto_off_register, self.profile.store_registers)

    def _leave_auto(self, register: int, backup_path: Path,
                    on_recalled: Callable[[], None] | None = None) -> dict[int, bytes]:
        """Turn a 199C's AUTO off the bench-verified way (`docs/hardware-notes.md` 199C-6, "Turning AUTO off
        remotely"): recall a register stored with AUTO off (`RS n`, then `AT`), and read the setup back to see
        that AUTO went off. Returns the nodes the meter then has. `_auto_way_out` chose the register.

        A recall the meter refuses changed nothing, and is a `FlukeRejected` in the meter's words. Once it has
        recalled (`on_recalled` is called then), the meter has the register's setup, so a recall that left AUTO
        on is a `SetReadbackError` of AUTO naming the backup of the setup the meter had."""
        help_text = auto_register_help_199c(register)
        try:
            self.recall_setup(register)
        except FlukeRejected as err:
            raise FlukeRejected(err.command, err.ack, err.error_word,
                                f"{err.explanation}: the meter would not recall setup register {register} to "
                                f"leave AUTO, and was not changed; {help_text}") from err
        if on_recalled is not None:
            on_recalled()
        self.arm()
        now = {node.id: node.data for node in self.setup().nodes}
        if auto_on_199c(now):
            raise SetReadbackError(
                "AUTO", AUTO_NODE_199C, backup_path,
                message=(f"recalling setup register {register} did not turn AUTO off, so the change was not sent; "
                         f"the meter now has that register's setup, and the one it had is in {backup_path}: "
                         f"{help_text}"),
                wanted="off", readback="on")
        return now

    def _program_setup_guarded(self, raw: bytes, mark_sent: Callable[[], None] | None = None) -> None:
        """Send one user-initiated `PS` block (final review finding 1): on a model whose queries stop a
        TrendPlot recording, `IS` is read immediately before the block, so a recording that is active when
        the `PS` goes out - already running, or started while the backup was being written - is refused
        with `RecordingWouldStop` and nothing is sent. The caller holds the meter across its whole
        transaction (`set_settings` does; `load_setup` takes the hold only on a guarded model, where the
        check needs the hold to stay next to the wire), so this keeps the check as close to the wire as
        the transport allows. Every user-initiated `PS` goes through here: the edited set, its one ack-2
        retry, and the setups restored from files and backups. On a model with no recording guard this is
        the plain send, exactly as it was.

        `mark_sent`, when given, is called between the guard's check and the block going out (final
        review's phase fix): from that instant the write's outcome is uncertain - the block may be partly
        on the wire, its acknowledge may be lost, or an interrupt may land in the link's post-ack settle -
        so the caller's recorded phase turns uncertain here, not when the send returns."""
        if self.profile.queries_stop_recording:
            self._check_not_recording("PS")
        if mark_sent is not None:
            mark_sent()
        self._link.program_setup(raw)

    def set_settings(self, changes: dict[str, str], backup_dir: Path, *,
                     auto_off_register: int | None = None) -> SetResult:
        """Validate, back up, program (`PS`), and read back (`QS`) a set of setting changes.

        A 199C in AUTO refuses an edited setup. With `auto_off_register` the write leaves AUTO first
        (`_leave_auto`: recall that register, stored with AUTO off) and then sends the setup AUTO had chosen,
        with AUTO off - as the meter's MANUAL key leaves it - and the changes; `SetResult.left_auto` says so.
        Without it the write is refused, nothing sent, as it always was."""
        if backup_dir is None:
            raise FlukeError("a backup directory is required before writing settings")
        if not changes:
            raise ValueError("no settings given: name at least one setting to change")
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        if setup_map is None or not setup_map.writable:
            raise FlukeError(f"writing settings is not yet supported for {self.display_name}")

        unknown = [name for name in changes if name not in setup_map.writable]
        if unknown:
            raise ValueError(f"unknown or read-only setting(s): {', '.join(unknown)}")

        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("PS")
            pre_block = self.setup()
            pre_nodes = {node.id: node.data for node in pre_block.nodes}
            way_out = self._auto_way_out(setup_map, pre_nodes, auto_off_register)

            # Order: probes first, then Timebase (with node 113 clamp), then the rest in table order.
            ordered_names = [
                *(n for n in setup_map.writable if n in changes and n.endswith(" probe")),
                *(["Timebase"] if "Timebase" in changes else ()),
                *(n for n in setup_map.writable if n in changes and not n.endswith(" probe") and n != "Timebase"),
            ]

            working_nodes = dict(pre_nodes)
            edited_nodes: dict[int, bytes] = {}
            node_to_setting: dict[int, str] = {}
            canonical_by_setting: dict[str, str] = {}
            for name in ordered_names:
                setting = setup_map.writable[name]
                current = setup_map.settings(edit_setup(pre_block.raw, edited_nodes))
                canonical = parse_value(setting, changes[name], current)
                canonical_by_setting[name] = canonical
                edits = setting.encode(canonical, working_nodes)
                working_nodes.update(edits)
                edited_nodes.update(edits)
                for node_id in edits:
                    node_to_setting[node_id] = name
            if way_out is not None:
                edited_nodes[AUTO_NODE_199C] = AUTO_OFF_199C
                node_to_setting[AUTO_NODE_199C] = "AUTO"
            elif (self.profile.setup_map == "190-2ch" and AUTO_NODE_190 in pre_nodes
                  and auto_on_190(pre_nodes)):
                # Bench-verified on 190-202: clearing node 115 -> 0x00 leaves AUTO directly in one PS block,
                # so manual edits take effect without a stored-register recall.
                edited_nodes[AUTO_NODE_190] = AUTO_OFF_190
                node_to_setting[AUTO_NODE_190] = "AUTO"

            edited_raw = edit_setup(pre_block.raw, edited_nodes)
            backup_path = self._write_backup(pre_block, backup_dir)
            # F7: the phase this transaction has reached, attached to every exception that leaves it
            # from here on - including a KeyboardInterrupt or a Preempted - so a caller can tell an
            # unsent write from a sent setup that awaits verification.
            phase = PHASE_BEFORE_PS
            present_nodes = pre_nodes              # what the meter has before the PS (a recalled setup, after AUTO)

            def _mark_sent() -> None:
                # The phase fix: called between the guard's check and the block going out - from there the
                # outcome is uncertain (a partly-sent block, a lost acknowledge, an interrupt in the
                # link's post-ack settle), so the recorded phase turns uncertain before the send, not after.
                nonlocal phase
                phase = PHASE_PS_UNCERTAIN

            def _mark_recalled() -> None:
                nonlocal phase
                phase = PHASE_RECALLED

            def _raise_ps_refusal(err: FlukeRejected) -> None:
                explanation = f"the meter refused the edited setup ({err.explanation}); backup: {backup_path}"
                refused = FlukeRejected(err.command, err.ack, err.error_word, explanation)
                refused.backup = backup_path  # type: ignore[attr-defined]   # R7-15: every exit after the backup carries it
                raise refused from err

            def _rethrow_or_wrap(err: BaseException, context: str) -> None:
                # An RPC deadline drops the connection. A timeout returned by the meter leaves it usable.
                if isinstance(err, RecordingWouldStop):
                    # The recording guard turned the write away before its PS went out (finding 1):
                    # nothing was sent, and the refusal keeps its own words, with the backup named.
                    with contextlib.suppress(AttributeError):
                        err.backup = backup_path  # type: ignore[attr-defined]
                    raise err
                meter_timeout = isinstance(err, ScopeTimeout) and self.service_lost is None
                if isinstance(err, ProtocolError) or meter_timeout:
                    wrapped = FlukeError(f"{context} ({err}); backup: {backup_path}")
                    wrapped.backup = backup_path  # type: ignore[attr-defined]
                    raise wrapped from err
                with contextlib.suppress(AttributeError):
                    err.backup = backup_path  # type: ignore[attr-defined]
                raise err

            try:
                if way_out is not None:
                    try:
                        present_nodes = self._leave_auto(way_out, backup_path, on_recalled=_mark_recalled)
                    except (FlukeRejected, FlukeError):
                        raise                       # the meter's answer, or the recall's read-back: definite
                    except Exception as auto_err:
                        _rethrow_or_wrap(auto_err, "leaving AUTO did not finish")
                try:
                    self._program_setup_guarded(edited_raw, mark_sent=_mark_sent)
                    phase = PHASE_PS_SENT          # the meter acknowledged the block; verification is next
                except FlukeRejected as first_err:
                    if first_err.ack == _NOT_AVAILABLE and self.profile.setup_map in ("199c", "190-2ch"):
                        try:
                            check_nodes = {n.id: n.data for n in self.setup().nodes}
                        except Exception as read_err:
                            _rethrow_or_wrap(read_err, "write outcome uncertain")
                        ignored = setup_map.dependent_nodes
                        before_cmp = {k: v for k, v in present_nodes.items() if k not in ignored}
                        after_cmp = {k: v for k, v in check_nodes.items() if k not in ignored}
                        if before_cmp == after_cmp:
                            try:
                                self._program_setup_guarded(edited_raw, mark_sent=_mark_sent)
                                phase = PHASE_PS_SENT
                            except FlukeRejected as second_err:
                                _raise_ps_refusal(second_err)
                            except Exception as link_err:
                                _rethrow_or_wrap(link_err, "write outcome uncertain")
                        else:
                            _raise_ps_refusal(first_err)
                    else:
                        _raise_ps_refusal(first_err)
                except Exception as link_err:
                    _rethrow_or_wrap(link_err, "write outcome uncertain")

                try:
                    post_block = self.setup()
                except Exception as read_err:
                    _rethrow_or_wrap(read_err, "the setup was sent, but not verified")

                post_nodes = {node.id: node.data for node in post_block.nodes}

                if (self.profile.setup_map == "190-2ch" and AUTO_NODE_190 in post_nodes and auto_on_190(post_nodes)
                        or self.profile.setup_map == "199c" and AUTO_NODE_199C in post_nodes
                        and auto_on_199c(post_nodes)):
                    raise SetReadbackError(
                        "AUTO", AUTO_NODE_190, backup_path,
                        message=(f"the meter is in full AUTO after PS, so it did not keep the edited setup; "
                                 f"backup: {backup_path}"),
                        wanted="off", readback="on",
                    )

                def _mismatch(node_id: int) -> SetReadbackError:
                    # Finding 6: the error carries what was asked for and what the meter actually has,
                    # decoded, so the GUI can flash the affected field without reading the meter again.
                    name = node_to_setting[node_id]
                    try:
                        readback = setup_map.settings(post_block.raw).get(name)
                    except Exception:
                        readback = None            # a post-write setup that does not decode says nothing
                    return SetReadbackError(name, node_id, backup_path,
                                            wanted=canonical_by_setting.get(name), readback=readback)

                for node_id, expected in edited_nodes.items():
                    got = post_nodes.get(node_id)
                    if self.profile.setup_map == "123":
                        if node_id in (17, 27):
                            continue                    # F5a: the meter rewrites these on every PS
                        if node_id == 110:
                            # F5c: the meter sets byte 0 bit 0x80 of node 110 once a single shot has captured,
                            # so this node is compared with that bit cleared on both sides.
                            if (got is None or len(got) != len(expected)
                                    or (got[0] & ~0x80) != (expected[0] & ~0x80) or got[1:] != expected[1:]):
                                raise _mismatch(node_id)
                            continue
                    if got != expected:
                        raise _mismatch(node_id)

                try:
                    decoded_settings = setup_map.settings(post_block.raw)
                except Exception as decode_err:
                    wrapped = FlukeError(f"the setup was sent, but not verified ({decode_err}); backup: {backup_path}")
                    wrapped.backup = backup_path  # type: ignore[attr-defined]   # R7-15: every exit after the backup carries it
                    raise wrapped from decode_err

                return SetResult(settings=decoded_settings, backup=backup_path, left_auto=way_out)
            except BaseException as err:
                # F7: every exception that leaves the transaction from here - whatever its class, a
                # KeyboardInterrupt or a Preempted included - carries the phase reached and the backup's
                # path, and is re-raised as itself.
                with contextlib.suppress(AttributeError):
                    err.backup = backup_path  # type: ignore[attr-defined]
                    err.phase = phase  # type: ignore[attr-defined]
                raise

    def reading_slots_from(self, block: SetupBlock) -> dict[str, tuple[str, str] | None]:
        """Decode display reading slots `(source, kind)` from `block` for 199C/190-2ch meters (else `{}`)."""
        if self.profile.setup_map == "199c":
            return decode_reading_slots_199c(block.raw)
        if self.profile.setup_map == "190-2ch":
            return decode_reading_slots_190(block.raw)
        return {}

    def configure_reading(
        self,
        slot: str,
        measurement: str,
        backup_dir: Path,
        *,
        source: str | None = None,
        auto_off_register: int | None = None,
    ) -> SetResult:
        """Configure a ScopeMeter's primary reading slot from its mapped setup nodes.

        - Fluke 120 family (`123`/`124`/`125`): `slot` is `"A"`/`"A.main"` or `"B"`/`"B.main"`, `measurement` is one
          of `READING_FUNCTIONS_123`; delegates to `set_settings()` (turning input B on when configuring B).
        - Fluke 190C family (`199c`/`192c`/`196c`/`215c`/`225c`): `slot` is `"R1"` (node 51) or `"R2"` (node 52),
          with `source` (`"A"`/`"B"`) and `measurement` in `READING_KINDS_199C` (or combined `"A · V rms"`). Uses the
          same recording guard, `AUTO` write blocker, pre-PS backup, 4-byte `PS`, and post-PS readback verification.
          With `auto_off_register`, a 199C in AUTO is taken out of it first, as `set_settings` does. The node 51/52
          encodings were read off front-panel changes; writing them from a PC has not been bench-run (see
          `setup_map_199c`). The 199C takes an invalid setup by falling into full AUTO, so a write after which the
          meter reads back in AUTO is a `SetReadbackError` of AUTO naming the backup.
        - Unmapped models (e.g. Fluke 190 Series II) raise `FlukeError` clearly without sending anything.
        """
        if backup_dir is None:
            raise FlukeError("a backup directory is required before configuring meter readings")
        setup_key = self.profile.setup_map
        if setup_key == "123":
            slot_norm = str(slot or "").strip()
            if slot_norm in ("A", "A.main"):
                return self.set_settings({"A reading": str(measurement).strip()}, backup_dir)
            if slot_norm in ("B", "B.main"):
                return self.set_settings({"B": "on", "B reading": str(measurement).strip()}, backup_dir)
            if slot_norm in ("A.sub", "B.sub"):
                raise ValueError(
                    f"{self.display_name}: {slot_norm} is controlled by the meter; "
                    "select CH A (main) or CH B (main) to configure the measurement function"
                )
            raise ValueError(f"{self.display_name}: unknown reading slot {slot!r}; choose A.main or B.main")

        if setup_key not in ("199c", "190-2ch"):
            raise FlukeError(
                f"Remote measurement configuration is not mapped for {self.display_name}; "
                "select the measurement on the meter front panel."
            )

        slot_norm = str(slot or "").strip().upper()
        if setup_key == "190-2ch":
            src, kind = parse_reading_spec_190(measurement, source)
            setup_map = _SETUP_MAPS["190-2ch"]
            auto_node = AUTO_NODE_190
            auto_off = AUTO_OFF_190
            auto_is_on = auto_on_190
            slot_node_ids = tuple(READING_SLOT_MAP_190.values())
        else:
            src, kind = parse_reading_spec_199c(measurement, source)
            setup_map = _SETUP_MAPS["199c"]
            auto_node = AUTO_NODE_199C
            auto_off = AUTO_OFF_199C
            auto_is_on = auto_on_199c
            slot_node_ids = (51, 52)
        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("PS")
            pre_block = self.setup()
            pre_nodes = {node.id: node.data for node in pre_block.nodes}
            way_out = self._auto_way_out(setup_map, pre_nodes, auto_off_register)

            if setup_key == "190-2ch":
                edited_nodes = encode_reading_slot_190(slot_norm, src, kind, pre_nodes)
                if auto_node in pre_nodes and auto_is_on(pre_nodes):
                    edited_nodes[auto_node] = auto_off
            else:
                assert src is not None
                edited_nodes = encode_reading_slot_199c(slot_norm, src, kind, pre_nodes)
                if way_out is not None:
                    edited_nodes[auto_node] = auto_off
            edited_raw = edit_setup(pre_block.raw, edited_nodes)
            if edited_raw == pre_block.raw:
                # already set as asked (review finding 6): no backup to push an older one out, and no PS,
                # which on a 199C is ten seconds of the meter's time
                return SetResult(settings=setup_map.settings(pre_block.raw), backup=None)
            backup_path = self._write_backup(pre_block, backup_dir)
            phase = PHASE_BEFORE_PS
            present_nodes = pre_nodes              # what the meter has before the PS (a recalled setup, after AUTO)

            def _mark_sent() -> None:
                nonlocal phase
                phase = PHASE_PS_UNCERTAIN

            def _mark_recalled() -> None:
                nonlocal phase
                phase = PHASE_RECALLED

            def _raise_ps_refusal(err: FlukeRejected) -> None:
                explanation = f"the meter refused the edited setup ({err.explanation}); backup: {backup_path}"
                refused = FlukeRejected(err.command, err.ack, err.error_word, explanation)
                refused.backup = backup_path  # type: ignore[attr-defined]
                raise refused from err

            def _rethrow_or_wrap(err: BaseException, context: str) -> None:
                if isinstance(err, RecordingWouldStop):
                    with contextlib.suppress(AttributeError):
                        err.backup = backup_path  # type: ignore[attr-defined]
                    raise err
                meter_timeout = isinstance(err, ScopeTimeout) and self.service_lost is None
                if isinstance(err, ProtocolError) or meter_timeout:
                    wrapped = FlukeError(f"{context} ({err}); backup: {backup_path}")
                    wrapped.backup = backup_path  # type: ignore[attr-defined]
                    raise wrapped from err
                with contextlib.suppress(AttributeError):
                    err.backup = backup_path  # type: ignore[attr-defined]
                raise err

            try:
                if way_out is not None:
                    try:
                        present_nodes = self._leave_auto(way_out, backup_path, on_recalled=_mark_recalled)
                    except (FlukeRejected, FlukeError):
                        raise                       # the meter's answer, or the recall's read-back: definite
                    except Exception as auto_err:
                        _rethrow_or_wrap(auto_err, "leaving AUTO did not finish")
                try:
                    self._program_setup_guarded(edited_raw, mark_sent=_mark_sent)
                    phase = PHASE_PS_SENT
                except FlukeRejected as first_err:
                    if first_err.ack == _NOT_AVAILABLE:
                        try:
                            check_nodes = {n.id: n.data for n in self.setup().nodes}
                        except Exception as read_err:
                            _rethrow_or_wrap(read_err, "write outcome uncertain")
                        ignored = setup_map.dependent_nodes
                        before_cmp = {k: v for k, v in present_nodes.items() if k not in ignored}
                        after_cmp = {k: v for k, v in check_nodes.items() if k not in ignored}
                        if before_cmp == after_cmp:
                            try:
                                self._program_setup_guarded(edited_raw, mark_sent=_mark_sent)
                                phase = PHASE_PS_SENT
                            except FlukeRejected as second_err:
                                _raise_ps_refusal(second_err)
                            except Exception as link_err:
                                _rethrow_or_wrap(link_err, "write outcome uncertain")
                        else:
                            _raise_ps_refusal(first_err)
                    else:
                        _raise_ps_refusal(first_err)
                except Exception as link_err:
                    _rethrow_or_wrap(link_err, "write outcome uncertain")

                try:
                    post_block = self.setup()
                except Exception as read_err:
                    _rethrow_or_wrap(read_err, "the setup was sent, but not verified")

                post_nodes = {node.id: node.data for node in post_block.nodes}
                desc = "off" if kind == "off" else f"{src} · {kind}"
                if auto_node in post_nodes and auto_is_on(post_nodes):
                    # AUTO was off for the write: the meter took the setup as invalid, as it does an
                    # out-of-range one, and fell back to full AUTO.
                    note = (" this reading write has not been bench-run yet." if setup_key == "199c" else "")
                    raise SetReadbackError(
                        "AUTO", auto_node, backup_path,
                        message=(f"the meter fell into full AUTO after the {slot_norm} ({desc}) write, so "
                                 f"it took that setup as invalid;{note} The setup it had is in {backup_path}"),
                        wanted="off", readback="on")
                for node_id, expected in edited_nodes.items():
                    if post_nodes.get(node_id) != expected:
                        label = (f"{slot_norm} ({desc})" if node_id in slot_node_ids
                                 else "AUTO" if node_id == auto_node else "B")
                        raise SetReadbackError(label, node_id, backup_path, wanted=desc, readback=None)

                return SetResult(settings=setup_map.settings(post_block.raw), backup=backup_path, left_auto=way_out)
            except BaseException as err:
                with contextlib.suppress(AttributeError):
                    err.backup = backup_path  # type: ignore[attr-defined]
                    err.phase = phase  # type: ignore[attr-defined]
                raise

    def load_setup(self, path: str | Path) -> None:
        """Give the meter the setup in a file from `save_setup`, byte for byte. `ValueError`, with
        nothing sent, unless the file is unchanged and from this model and firmware - and, for a family whose
        members differ from each other, from a meter that identifies as the same member. On a model whose
        queries stop a recording, the block goes out through the guarded send inside one hold (final review
        finding 1): `IS` is read immediately before the `PS`, so an active recording refuses it with
        `RecordingWouldStop`, nothing sent. A model with no recording guard sends the block as it always
        has - one command, not held - because there is nothing to check before it."""
        raw = self._read_setup_file(Path(path))
        if self.profile.queries_stop_recording:
            with self.hold():
                self._program_setup_guarded(raw)
        else:
            self._program_setup_guarded(raw)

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
            raise refuse(f"unknown setup file format {version!r} (this MetriDeck reads {_SETUP_FORMAT})")
        if model != self.display_name:
            raise refuse(f"it is for a {model!r}, and the connected meter is a {self.display_name}")
        if not self.firmware or firmware != self.firmware:
            raise refuse(f"it was saved with firmware {firmware!r}, and the connected meter has "
                         f"{self.firmware!r}; they must be the same")
        if self.profile.id_model_in_setup:
            # A family whose members differ from each other: `model` and `firmware` can be the same on two of
            # them, and a block written for one is not known to be safe on another.
            saved_model = saved.get("id_model")
            if not isinstance(saved_model, str) or not saved_model.strip():
                raise refuse("it does not say which meter it was saved from: its id_model is missing or "
                             "unreadable")
            if _id_model_field(saved_model) != _id_model_field(self.id_model):
                raise refuse(f"its id_model is {saved_model!r} and this meter's is {self.id_model!r}: a setup "
                             "block may only go back to a meter that identifies the same way")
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
        """Arm the trigger for a single shot (AT). For a model with a HOLD state this is also what brings a
        frozen display back to running: it is the way out of `freeze()` and of a `recall_setup()` that left
        the meter held (190 reference p. 21, p. 48)."""
        self._do("AT")

    def freeze(self) -> None:
        """Freeze the meter's display (HO): it stops sampling its inputs and stops updating its measurements,
        so every reading, trace and screenshot taken afterwards is the one that was on screen (190 reference
        p. 21). Only a model that has a HOLD state is asked for it; `arm()`, or the front panel's RUN, starts
        it again. While a meter is held `status().display_held` is True, and a caller says `HELD_MESSAGE`."""
        if not self.profile.has_hold:
            raise ProtocolError(f"{self.display_name} has no HOLD: it cannot be frozen from here")
        self._do("HO")

    def force_trigger(self) -> None:
        self._do("TA")

    def replay_status(self) -> tuple[int, int]:
        """Replay buffer state (`RP`): `(frames_available, current_index)`, where `0` is live/newest and
        negative indices (`-1`, `-2`, ...) are earlier frames in the 100-frame ring buffer."""
        if not self.profile.has_replay:
            raise self._not_supported("replay")
        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("RP")
            text = self._line("RP").strip()
        parts = [p.strip() for p in text.split(",")]
        if len(parts) != 2:
            raise ProtocolError(f"Fluke returned an unreadable RP reply {text!r}")
        try:
            return int(parts[0]), int(parts[1])
        except ValueError as e:
            raise ProtocolError(f"Fluke returned an unreadable RP reply {text!r}") from e

    def replay(self, index: int) -> None:
        """Select a frame in the 100-frame replay buffer (`RP <index>`), entering Replay HOLD.

        `index` is `0` (newest) or negative (`-1` .. `-99`). Call `arm()` (`AT`) to exit Replay and resume live
        acquisition."""
        if not self.profile.has_replay:
            raise self._not_supported("replay")
        if isinstance(index, bool) or not isinstance(index, int) or index > 0 or index < -99:
            raise ValueError(f"replay frame index must be between -99 and 0, not {index!r}")
        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("RP")
            self._do(f"RP {index}")

    def clear_memory(self) -> None:
        """Clear all the meter's memories (`CM`), on a model that has that command.

        A Series II has no `CM` in its command list and Plan 5 keeps the eraser away from it (review I3):
        its setups, captured waveforms and saved screens are not memories this program manages, so the command
        is refused here, naming the model, before a byte of it can reach the wire."""
        if not self.profile.has_clear_memory:
            raise ProtocolError(f"clear-memory is not offered for a {self.display_name}: this MetriDeck does not erase the "
                                f"memories of a meter whose setups and records it does not manage")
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
        self._do(f"SS {self._register(register, self.profile.store_registers)}")

    def recall_setup(self, register: int) -> None:
        """Recall a setup this model stores (RS). On a model whose recall leaves the display held
        (`recall_holds`: a Series II, 190 reference p. 48) the meter is left frozen on what came back with the
        setup, and this returns normally: `status().display_held` says so and `arm()` runs it again."""
        self._do(f"RS {self._register(register, self.profile.store_registers)}")

    def list_memory_registers(self) -> list[MemoryRegister]:
        """Inspect every readable setup/memory register (`QS <n>`) and return the occupied ones in order.

        Empty registers (acknowledge 2 with error word 0, or with a word that could not be read) are skipped.
        A register the meter would not show (acknowledge 2, error word 32: the 199C's refusal of 2026-12-08,
        given for registers that held setups) is listed with `readable=False`, since it may hold one and `RS`
        can still recall it. On a model whose `QS n` answers the live setup (`qs_shows_live`, the 199C) a register
        that answers is listed with `readable=False` too: it may hold a setup, and the reply is not its contents.
        Models whose profile has
        no readable setup registers (`qs_registers is None`, such as the 190 Series II) are refused by name.
        On models whose queries stop a TrendPlot recording (`queries_stop_recording`, the 190C family), an
        active recording raises `RecordingWouldStop` before any `QS` is sent.
        """
        registers = self.profile.qs_registers
        if registers is None:
            raise self._not_supported("listing stored memory registers")
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        occupied: list[MemoryRegister] = []
        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("QS")
            for reg in registers:
                try:
                    block = self.setup(reg)
                except FlukeRejected as e:
                    if self._is_unshown_register_error(e):
                        occupied.append(MemoryRegister(register=reg, text="", settings={}, nodes=0, readable=False))
                        continue
                    if self._is_empty_register_error(e) or (e.ack == _NOT_AVAILABLE and e.error_word is None):
                        continue
                    raise
                if self.profile.qs_shows_live:
                    occupied.append(MemoryRegister(register=reg, text="", settings={}, nodes=0, readable=False))
                    continue
                decoded = setup_map.settings(block.raw) if setup_map is not None else {}
                occupied.append(MemoryRegister(register=reg, text=block.text, settings=decoded,
                                               nodes=len(block.nodes)))
        return occupied

    def recall_and_capture(self, register: int, channels: str | None = None, *, minmax: bool = False,
                           backup_dir: str | Path | None = None) -> tuple[Capture, dict[str, str]]:
        """Recall stored register `register` (`RS <n>`) and capture traces under one hold.

        Validates `register`, `channels`, and `minmax` before touching the meter. On models whose queries stop
        a TrendPlot recording (`queries_stop_recording`), refuses with `RecordingWouldStop` before sending `RS`.

        `RS` replaces the meter's present setup. With `backup_dir`, that setup is saved there first, as a
        settings write saves it, and the settings name the file ("Fluke setup backup"). A recall that does not
        hold the display (`recall_holds` False: the 199C, bench-checked on 2026-12-05, and the 123 as its profile
        assumes) leaves the meter acquiring under the recalled setup, so the traces are what it acquires then,
        not a waveform stored with the register; the settings say which ("Fluke capture"). Asked for more than
        one input, it captures the ones the recalled setup has on (`_inputs_on`): the 199C refused `QW 20` after
        recalling a setup with B off (2026-12-14), and the settings name an input left out ("Fluke inputs not
        captured"). A capture that fails after the recall leaves the meter on the recalled setup: its exception
        carries `recalled` (the register) and `backup` (the backup file, or None).
        """
        reg = self._register(register, self.profile.store_registers)
        inputs = self.profile.inputs
        if channels is None:
            channels = "".join(inputs)
        wanted = "".join(letter for letter in inputs if letter in channels)
        if not channels or channels != wanted:
            quoted = ", ".join(f'"{letter}"' for letter in inputs)
            raise ValueError(f'channels must be {quoted} or "{"".join(inputs)}", not {channels!r}')
        for letter in channels:
            self._trace_number(letter, minmax)
        backup: Path | None = None
        with self.hold():
            if self.profile.queries_stop_recording:
                self._check_not_recording("RS")
            if backup_dir is not None:
                backup = self._write_backup(self.setup(), Path(backup_dir))
            self.recall_setup(reg)
            try:
                taken = self._inputs_on(channels) if len(channels) > 1 else channels
                captured, settings = self.capture(taken, minmax=minmax)
            except BaseException as e:
                with contextlib.suppress(AttributeError):
                    e.recalled, e.backup = reg, backup
                raise
        settings["Fluke recalled register"] = str(reg)
        settings["Fluke capture"] = (f"held by the recall of setup register {reg}" if self.profile.recall_holds
                                     else f"live, under setup register {reg} as recalled")
        skipped = [letter for letter in channels if letter not in taken]
        if skipped:
            settings["Fluke inputs not captured"] = f"{' and '.join(skipped)} (off in setup register {reg})"
        if backup is not None:
            settings["Fluke setup backup"] = str(backup)
        return captured, settings

    def _inputs_on(self, channels: str) -> str:
        """`channels` without the inputs the meter's present setup has off (its decoded "A" / "B" on or off). An
        input whose state is not decoded is kept, and so is every one when all are off: the capture then fails
        in the meter's own words."""
        setup_map = _SETUP_MAPS.get(self.profile.setup_map)
        if setup_map is None:
            return channels
        decoded = setup_map.settings(self.setup().raw)
        return "".join(letter for letter in channels if decoded.get(letter) != "off") or channels

    @staticmethod
    def _register(register: int, allowed: range | None) -> int:
        """A setup register this model has: `SS`, `RS` and `QS` of a stored setup all number them the same."""
        if allowed is None:
            raise ValueError("this meter reads only its present setup: it has no stored setup registers")
        names = f"{allowed[0]} to {allowed[-1]}" if len(allowed) else "none"
        if isinstance(register, bool) or not isinstance(register, int) or register not in allowed:
            raise ValueError(f"setup register must be {names}, not {register!r}")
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
        """Set the meter's clock to `now` and return what it showed before. With no `now`, set it to this
        computer's local time: WD first, then wait until 0.9 s before the next whole second and send WT
        for that second, so how long WD took does not decide the offset. What the bench measured
        (2026-12-12): with the 0.9 s lead and about 0.15 s of paced send, the 123 landed +0.15 to
        +1.03 s ahead of the PC over 40 read-only reads - the meter is ahead, not late; retest a
        shorter lead before changing the shared default. An explicit `now` is sent as given, with no
        waiting."""
        with self.hold():
            previous = self.clock()
            if now is None:
                sent_date = datetime.fromtimestamp(_wall_time())
                self._do_date(sent_date)
                while True:
                    t = _wall_time()            # one read decides the slot and the wait
                    next_second = math.floor(t) + 1
                    wait = next_second - _CLOCK_LEAD_S - t
                    if wait <= 0:               # too late for this second: aim for the one after
                        next_second += 1
                        wait += 1.0
                    target = datetime.fromtimestamp(next_second)
                    if target.date() == sent_date.date():
                        break
                    self._do_date(target)       # midnight passed while WD went out: date again, then re-time
                    sent_date = target
                _sleep(wait)
                self._do(f"WT {target.hour},{target.minute},{target.second}")
            else:
                self._do_date(now)
                self._do(f"WT {now.hour},{now.minute},{now.second}")
        return previous

    def _do_date(self, now: datetime) -> None:
        self._do(f"WD {now.year},{now.month},{now.day}")

    # ---- transactions -----------------------------------------------------------------------------

    def _check_not_recording(self, command: str) -> None:
        """Refuse a `QM`, `QW` or user-initiated `PS` that would end a TrendPlot recording the user did not
        ask to end.

        On a model whose TrendPlot a query ends (`queries_stop_recording`: the 199C, measured on the bench) any `QM`
        or `QW` puts the meter in HOLD and stops the recording, so it is asked about first, from the status word
        (IS bit 4); a `PS` block likewise stops a recording, so every user-initiated `PS` is asked about
        immediately before it goes out (final review finding 1). A model whose queries leave a recording alone
        is sent nothing extra."""
        if not self.profile.queries_stop_recording:
            return
        if self._word("IS") & _RECORDING:
            raise RecordingWouldStop(
                f"{self.display_name} is recording a TrendPlot, and {command} would stop that recording (the meter "
                "goes to HOLD). Stop the recording on the meter first, or download the recording with "
                "stop_recording=True")

    def _query(self, command: str, reply: Reply, *, retry_rejected: bool = True, allow_stop: bool = False) -> bytes:
        """One request that the guard covers (`QM`, `QW`, `QS`, `QP`): sent to every meter as it always was, and on a
        meter whose query ends a TrendPlot recording (`queries_stop_recording`) checked and sent as one operation.

        The check (`IS`) and the request go out inside `hold()`, so through the service no other program's command can
        come between them; on a direct link nothing else can. The request itself is sent once: a refused or unanswered
        one is reported, never resent, because a resend would be a second request the check did not see. The link
        resends only when `retry_rejected` is set (`SerialLink._transact`), and the guard turns that off - except for
        `allow_stop`, a download the caller has said may end the recording, which gets exactly one resend after ESC
        (acknowledge 1 or silence; `single_resend`): there is no check for the resend to outrun, and the recording is
        already ended. Nothing else passes `allow_stop`. What remains is the front
        panel, which can start a recording between the check and the request: `hold()` makes the gap as small as the
        transport allows, and it cannot close it."""
        if not self.profile.queries_stop_recording:
            return self._link.exchange(command, reply, retry_rejected=retry_rejected)
        with self.hold():
            if not allow_stop:
                self._check_not_recording(command)
            # The one resend there is: a download the caller authorised to end the recording. The check is skipped for
            # it, so there is nothing a resend could outrun, and the recording is already ended by the first request.
            # Its own policy, not the generic one: ESC, then one resend, after acknowledge 1 or silence.
            if allow_stop:
                return self._link.exchange(command, reply, single_resend=True)
            return self._link.exchange(command, reply, retry_rejected=False)

    def _do(self, command: str) -> None:
        self._link.exchange(command, Reply.ACK)

    def _line(self, command: str, *, retry_rejected: bool = True) -> str:
        # Every query here only reads, and a real 123 now and then refuses one (ack 1) that it then
        # accepts, so retrying is safe and the default. ST is the exception: asking again would clear it.
        if command.split(" ", 1)[0] == "QM":
            return self._query(command, Reply.LINE, retry_rejected=retry_rejected).decode("ascii", "replace")
        return self._link.exchange(command, Reply.LINE, retry_rejected=retry_rejected).decode("ascii", "replace")

    def _word(self, command: str) -> int:
        """A reply that is one unsigned number."""
        text = self._line(command, retry_rejected=command != "ST").strip()
        if not text.isdecimal():
            raise ProtocolError(f"Fluke returned an unreadable {command} reply {text!r}")
        return int(text)
