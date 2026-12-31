"""The instruments inside a log: readings with reasons, settings snapshots, available captures,
and a bounded hold each."""
from __future__ import annotations

import contextlib
import hashlib
import re
from pathlib import Path
from typing import Any, Protocol

from .. import hardware as hw
from ..auxio.client import IoClient
from ..auxio.driver import IoDriver
from ..auxio.types import IoView, OutputView, Reading, Value, with_unit
from ..errors import DsoError, Preempted, ProtocolError, ServiceGone
from ..instruments.fluke.f123 import Fluke123
from ..instruments.fluke.scopemeter import FlukeScopeMeter
from ..instruments.fluke.setup_map_123 import active_channels, decode_settings
from ..instruments.models import MODELS
from ..instruments.openlcr.driver import OpenLCR
from ..scope import Scope
from ..waveform import Capture

_HANTEK_READING = re.compile(r"ch([12])\.([a-z_]+)")

# What a log says about one value of a meter whose display is held: the number is the meter's own answer, but
# it may be one it froze rather than one it is measuring now. The plan's words for it.
_FROZEN_NOTE = "display held: value may be frozen"


def _split_hantek(reading: str) -> tuple[int, str]:
    match = _HANTEK_READING.fullmatch(reading)
    if not match:
        raise ValueError(f"{reading!r} is not a Hantek reading (for example 'ch1.freq')")
    return int(match.group(1)), match.group(2)


def _fmt(value: float) -> str:
    return f"{float(value):g}"


class Source(Protocol):
    """One instrument in a log: named, readable, snapshottable, holdable, and maybe capturable."""

    id: str
    model: str

    def identity(self) -> str:
        """`*IDN?`-level words for the sidecar: who exactly this instrument is."""
        ...

    def units(self, readings: list[str]) -> dict[str, str | None]:
        """The unit of each named reading, or None when the instrument states none."""
        ...

    def hold(self, wait_s: float | None) -> contextlib.AbstractContextManager[None]:
        """Hold the instrument (its own lock), giving up within `wait_s`; nested holds keep working."""
        ...

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        """Each named reading as (value, reason); value None carries the reason it is missing. A present value
        may carry a note too - what the instrument said about that answer (a Fluke whose display is held: the
        value may be frozen) - and the log journals it beside the value it keeps."""
        ...

    def snapshot(self) -> dict[str, str]:
        """The instrument's current settings, readable and diffable; never a live status field."""
        ...

    def capture(self) -> tuple[Capture, dict[str, str]]:
        """A waveform capture and the settings to store with it."""
        ...

    @property
    def lost(self) -> str | None:
        """Why the connection to the MetriDeck service stopped working, or None while it is usable. A source
        that talks to its instrument itself has no connection of that kind to lose, and says so: an
        instrument's own link having second thoughts about something - its baud rate, say - is that
        instrument's business, not the log's connection."""
        ...


