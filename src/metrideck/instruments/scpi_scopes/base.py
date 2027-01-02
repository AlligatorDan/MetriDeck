"""Shared base class and connection helpers for pure-Python SCPI oscilloscopes, over LAN or a serial port.

Zero Qt dependencies. Routes through a running `ScopeService` slot (`RemoteScpiTransport`) when a
configured `instrument_id` is active on the service, and falls back to `TcpSocketTransport` (or
`VisaTransport` when given a VISA resource string, or `SerialScpiTransport` for a scope on a serial port) otherwise. A service that is started later is followed.
"""
from __future__ import annotations

import contextlib
import logging
import math
import re
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from ...errors import DsoError, ProtocolError, ServiceGone
from ...transport import SerialScpiTransport, TcpSocketTransport, Transport, VisaTransport
from ...units import NOT_A_NUMBER, parse_reply
from ...waveform import Capture

if TYPE_CHECKING:
    from ...service.launch import ServiceWatch

log = logging.getLogger(__name__)

_VISA_RESOURCE_RE = re.compile(r"^(?:TCPIP|USB|GPIB|ASRL|PXI|VXI)\d*::", re.IGNORECASE)


def steps_1_2_5(smallest: float, largest: float) -> tuple[float, ...]:
    """1, 2 and 5 of every decade from `smallest` to `largest`, as the knobs of a scope have them."""
    return tuple(value for power in range(-12, 5) for digit in (1, 2, 5)
                 if smallest * 0.999 <= (value := float(f"{digit}e{power}")) <= largest * 1.001)


STEPS_500UV_TO_10V = steps_1_2_5(500e-6, 10.0)
STEPS_1NS_TO_10S = steps_1_2_5(1e-9, 10.0)

_LIVE_SETTINGS_S = 1.0          # how old the settings of a live frame may be, if the capture shows no change
_LEVELS = frozenset({"rms", "vpp", "mean", "vmax", "vmin"})     # the metrics that a clipped signal does not have

_TRACE_METRICS: dict[str, str] = {
    "vrms": "rms",
    "rms": "rms",
    "vpp": "vpp",
    "vavg": "mean",
    "mean": "mean",
    "vmax": "vmax",
    "vmin": "vmin",
    "freq": "freq",
    "period": "period",
    "duty": "duty",
    "rise": "rise_time",
    "fall": "fall_time",
}


def parse_scpi_float(reply: str, *, what: str = "SCPI numeric reply") -> float:
    """The number in an ASCII SCPI reply, in base units. `ProtocolError` if there is none, or it isn't clear which."""
    try:
        val, _unit = parse_reply(reply)
    except ValueError as exc:
        raise ProtocolError(f"{what}: {exc}") from exc
    if not math.isfinite(val) or abs(val) >= NOT_A_NUMBER:
        raise ProtocolError(f"{what}: the instrument has no value ({str(reply).strip()!r})")
    return val


def parse_scpi_bool(reply: str) -> bool:
    token = str(reply or "").strip().upper()
    if token in ("1", "ON", "TRUE"):
        return True
    if token in ("0", "OFF", "FALSE"):
        return False
    # Some scopes return "C1:TRA ON" or ":CHAN1:DISP 1"
    last = token.split()[-1] if token else ""
    if last in ("1", "ON", "TRUE"):
        return True
    if last in ("0", "OFF", "FALSE"):
        return False
    raise ProtocolError(f"cannot parse boolean SCPI reply {reply!r}")


