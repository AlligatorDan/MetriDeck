"""Shared base class and connection helpers for pure-Python LAN/TCP SCPI oscilloscopes.

Zero Qt dependencies. Routes through a running `ScopeService` slot (`RemoteScpiTransport`) when a
configured `instrument_id` is active on the service, and falls back to `TcpSocketTransport` (or
`VisaTransport` when given a VISA resource string) otherwise.
"""
from __future__ import annotations

import contextlib
import logging
import math
import re
from typing import Any

from ...errors import DsoError, ProtocolError
from ...transport import TcpSocketTransport, Transport, VisaTransport
from ...waveform import Capture

log = logging.getLogger(__name__)

_FLOAT_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
_VISA_RESOURCE_RE = re.compile(r"^(?:TCPIP|USB|GPIB|ASRL|PXI|VXI)\d*::", re.IGNORECASE)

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
    """Extract a finite float from an ASCII SCPI reply, raising `ProtocolError` if missing."""
    text = str(reply or "").strip()
    m = _FLOAT_RE.search(text)
    if m is None:
        raise ProtocolError(f"{what}: no numeric value in {text!r}")
    val = float(m.group(0))
    if not math.isfinite(val):
        raise ProtocolError(f"{what}: non-finite value in {text!r}")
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
) -> Transport:
    """Open a service-backed, raw TCP, or VISA transport for a LAN oscilloscope.

    Falls back from service routing ONLY when service discovery fails or has no active slot for
    `instrument_id`; post-connect errors close the remote connection and propagate cleanly.
    """
    opts = dict(options or {})
    eff_timeout = int(opts.get("timeout_ms", timeout_ms))

    if instrument_id and not opts.get("direct", False):
        service_ep = None
        try:
            from ...service import launch

            ep = launch.find_service()
            if ep is not None:
                st = launch.fetch_status(ep, protocol=2)
                slots = (st or {}).get("instruments") or {}
                if instrument_id in slots and not (slots[instrument_id] or {}).get("retiring"):
                    service_ep = ep
        except Exception as exc:  # noqa: BLE001 - service unavailable -> direct fallback
            log.debug("service discovery unavailable for %s: %s", instrument_id, exc)

        if service_ep is not None:
            from ...service.client import RemoteScpiTransport

            return RemoteScpiTransport.connect(
                service_ep,
                instrument_id,
                share=True,
                timeout_ms=eff_timeout,
            )

    if not endpoint:
        raise ValueError("LAN oscilloscope requires a TCP address (e.g. tcp://192.168.1.50:5025) or VISA resource")
    text = str(endpoint).strip()
    if _VISA_RESOURCE_RE.match(text):
        return VisaTransport.open(text, timeout_ms=eff_timeout, backend=opts.get("backend", "auto"), eol="\n")
    return TcpSocketTransport.open(text, timeout_ms=eff_timeout, default_port=default_port)


class ScpiScopeBase:
    """Common `WaveformSource` implementation shared by Siglent HD and Rigol DHO drivers."""

    model_id: str = ""
    display_name: str = ""
    default_port: int = 5025
    idn_match: str = ""
    channel_count: int = 4

    def __init__(
        self,
        transport: Transport,
        *,
        channel_count: int | None = None,
        verify_idn: bool = False,
    ) -> None:
        self.transport = transport
        if channel_count is not None:
            self.channel_count = int(channel_count)
        self.channels: tuple[str, ...] = tuple(f"CH{i}" for i in range(1, self.channel_count + 1))
        self.identity: str = getattr(transport, "identity", None) or ""
        if verify_idn:
            self._verify_identity()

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

    def _hold_session(self):
        """Acquire the ScopeService instrument lock across a multi-command sequence when remote."""
        hold_fn = getattr(self.transport, "hold", None)
        return hold_fn() if callable(hold_fn) else contextlib.nullcontext()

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
        """Compute one scalar metric (`item='vpp'`) or all standard metrics (`item=None`) on `channel`."""
        ch = self._check_channel(channel)
        if item is not None:
            key = str(item or "").strip().lower()
            fn_name = _TRACE_METRICS.get(key)
            if fn_name is None:
                raise ValueError(f"unknown measurement {item!r} (choose from: {', '.join(sorted(_TRACE_METRICS))})")
            cap = capture_obj if capture_obj is not None else self.capture(channels=[ch])
            if ch not in cap.traces:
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
            val = getattr(trace, fn_name)()
            if val is None:
                out[metric_key] = None
            else:
                fval = float(val)
                out[metric_key] = fval if math.isfinite(fval) else None
        return out

    def close(self) -> None:
        self.transport.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