class HantekSource:
    """A DSO2D15 through an open `Scope`."""

    def __init__(self, scope: Scope, id: str = "hantek"):  # noqa: A002
        self.id = id
        self.model = "dso2d15"
        self._scope = scope

    def identity(self) -> str:
        ident = self._scope.identity
        return f"{ident.vendor} {ident.model} {ident.serial} (firmware {ident.firmware})"

    def hold(self, wait_s: float | None) -> contextlib.AbstractContextManager[None]:
        if self._scope.through_service:
            return self._scope.transport.hold(wait_s=wait_s)
        return contextlib.nullcontext()          # direct USB: ours alone, nothing to wait for

    def units(self, readings: list[str]) -> dict[str, str | None]:
        return {name: hw.MEASURE_UNITS.get(_split_hantek(name)[1], "V") for name in readings}

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        """One `measure` per channel, each on its own: a failing channel (off, a bad item) empties
        only that channel's cells, with the exception's text as the reason."""
        by_channel: dict[int, list[str]] = {}
        for name in readings:
            by_channel.setdefault(_split_hantek(name)[0], []).append(name)
        out: dict[str, tuple[float | None, str | None]] = {}
        for channel, names in by_channel.items():
            try:
                values = self._scope.measure(channel, *(_split_hantek(n)[1] for n in names),
                                             invalid="none")
            except (ServiceGone, Preempted):   # the service is gone, or this connection was taken over: not
                raise                           # one channel's reading to lose
            except Exception as e:               # noqa: BLE001 - only this channel's cells go empty
                for name in names:
                    out[name] = (None, str(e))
                continue
            for name in names:
                value = values.get(_split_hantek(name)[1])
                out[name] = (value, None) if value is not None else \
                    (None, "no valid measurement (no signal or clipped)")
        return out

    def snapshot(self) -> dict[str, str]:
        """The documented read-only subset, through `Scope`'s getters: never a setter, never a live
        status field (no trigger status, no run state)."""
        scope = self._scope
        snap: dict[str, str] = {}
        for n in hw.CHANNELS:
            channel = scope.channel(n)
            if not channel.enabled:              # only the channels that are on
                continue
            values = channel.get()               # enabled, scale, offset, coupling, probe, bwlimit, invert
            snap[f"CH{n} enabled"] = "on"
            snap[f"CH{n} scale"] = _fmt(values["scale"])
            snap[f"CH{n} offset"] = _fmt(values["offset"])
            snap[f"CH{n} coupling"] = values["coupling"]
            snap[f"CH{n} probe"] = _fmt(values["probe"])
            snap[f"CH{n} bandwidth limit"] = "on" if values["bwlimit"] else "off"
            snap[f"CH{n} invert"] = "on" if values["invert"] else "off"
        snap["timebase scale"] = _fmt(scope.timebase.scale)
        snap["timebase position"] = _fmt(scope.timebase.position)
        snap["acquire mode"] = scope.acquire.type
        snap["acquire depth"] = str(scope.acquire.depth)   # Scope's own read of :ACQuire:POINts?
        trigger = scope.trigger
        snap["trigger type"] = trigger.mode
        snap["trigger source"] = f"CH{trigger.source}"
        snap["trigger level"] = _fmt(trigger.level)
        snap["trigger slope"] = trigger.slope
        snap["trigger sweep"] = trigger.sweep
        return snap

    def capture(self) -> tuple[Capture, dict[str, str]]:
        return self._scope.capture(), self.snapshot()

    @property
    def lost(self) -> str | None:
        """Why the link to the scope service went, or None while it works. Over direct USB there is no link
        of that kind to lose, so a Hantek that is not answering is one instrument's fault, not the log's."""
        return getattr(self._scope.transport, "lost", None)

    @property
    def taken_over(self) -> str | None:
        """Why the link to the scope service was taken over by another client, or None."""
        return getattr(self._scope.transport, "taken_over", None)


def _decodable_setup(model: str) -> bool:
    """Whether this program decodes that model's setup nodes (`MODELS[...].decodable_setup`).

    A model it does not know at all is not decoded either: answering a log's snapshot with another model's
    settings map would put words in a meter's mouth, where saying only whether its setup changed is true."""
    description = MODELS.get(model)
    return description.decodable_setup if description is not None else False