def open_scope_transport(
    endpoint: str | None,
    *,
    default_port: int,
    timeout_ms: int = 5000,
    options: dict[str, Any] | None = None,
    instrument_id: str | None = None,
    model: str | None = None,
    connection: str = "tcp",
) -> Transport:
    """Open a service-backed, raw TCP, VISA, or (`connection="serial"`) serial transport for a SCPI oscilloscope.

    Direct only if no service runs, or if it does not have the instrument: one that does not answer may be using it,
    and one that knows another instrument by this name (`model`, `endpoint`) is an error.
    """
    opts = dict(options or {})
    eff_timeout = int(opts.get("timeout_ms", timeout_ms))

    if instrument_id and not opts.get("direct", False):
        from ...service import launch
        from ...service.client import RemoteScpiTransport

        expect = {"model": model, "endpoint": _registered_endpoint(endpoint, default_port, connection)}
        if opening := opts.get("_log_connection"):
            return opening.scpi(instrument_id, expect, eff_timeout)
        found = launch.service_entry(instrument_id, **expect)
        if found is not None:
            return RemoteScpiTransport.connect(
                found[0],
                instrument_id,
                share=True,
                timeout_ms=eff_timeout,
                expect=expect,          # it may change between the question and the hello
            )

    if not endpoint and connection == "serial":
        raise ValueError("this oscilloscope requires the serial port it is on (e.g. COM6 or /dev/ttyACM0)")
    if not endpoint:
        raise ValueError("LAN oscilloscope requires a TCP address (e.g. tcp://192.168.1.50:5025) or VISA resource")
    return open_direct_link(endpoint, default_port=default_port, timeout_ms=eff_timeout, options=opts,
                            connection=connection)


def open_direct_link(endpoint: Any, *, default_port: int, timeout_ms: int, options: dict[str, Any], connection: str = "tcp",
                     query_idn: bool = False) -> Transport:
    """The scope itself, without a service: this program is then the only one that speaks to it."""
    text = str(endpoint).strip()
    if connection == "serial" and "://" not in text:        # (tcp://: a simulator of the scope)
        return SerialScpiTransport.open(text, timeout_ms=timeout_ms, dtr=options.get("dtr", True), query_idn=query_idn)
    if _VISA_RESOURCE_RE.match(text):
        return VisaTransport.open(text, timeout_ms=timeout_ms, backend=options.get("backend", "auto"), eol="\n",
                                  query_idn=query_idn)
    return TcpSocketTransport.open(text, timeout_ms=timeout_ms, default_port=default_port, query_idn=query_idn)


def _registered_endpoint(endpoint: str | None, default_port: int, connection: str = "tcp") -> str | None:
    from ..registry import normal_endpoint

    return normal_endpoint(endpoint, connection=connection, default_port=default_port)