class FlukeSource:
    """A Fluke ScopeMeter through an open meter link: which model it is, what its readings are in, and what
    its settings snapshot can honestly say, all of that from the meter's own profile."""

    def __init__(self, meter: Fluke123, id: str):  # noqa: A002
        self.id = id
        # the meter says which model it is - the profile its link was opened with. A Fluke 123 says `fluke123`,
        # so every 123 log's sidecar is named as it always was; a Fluke 190 Series II says what it is, and a
        # log that called it a 123 would say something untrue of the meter its rows came from.
        self.model = meter.profile.model_id
        self._meter = meter
        # the source and unit each display slot showed on the last read, for the log to journal: filled only
        # for a model that reads its slots bracketed (a Series II), and empty for one that names them by input.
        self._slot_sources: dict[str, tuple[str, str | None]] = {}

    def identity(self) -> str:
        return self._meter.identity

    def hold(self, wait_s: float | None) -> contextlib.AbstractContextManager[None]:
        return self._meter.hold(wait_s=wait_s)

    def units(self, readings: list[str]) -> dict[str, str | None]:
        """The unit of each named reading, from the model's own tables and with no traffic of its own, which
        is how a log may ask for its column labels before it has held anything (ruling L5).

        The units are the profile's `reading_units`: a Fluke 123's `*_time` statistics are seconds since
        midnight on its clock, and it claims no unit for its other readings - unchanged for it. A Series II's
        readings are its display slots R1-R4, and the unit of a slot is whatever its `QM` slot table says the
        meter is measuring in - and asking that table is instrument traffic, so its profile states none."""
        stated = self._meter.profile.reading_units
        return {name: stated.get(name) for name in readings}

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        """Each named reading as (value, reason).

        While a meter that has an acquisition HOLD has its display held, every value comes with
        `_FROZEN_NOTE` beside it: the number is the meter's own answer, and the log says that it may be one
        the meter froze rather than one it is measuring now. The value itself is still recorded.

        A model that names its readings by display slot (a 190 Series II's R1-R4) is read through
        `readings_with_sources()`, bracketed by the meter's `QM` source table, so the log can say which input
        and unit each slot showed - the values and their reasons are otherwise exactly as they are here, and the
        source keeps each slot's reported source and unit for the log to journal (`slot_sources()`). A model
        that names them by input (a 123) is read exactly as it always was, by name, and reports no slots.

        A model with no HOLD (`has_hold`: no `HO`, and its status table names no frozen display) is never
        asked, so a Fluke 123's log sends exactly the commands it always sent. The status read is advisory,
        as the CLI's and the panel's are: a status word the meter refuses or garbles adds no note, and the
        readings are taken as they were. A lost connection, a timeout or a taken-over hold is not advisory -
        it ends the read, and the row, exactly as it does today."""
        held = self._display_held()
        if self._meter.reads_slots:
            got = self._meter.readings_with_sources()
            self._slot_sources = {name: (got[name].source, got[name].unit)
                                  for name in readings if name in got}
            values = {name: (got[name].value if name in got else None) for name in readings}
        else:
            self._slot_sources = {}
            values = self._meter.readings(readings)
        out: dict[str, tuple[float | None, str | None]] = {}
        for name, value in values.items():
            if value is None:
                out[name] = (None, "no reading (meter shows none or the field is not displayed)")
            else:
                out[name] = (value, _FROZEN_NOTE if held else None)
        return out

    def slot_sources(self) -> dict[str, tuple[str, str | None]]:
        """The input and unit each display slot showed on the last `read`, by reading name, for the log to
        journal. Empty for a model that names its readings by input, which has no slot table to report."""
        return dict(self._slot_sources)

    def _display_held(self) -> bool:
        """True while this meter's display is held (frozen), and False for a model that has no HOLD to look
        for, which is never asked. A status word the meter refuses or garbles says nothing either way."""
        if not self._meter.profile.has_hold:
            return False
        try:
            return self._meter.status().display_held
        except ProtocolError:
            return False

    def snapshot(self) -> dict[str, str]:
        """The instrument's current settings, readable and diffable.

        For a model whose setup this program cannot decode - a Fluke 190 Series II, whose
        `MODELS[...].decodable_setup` is False - that is one number: the sha256 of the raw `QS` reply as the
        meter sent it. Nothing is decoded from another model's node map and no setup text is invented from
        one, and a change to the setup still shows, as a different hash.

        A Fluke 123's is what it was: one QS block, read once - its decoded settings, its readable text, and
        every raw node as hex, so a change to a node the settings map does not cover still shows, named by
        its id."""
        block = self._meter.setup()
        if not _decodable_setup(self.model):
            return {"setup sha256": hashlib.sha256(block.raw).hexdigest()}
        snap = dict(self._meter.settings_from(block))
        if self._meter.profile.screen_text_in_setup:
            snap["setup text"] = block.text
        for node in block.nodes:
            snap[f"setup node {node.id}"] = node.data.hex()
        return snap

    def capture(self) -> tuple[Capture, dict[str, str]]:
        return capture_available(self._meter)

    @property
    def lost(self) -> str | None:
        """Why the link to the scope service went, or None while it works - and None for a meter on a serial
        port this program opened itself, which has no link of that kind to lose.

        The name matters here: `SerialLink.lost` is that link's baud state - a failed recovery, so host and
        meter may no longer agree and only a new session can be trusted - and a meter reached over its own
        cable has that while having no service connection at all. Only the service link's own reason,
        `service_lost`, is a connection this log can never use again."""
        return getattr(self._meter, "service_lost", None)

    @property
    def taken_over(self) -> str | None:
        """Why the link to the scope service was taken over by another client, or None - and None for a
        meter on a serial port this program opened itself."""
        return getattr(self._meter, "service_taken_over", None)


def capture_available(meter: FlukeScopeMeter) -> tuple[Capture, dict[str, str]]:
    """Capture exactly the inputs the meter itself says are on: read its QS once and capture "A",
    "B" or "AB" as its decoded settings show (the same rule the Log tab's Fluke panel uses), so an
    A-only log still saves its waveforms. Raises ValueError when both inputs are off.

    That way of choosing - decoding a setup and dropping an input that is off - is the 123's, and only a
    profile that allows it (`b_off_fallback`) is answered that way. A model that does not, a Fluke 190 Series
    II, is asked for every input its profile has and its refusal stands as it is: nothing here can read a
    190's setup well enough to know which of its inputs is off, and guessing would hide what the meter said."""
    profile = meter.profile
    if not profile.b_off_fallback:
        return meter.capture("".join(profile.inputs))
    channels = active_channels(decode_settings(meter.setup().raw))
    if not channels:
        raise ValueError("inputs A and B are off on the meter: there is no waveform to capture")
    return meter.capture(channels)


class OpenLcrSource:
    """A FNIRSI LC1020E (OpenLCR) LCR meter through an open `OpenLCR` session."""

    _STATIC_UNITS: dict[str, str | None] = {
        "primary": None,     # dynamic per active function/range (F, H, Ohm)
        "secondary": None,   # dynamic per secondary parameter (Ohm, deg, dimensionless D/Q)
        "z": "Ohm",
        "theta": "deg",
    }

    def __init__(self, meter: OpenLCR, id: str = "openlcr"):  # noqa: A002
        self.id = id
        self.model = "openlcr"
        self._meter = meter
        self._shown: dict[str, tuple[str, str | None]] = {}

    def identity(self) -> str:
        return self._meter.identity.raw

    def hold(self, wait_s: float | None) -> contextlib.AbstractContextManager[None]:
        return self._meter.hold(wait_s=wait_s)

    def units(self, readings: list[str]) -> dict[str, str | None]:
        """Static column units with zero instrument traffic (ruling L5)."""
        return {name: self._STATIC_UNITS.get(name) for name in readings}

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        """Take one `MEAS?` reading and return `(value, reason)` for each requested field."""
        reading = self._meter.measure()
        self._shown = {}
        if reading.is_open:
            return {name: (None, "open fixture (no component connected)") for name in readings}
        mapping: dict[str, float | None] = {
            "primary": reading.value,
            "secondary": reading.sec_value,
            "z": reading.z_ohm,
            "theta": reading.theta_deg,
        }
        # The columns have no unit of their own: what the meter measures (and with AUTO, that changes with the part)
        # is in the journal, each time it changes.
        self._shown = {name: shown for name, shown in (("primary", (reading.param, reading.unit or None)),
                                                       ("secondary", (reading.sec_param, reading.sec_unit or None)))
                       if name in readings}
        doubt = None if reading.is_stable else f"the meter calls this reading {reading.state!r}, not stable"
        out: dict[str, tuple[float | None, str | None]] = {}
        for name in readings:
            if name not in mapping:
                out[name] = (None, f"unknown OpenLCR reading {name!r}")
                continue
            val = mapping[name]
            out[name] = (val, doubt) if val is not None else (None, "no valid LCR measurement")
        return out

    def slot_sources(self) -> dict[str, tuple[str, str | None]]:
        """What the last reading measured (C, L, R, ...) and its unit, for the log to journal."""
        return dict(self._shown)

    def snapshot(self) -> dict[str, str]:
        cfg = self._meter.config()
        return {
            "frequency": f"{cfg.freq_hz} Hz ({'AUTO' if cfg.freq_auto else 'fixed'})",
            "level": f"{cfg.level_v:g} V ({'AUTO' if cfg.level_auto else 'fixed'})",
            "speed": cfg.speed,
            "function": cfg.func,
            "secondary": cfg.sec,
            "circuit": cfg.circuit,
            "range": cfg.range_mode,
            "bias": f"{'on' if cfg.bias else 'off'} ({'AUTO' if cfg.bias_auto else 'manual'}, from {cfg.bias_from})",
        }

    def capture(self) -> tuple[Capture, dict[str, str]]:
        raise ProtocolError("OpenLCR has no waveform capture")

    @property
    def lost(self) -> str | None:
        return self._meter.service_lost

    @property
    def taken_over(self) -> str | None:
        return self._meter.service_taken_over