class ScpiScopeBase:
    """Common `WaveformSource` implementation shared by the SCPI scope drivers."""

    model_id: str = ""
    display_name: str = ""
    connection: str = "tcp"             # "tcp" (or VISA), or "serial"
    default_port: int = 5025
    idn_match: str = ""
    channel_count: int = 4
    # what the desktop offers; `max_points`: of one record, None if it can be more than any choice of depth
    vdiv_choices: tuple[float, ...] = STEPS_500UV_TO_10V
    timebase_choices: tuple[float, ...] = STEPS_1NS_TO_10S
    memory_depths: tuple[str, ...] = ()
    probe_choices: tuple[int, ...] = (1, 10, 100)
    max_points: int | None = None
    has_remote_mode: bool = False       # `set_remote_mode`: faster frames, without traces on its own screen

    def __init__(
        self,
        transport: Transport,
        *,
        channel_count: int | None = None,
        verify_idn: bool = False,
    ) -> None:
        self._transport = transport
        self._holds = 0                                         # nested `_hold_session`: the link stays the same within
        self._link_lost = False                                 # closed to change over, and the new one did not open
        self._reopen: Callable[[], Transport] | None = None     # opens the same link again
        self._live_seen: tuple[tuple, dict[str, str], float] | None = None     # see `live_frame`
        self._watch: ServiceWatch | None = None                 # of a direct connection: for a service that has it
        if channel_count is not None:
            self.channel_count = int(channel_count)
        self.channels: tuple[str, ...] = tuple(f"CH{i}" for i in range(1, self.channel_count + 1))
        self.identity: str = getattr(transport, "identity", None) or ""
        if verify_idn:
            self._verify_identity()

    @property
    def transport(self) -> Transport:
        """The link to the scope. Asked for outside a longer operation, it goes through a service that has the scope by
        now (`_go_through_service`), so single settings do as well."""
        if not self._holds:
            self._go_through_service()
        return self._transport

    @transport.setter
    def transport(self, link: Transport) -> None:
        self._transport = link

    @property
    def link_lost(self) -> bool:
        """The connection can no longer be used."""
        return self._link_lost or bool(getattr(self._transport, "lost", False))

    def _verify_identity(self) -> None:
        idn = self.identify()
        if self.idn_match and not re.search(self.idn_match, idn):
            raise DsoError(
                f"instrument identity {idn!r} does not match {self.display_name} "
                f"(expected /{self.idn_match}/); pass options.skip_idn_check=true to override"
            )

    def _check_channel(self, channel: int) -> int:
        ch = int(channel)
        if not (1 <= ch <= self.channel_count):
            raise ValueError(f"channel must be 1..{self.channel_count} for {self.display_name}, got {channel!r}")
        return ch

    @classmethod
    def _open_transport(cls, endpoint: str | None, *, timeout_ms: int, options: dict[str, Any],
                        instrument_id: str | None, model: str | None) -> tuple[Transport, Callable[[Any], None]]:
        """The link, and what prepares a driver for going through a service that is started later."""
        def open_link() -> Transport:
            return open_scope_transport(endpoint, default_port=cls.default_port, timeout_ms=timeout_ms,
                                        options=options, instrument_id=instrument_id, model=model,
                                        connection=cls.connection)

        def follow_service(driver: ScpiScopeBase) -> None:
            if instrument_id and not options.get("direct", False):
                from ...service.launch import ServiceWatch

                driver._reopen = open_link
                driver._watch = ServiceWatch(instrument_id, model=model,
                                             endpoint=_registered_endpoint(endpoint, cls.default_port,
                                                                            cls.connection))

        return open_link(), follow_service

    def _go_through_service(self) -> None:
        """Two programs on one scope change the source of each other's waveform reads. So a direct connection goes
        through a service that was started since and has this scope. A service that is there but does not answer may
        have it: that is an error (`ServiceGone`), as it is when the scope is opened."""
        if self._watch is None or self._reopen is None or hasattr(self._transport, "hold"):
            return
        if not self._watch.appeared(must_answer=True) and not self._link_lost:
            return
        old = self._transport
        try:
            if self._link_lost:
                raise ServiceGone("the connection was closed before")
            new = self._reopen()                # the link that works stays until the new one is there
        except DsoError:
            # the scope may take only one connection, and the service could not have it while this one is open
            with contextlib.suppress(Exception):
                old.close()
            self._link_lost = True
            new = self._reopen()
        else:
            with contextlib.suppress(Exception):
                old.close()
        self._transport, self._link_lost = new, False
        log.info("%s goes through %s from now on", self.display_name, new.resource_name)

    @contextlib.contextmanager
    def _hold_session(self) -> Iterator[None]:
        """Acquire the ScopeService instrument lock across a multi-command sequence when remote."""
        if not self._holds:
            self._go_through_service()
        self._holds += 1
        try:
            hold_fn = getattr(self._transport, "hold", None)
            with hold_fn() if callable(hold_fn) else contextlib.nullcontext():
                yield
        finally:
            self._holds -= 1

    def hold(self) -> contextlib.AbstractContextManager[None]:
        """Several requests that belong together: no other program gets in between."""
        return self._hold_session()

    def _wanted_channels(self, channels) -> list[int]:
        """The channels to capture: those asked for, or all that are on. One that is off has no signal, only what is
        left in the memory of the scope, so it is refused."""
        on = [ch for ch in range(1, self.channel_count + 1) if channels is None and self.channel_enabled(ch)]  # type: ignore[attr-defined]
        if channels is None:
            if not on:
                raise DsoError(f"{self.display_name}: no channels are enabled")
            return on
        wanted = [self._check_channel(c) for c in channels]
        off = [f"CH{ch}" for ch in wanted if not self.channel_enabled(ch)]  # type: ignore[attr-defined]
        if off:
            raise DsoError(f"{self.display_name}: {' and '.join(off)} {'is' if len(off) == 1 else 'are'} off; "
                           "switch on what you want to capture")
        return wanted

    @staticmethod
    def _check_depth(depth: int | None) -> int | None:
        if depth is None:
            return None
        if isinstance(depth, bool) or int(depth) != depth or depth <= 0:
            raise ValueError(f"depth must be a whole number of points above 0, or None for the whole record, not {depth!r}")
        return int(depth)

    def _acquisition(self, query: str, waiting: tuple[str, ...]) -> tuple[bool, bool | None, bool]:
        """(triggered, fresh, running) from the trigger state. While the scope waits for a trigger, the record is the
        one before; while it is stopped, it is whatever was there. In AUTO it did not wait for a trigger."""
        state = self.transport.query(query).strip().upper()
        if state in waiting:
            return False, False, True
        if state == "STOP":
            return True, False, False
        if not state:
            return True, None, False
        return state != "AUTO", True, True

    @contextlib.contextmanager
    def _stopped(self, stop: str, run: str) -> Iterator[None]:
        """Within `_hold_session`: stop the acquisition, and start it again afterwards. If this program cannot (it
        was killed, or somebody took the scope over), the service does."""
        promise = getattr(self.transport, "on_release", lambda _cmd: None)
        promise(run)
        try:
            self.transport.write(stop)
            yield
        finally:
            try:
                self.transport.write(run)
                promise(None)
            except Exception as exc:  # noqa: BLE001 - the capture, or its own error, matters more
                log.warning("%s: could not start the acquisition again: %s", self.display_name, exc)

    def _number(self, query: str) -> float | None:
        reply = self.transport.query(query)
        with contextlib.suppress(ProtocolError):
            return parse_scpi_float(reply)
        return None

    def _read_setting(self, out: dict[str, str], key: str, query: str, parse: Callable[[str], Any] = str.strip) -> None:
        """An answer that makes no sense is left out. A scope that does not answer at all is an error."""
        reply = self.transport.query(query)
        with contextlib.suppress(ProtocolError):
            out[key] = str(parse(reply))

    def _query_binary(self, cmd: str) -> bytes:
        if hasattr(self.transport, "query_binary"):
            return self.transport.query_binary(cmd)
        self.transport.write(cmd)
        return self.transport.read_raw()

    def identify(self) -> str:
        if not self.identity:
            self.identity = self.transport.query("*IDN?").strip()
        return self.identity

    def idn(self) -> str:
        """Alias for `identify()` matching SCPI `*IDN?` conventions."""
        return self.identify()

    def capture(self, channels: list[int] | tuple[int, ...] | None = None, *, depth: int | None = None) -> Capture:
        raise NotImplementedError

    def settings(self) -> dict[str, str]:
        raise NotImplementedError

    def capture_with_settings(self, **kwargs: Any) -> tuple[Capture, dict[str, str]]:
        """A capture and the settings it was made with: nobody else gets the scope in between. If the settings cannot
        be read, the capture is not lost with them: they then say why."""
        with self._hold_session():
            cap = self.capture(**kwargs)
            return cap, self._settings_or_why()

    def _settings_or_why(self) -> dict[str, str]:
        try:
            return self.settings()
        except DsoError as exc:
            return self._why_no_settings(exc)

    def _why_no_settings(self, exc: DsoError) -> dict[str, str]:
        log.warning("%s: captured, but its settings could not be read: %s", self.display_name, exc)
        return {"Model": self.display_name, "Settings not read": str(exc)}

    def live_frame(self, *, depth: int | None = None, reread: bool = False) -> tuple[Capture, dict[str, str]]:
        """A capture and its settings, for a program that shows one after the other.

        To read all settings takes longer than the capture. So they are read again if the capture shows a change (of
        the channels, V/div, offset or time base), with `reread`, and once a second: what the capture does not show,
        such as the trigger level, can be that old."""
        with self._hold_session():
            cap = self.capture(depth=depth)
            shape = tuple((ch, tr.vdiv, tr.offset, tr.srate, len(tr.volts)) for ch, tr in sorted(cap.traces.items()))
            seen, self._live_seen = self._live_seen, None
            if seen is not None and not reread and seen[0] == shape and time.monotonic() - seen[2] < _LIVE_SETTINGS_S:
                self._live_seen = seen
                return cap, dict(seen[1])
            try:
                settings = self.settings()
            except DsoError as exc:
                return cap, self._why_no_settings(exc)
            self._live_seen = shape, dict(settings), time.monotonic()
            return cap, settings

    def live_pause_s(self, cap: Capture) -> float:
        """How long a program that shows one capture after the other leaves the scope alone after this one.

        Several channels are read while the scope is stopped (`_stopped`), so it then needs time for a new record."""
        if len(cap.traces) < 2:
            return 0.05
        return min(0.45, max(0.2, *(len(tr.volts) / tr.srate for tr in cap.traces.values())))

    def set_settings(self, changes: dict[str, str]) -> dict[str, str]:
        """Apply standard MetriDeck settings dict keys (`:TIMebase:SCALe`, `:CHANnel{n}:*`, `:TRIGger:*`)
        and return the resulting `settings()` snapshot (satisfies `WaveformSource`)."""
        trig_kwargs: dict[str, Any] = {}
        ch_kwargs: dict[int, dict[str, Any]] = {}
        with self._hold_session():
            for raw_key, raw_val in (changes or {}).items():
                key = str(raw_key).strip()
                ku = key.upper()
                val = str(raw_val).strip()
                if ku in (":TIMEBASE:SCALE", ":TIM:SCAL", ":TIM:MAIN:SCAL"):
                    self.set_timebase(float(val))  # type: ignore[attr-defined]
                elif ku in (":ACQUIRE:MDEPTH", ":ACQ:MDEP"):
                    self.set_memory_depth(val)  # type: ignore[attr-defined]
                elif ku in (":TRIGGER:EDGE:SOURCE", ":TRIG:EDGE:SOUR"):
                    trig_kwargs["source"] = val
                elif ku in (":TRIGGER:EDGE:SLOPE", ":TRIG:EDGE:SLOP"):
                    trig_kwargs["slope"] = val
                elif ku in (":TRIGGER:EDGE:LEVEL", ":TRIG:EDGE:LEV"):
                    trig_kwargs["level"] = float(val)
                elif ku in (":TRIGGER:MODE", ":TRIG:SWE"):
                    trig_kwargs["mode"] = val
                else:
                    m = re.match(r"^:CHAN(?:NEL)?(\d+):([A-Z]+)$", ku)
                    if m:
                        ch = self._check_channel(int(m.group(1)))
                        sub = m.group(2)
                        entry = ch_kwargs.setdefault(ch, {})
                        if sub in ("DISPLAY", "DISP", "SWITCH", "SWIT"):
                            entry["enabled"] = parse_scpi_bool(val)
                        elif sub in ("SCALE", "SCAL"):
                            entry["vdiv"] = float(val)
                        elif sub in ("OFFSET", "OFFS"):
                            entry["offset"] = float(val)
                        elif sub in ("COUPLING", "COUP"):
                            entry["coupling"] = val
                        elif sub in ("PROBE", "PROB"):
                            entry["probe"] = float(val)
                        elif sub in ("BWLIMIT", "BWL"):
                            entry["bwlimit"] = val
            for ch, kwargs in sorted(ch_kwargs.items()):
                self.set_channel(ch, **kwargs)  # type: ignore[attr-defined]
            if trig_kwargs:
                self.set_trigger(**trig_kwargs)  # type: ignore[attr-defined]
            return self.settings()

    def measure(
        self,
        channel: int,
        item: str | None = None,
        *,
        capture_obj: Capture | None = None,
    ) -> float | None | dict[str, float | None]:
        """Compute one scalar metric (`item='vpp'`) or all standard metrics (`item=None`) on `channel`. A level of a
        clipped signal is None."""
        ch = self._check_channel(channel)
        if item is not None:
            key = str(item or "").strip().lower()
            fn_name = _TRACE_METRICS.get(key)
            if fn_name is None:
                raise ValueError(f"unknown measurement {item!r} (choose from: {', '.join(sorted(_TRACE_METRICS))})")
            cap = capture_obj if capture_obj is not None else self.capture(channels=[ch])
            if ch not in cap.traces:
                return None
            if fn_name in _LEVELS and cap.traces[ch].clipped:
                return None
            val = getattr(cap.traces[ch], fn_name)()
            if val is None:
                return None
            fval = float(val)
            return fval if math.isfinite(fval) else None

        cap = capture_obj if capture_obj is not None else self.capture(channels=[ch])
        if ch not in cap.traces:
            return {}
        trace = cap.traces[ch]
        out: dict[str, float | None] = {}
        for metric_key, fn_name in _TRACE_METRICS.items():
            val = None if fn_name in _LEVELS and trace.clipped else getattr(trace, fn_name)()
            if val is None:
                out[metric_key] = None
            else:
                fval = float(val)
                out[metric_key] = fval if math.isfinite(fval) else None
        return out

    def close(self) -> None:
        self._transport.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