def _transport_lost(transport: object) -> str | None:
    if not getattr(transport, "lost", False):
        return None
    return getattr(transport, "service_lost", None) or "connection lost"


class ScpiProfileSource:
    """Any declarative YAML SCPI `ScalarMeter` / `PowerStimulus` / `ElectronicLoad` as a log source."""

    def __init__(self, driver, id: str | None = None) -> None:  # noqa: A002
        self._driver = driver
        self.model = driver.profile.id
        self.id = id or self.model
        self._units: dict[str, str | None] = {}
        self._shown: dict[str, tuple[str, str | None]] = {}

    def identity(self) -> str:
        return self._driver.identify()

    def hold(self, wait_s: float | None) -> contextlib.AbstractContextManager[None]:
        hold_fn = getattr(self._driver.transport, "hold", None)
        if callable(hold_fn):
            return hold_fn(wait_s=wait_s)
        return contextlib.nullcontext()

    def units(self, readings: list[str]) -> dict[str, str | None]:
        out = {name: self._driver.profile.reading_unit(name) for name in readings}
        self._units = out
        return out

    def slot_sources(self) -> dict[str, tuple[str, str | None]]:
        """Of a reading without a unit in the heading: the unit the instrument sent with it, or that nobody knows it."""
        return dict(self._shown)

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        meas_map = self._driver.read_measurements(readings)
        units = self._units if self._units.keys() >= set(readings) else self.units(readings)
        self._shown = {name: (m.mode or "whatever the instrument is set to", m.unit or None) for name in readings
                       if units[name] is None and (m := meas_map.get(name)) is not None and m.value is not None}
        out: dict[str, tuple[float | None, str | None]] = {}
        for name in readings:
            m = meas_map.get(name)
            if m is None:
                out[name] = (None, f"unknown reading {name!r} for {self.model}")
            elif m.overload:
                out[name] = (None, "overload")
            elif m.value is None:
                out[name] = (None, "no reading")
            else:
                out[name] = (m.value, None)
        return out

    def snapshot(self) -> dict[str, str]:
        return self._driver.snapshot()

    def capture(self) -> tuple[Capture, dict[str, str]]:
        raise ProtocolError(f"{self._driver.profile.display_name} has no waveform capture")

    @property
    def lost(self) -> str | None:
        return _transport_lost(self._driver.transport)

    @property
    def taken_over(self) -> str | None:
        return getattr(self._driver.transport, "service_taken_over", None)


class IoSource:
    """An I/O board: what the MetriDeck service knows of it, at most as old as its last poll. The board is asked for nothing
    more, and nothing is taken from whoever controls it. Its named values are the numbers of their places in the file."""

    def __init__(self, client: IoClient | IoDriver, id: str) -> None:  # noqa: A002 - Source protocol uses `id`
        self.id, self._client, self._profile = id, client, client.profile
        self.model = self._profile.id

    def identity(self) -> str:
        return f"{self._profile.display_name}, as {Path(self._profile.source).name} describes it"

    def hold(self, wait_s: float | None) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()                         # it is only looked at

    def places(self, reading: str) -> dict[str, int]:
        """The numbers of its named values; empty if it is a number itself."""
        return self._profile.places(reading)

    def units(self, readings: list[str]) -> dict[str, str | None]:
        """Of a number its unit, of named values what the numbers mean: `closed=0 open=1`."""
        return {name: " ".join(f"{' '.join(word.split())}={n}" for word, n in self.places(name).items())
                or self._profile.channel(name).unit for name in readings}

    def words(self, reading: str, value: float) -> str:
        """A value of a row as people write it: `open`, `23.5 degC`."""
        for word, place in self.places(reading).items():
            if place == value:
                return word
        return with_unit(value, self._profile.channel(reading).unit)

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        view = self._client.view()
        known = {x.channel: x for x in (*view.outputs, *view.inputs)}
        return {name: self._cell(view, known[name]) for name in readings}

    def _cell(self, view: IoView, channel: OutputView | Reading) -> tuple[float | None, str | None]:
        if view.contact != "open":
            return None, view.note or "the board has not said anything yet"
        fault = getattr(channel, "fault", None)
        value = channel.asked if getattr(channel, "state", None) == "sent" else channel.value
        if value is None:
            return None, f"fault: {fault}" if fault is not None else "the board has not said what it is"
        return self._number(channel.channel, value), None

    def _number(self, name: str, value: Value) -> float:
        return float(self.places(name)[value] if isinstance(value, str) else value)

    def snapshot(self) -> dict[str, str]:
        """What the values mean and how old they can be. It does not change: what is set is a reading, too."""
        of = self._profile
        return {"description": of.fingerprint, **({"poll_s": f"{of.settings.poll_s:g}"} if of.is_asked else {}),
                **{out.name: "cannot report itself: the log has what it was told last"
                   for out in of.outputs.values() if not out.readback}}

    def capture(self) -> tuple[Capture, dict[str, str]]:
        raise ProtocolError(f"{self._profile.display_name} has no waveforms")

    def close(self) -> None:
        """It has set nothing, so that is all the same to the board, also if the service has gone first."""
        with contextlib.suppress(DsoError):
            self._client.close()


_SCPI_SCOPE_UNITS: dict[str, str] = {
    "vpp": "V",
    "vrms": "V",
    "rms": "V",
    "vavg": "V",
    "mean": "V",
    "vmax": "V",
    "vmin": "V",
    "freq": "Hz",
    "period": "s",
    "duty": "%",
    "rise": "s",
    "fall": "s",
}


class ScpiScopeSource:
    """Datalog `Source` backed by any `ScpiScopeBase` oscilloscope (Siglent HD, Rigol DHO, Hantek 2C/2D handhelds).

    A handheld is an oscilloscope or a multimeter, one at a time. A log never switches it: what the other half would
    have measured is an empty cell with a reason."""

    def __init__(self, driver: Any, id: str | None = None, *, depth: int | None = 4000) -> None:  # noqa: A002 - Source protocol uses `id`
        self._driver = driver
        self.model = getattr(driver, "model_id", "scpi-scope")
        self.id = id or self.model
        self._depth = depth
        self._meter_fields: tuple[str, ...] = getattr(driver, "reading_fields", ())
        self._shown: dict[str, tuple[str, str | None]] = {}

    def identity(self) -> str:
        return self._driver.identify()

    def hold(self, wait_s: float | None) -> contextlib.AbstractContextManager[None]:
        hold_fn = getattr(self._driver.transport, "hold", None)
        if callable(hold_fn):
            return hold_fn(wait_s=wait_s)
        return contextlib.nullcontext()

    def units(self, readings: list[str]) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for name in readings:
            _ch, _dot, metric = name.partition(".")
            out[name] = _SCPI_SCOPE_UNITS.get(metric.lower())
        return out

    def read(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        if not self._meter_fields:
            return self._read_scope(readings)
        self._shown = {}
        if (mode := self._driver.selected()) == "SCOP":
            asked = [name for name in readings if name not in self._meter_fields]
            off = "the oscilloscope is selected, not the multimeter"
            return {**dict.fromkeys(readings, (None, off)), **(self._read_scope(asked) if asked else {})}
        off = f"the {'multimeter' if mode == 'DMM' else 'signal generator'} is selected, not "
        out: dict[str, tuple[float | None, str | None]] = {
            name: (None, off + ("the multimeter" if name in self._meter_fields else "the oscilloscope"))
            for name in readings}
        if mode == "DMM":
            for name in set(readings) & set(self._meter_fields):
                m = self._driver.read_measurement(name)
                out[name] = (m.value, "overload" if m.overload else "no reading" if m.value is None else None)
                if m.value is not None:
                    self._shown[name] = (m.mode, m.unit)
        return out

    def slot_sources(self) -> dict[str, tuple[str, str | None]]:
        """What the multimeter measured, and in which unit: neither can be in the heading."""
        return dict(self._shown)

    def _read_scope(self, readings: list[str]) -> dict[str, tuple[float | None, str | None]]:
        max_ch = int(getattr(self._driver, "channel_count", 4))
        wanted_chs: list[int] = []
        bad_reasons: dict[str, str] = {}
        on: dict[int, bool] = {}
        for name in readings:
            ch_part, dot, _metric = name.partition(".")
            if not (dot and ch_part.lower().startswith("ch") and ch_part[2:].isdigit()):
                bad_reasons[name] = f"invalid scope reading {name!r}"
                continue
            ch_num = int(ch_part[2:])
            if not (1 <= ch_num <= max_ch):
                bad_reasons[name] = f"channel CH{ch_num} out of range (1..{max_ch})"
                continue
            if ch_num not in on:
                on[ch_num] = self._driver.channel_enabled(ch_num)
            if not on[ch_num]:
                bad_reasons[name] = f"CH{ch_num} is off"
                continue
            if ch_num not in wanted_chs:
                wanted_chs.append(ch_num)

        cap = self._driver.capture(channels=wanted_chs, depth=self._depth) if wanted_chs else None
        out: dict[str, tuple[float | None, str | None]] = {}
        for name in readings:
            if name in bad_reasons:
                out[name] = (None, bad_reasons[name])
                continue
            if cap is not None and cap.fresh is False:      # else the same old record would look like new readings
                out[name] = (None, "no new record: the scope is stopped or waits for a trigger")
                continue
            ch_part, _dot, metric = name.partition(".")
            ch_num = int(ch_part[2:])
            try:
                val = self._driver.measure(ch_num, metric, capture_obj=cap)
                out[name] = (val, None if val is not None else "no reading")
            except Exception as exc:  # noqa: BLE001
                out[name] = (None, str(exc))
        return out

    def snapshot(self) -> dict[str, str]:
        return self._driver.settings()

    def capture(self) -> tuple[Capture, dict[str, str]]:
        return self._driver.capture_with_settings(depth=self._depth)

    @property
    def lost(self) -> str | None:
        return _transport_lost(self._driver.transport)

    @property
    def taken_over(self) -> str | None:
        return getattr(self._driver.transport, "service_taken_over", None)
