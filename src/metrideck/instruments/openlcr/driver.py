"""Core driver, link protocol, and serial transport for the FNIRSI LC1020E (OpenLCR)."""
from __future__ import annotations

import contextlib
import logging
import math
import socket
import threading
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ...errors import DsoError, ProtocolError, ScopeTimeout
from ...names import program_name
from .protocol import (
    BAUD,
    HIST_BEGIN,
    HIST_END,
    LOG_BEGIN,
    LOG_END,
    MATCH_BEGIN,
    MATCH_END,
    SUPPORTED_BIAS_THRESHOLDS,
    SUPPORTED_CIRCUITS,
    SUPPORTED_FREQUENCIES,
    SUPPORTED_FUNCS,
    SUPPORTED_HIST_SPANS,
    SUPPORTED_SECS,
    SUPPORTED_SPEEDS,
    LcrConfig,
    LcrIdentity,
    LcrReading,
    OpenLcrError,
    format_bias_arg,
    format_freq_arg,
    format_level_arg,
    format_range_arg,
    parse_bmp_end,
    parse_bmp_header,
    parse_hist_rows,
    parse_idn,
    parse_log_rows,
    parse_match_rows,
    parse_meas_row,
    parse_syst_err,
    raise_if_err_reply,
)

if TYPE_CHECKING:
    from .workflows import BatchSession, BatchSpec, SweepPoint, SweepResult

log = logging.getLogger(__name__)

_WAIT_TIMEOUT_CAP_MS = 60000
_RESYNC_S = 20.0            # how long a resync reads past stale replies (a screen cut short: ~13 s at 115200)


@runtime_checkable
class OpenLcrLink(Protocol):
    """Transport abstraction for talking to an OpenLCR meter (serial, fake, or service)."""

    @property
    def identity(self) -> LcrIdentity: ...

    def query(self, cmd: str, timeout_s: float | None = None) -> str: ...

    def write(self, cmd: str) -> None: ...

    def read_screen_bmp(self, timeout_s: float = 10.0) -> bytes: ...

    def read_framed_block(
        self,
        cmd: str,
        begin_marker: str,
        end_marker: str,
        timeout_s: float = 10.0,
    ) -> list[str]: ...

    def close(self) -> None: ...


def _bias_threshold(token: str | None) -> str | None:
    """A `BIAS:FROM?` reply as the token `set_bias` takes (`1e-6` ... `1e-3`), matched by value when the meter
    writes it another way (`0.0001`, `1.000e-04`); None when it matches none, so the threshold is left alone."""
    if token is None:
        return None
    text = token.strip().lower()
    if text in SUPPORTED_BIAS_THRESHOLDS:
        return text
    try:
        value = float(text)
    except ValueError:
        return None
    for allowed in SUPPORTED_BIAS_THRESHOLDS:
        if math.isclose(value, float(allowed), rel_tol=1e-6):
            return allowed
    return None


class SerialOpenLcrLink:
    """Direct USB-CDC serial link to a FNIRSI LC1020E running OpenLCR."""

    def __init__(self, port: str, *, timeout_s: float = 3.0):
        self.port = port
        self._timeout_s = float(timeout_s)
        self._serial: Any = None
        self._identity: LcrIdentity | None = None
        self._lock = threading.RLock()
        # An exchange that failed partway (a reply later than the timeout, a block cut short) can leave the rest
        # of its reply on the way, which the next command would read as its own answer: every later reading
        # one behind (review finding 4). Out of step, the next exchange first puts the link back (`_resync`).
        self._out_of_step = False

    def open(self) -> LcrIdentity:
        """Open the serial port (115200 8N1, DTR asserted) and verify `*IDN?`."""
        with self._lock:
            if self._serial is not None:
                assert self._identity is not None
                return self._identity
            import serial  # lazy import so importing openlcr never requires pyserial

            try:
                ser = serial.Serial(
                    self.port,
                    baudrate=BAUD,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    timeout=self._timeout_s,
                    write_timeout=self._timeout_s,
                )
            except serial.SerialException as exc:
                raise DsoError(f"failed to open OpenLCR serial port {self.port}: {exc}") from exc

            self._serial = ser
            try:
                ser.dtr = True
                if hasattr(ser, "reset_input_buffer"):
                    ser.reset_input_buffer()
                self._drain_stale(ser)
                raw_idn = self._query_unlocked("*IDN?", timeout_s=self._timeout_s)
                self._identity = parse_idn(raw_idn)
                return self._identity
            except BaseException:
                self.close()
                raise

    @staticmethod
    def _drain_stale(ser: Any) -> None:
        in_waiting = getattr(ser, "in_waiting", 0)
        if isinstance(in_waiting, int) and in_waiting > 0:
            ser.read(in_waiting)

    def _drop_unasked(self, ser: Any) -> None:
        """In step, the meter owes nothing: what has arrived are rows of "Stream readings", which can be switched on at
        the meter. The next command would take one for its answer, and every answer after that would be one behind."""
        waiting = getattr(ser, "in_waiting", 0)
        if isinstance(waiting, int) and waiting > 0 and not ser.read(waiting).endswith(b"\n"):
            ser.read_until(b"\n")                    # the rest of a row that is just coming in

    def _require_open(self) -> Any:
        if self._serial is None:
            raise DsoError("OpenLCR serial link is closed")
        return self._serial

    @property
    def identity(self) -> LcrIdentity:
        if self._identity is None:
            raise DsoError("OpenLCR serial link has not been opened")
        return self._identity

    @contextlib.contextmanager
    def _with_timeout(self, ser: Any, timeout_s: float | None) -> Iterator[None]:
        if timeout_s is None:
            yield
            return
        prev = ser.timeout
        ser.timeout = float(timeout_s)
        try:
            yield
        finally:
            ser.timeout = prev

    def _send_line(self, ser: Any, cmd: str) -> None:
        line = cmd.strip()
        if not line:
            raise ValueError("OpenLCR command cannot be empty")
        payload = (line + "\n").encode("ascii")
        ser.write(payload)
        if hasattr(ser, "flush"):
            ser.flush()

    def _readline_unlocked(self, ser: Any, cmd_for_error: str) -> str:
        raw = ser.read_until(b"\n")
        if not raw or not raw.endswith(b"\n"):
            raise ScopeTimeout(f"OpenLCR timed out waiting for reply to {cmd_for_error!r}")
        return raw.decode("ascii", errors="replace").rstrip("\r\n")

    def _read_exact_unlocked(self, ser: Any, nbytes: int, cmd_for_error: str) -> bytes:
        buf = bytearray()
        while len(buf) < nbytes:
            chunk = ser.read(nbytes - len(buf))
            if not chunk:
                raise ScopeTimeout(
                    f"OpenLCR timed out after {len(buf)}/{nbytes} bytes for {cmd_for_error!r}"
                )
            buf.extend(chunk)
        return bytes(buf)

    def _query_unlocked(self, cmd: str, timeout_s: float | None = None) -> str:
        ser = self._require_open()
        with self._with_timeout(ser, timeout_s):
            self._send_line(ser, cmd)
            return self._readline_unlocked(ser, cmd)

    @contextlib.contextmanager
    def _exchange(self) -> Iterator[Any]:
        """One exchange with the meter, with the lock held: a link out of step is put back in step first, and
        one that fails partway is out of step until the next exchange has done that."""
        ser = self._require_open()
        if self._out_of_step:
            self._resync_unlocked(ser)
        else:
            self._drop_unasked(ser)
        try:
            yield ser
        except OpenLcrError:
            raise                                   # the meter's whole answer: a refusal in one line
        except BaseException:
            self._out_of_step = True
            raise

    def _resync_unlocked(self, ser: Any) -> None:
        """Put the link back in step: drop what has arrived, send `*IDN?`, and read past every line until its
        answer. The meter answers in order, so whatever it still owed (a late reply, the rest of a block) comes
        before that answer, and nothing after it is stale. Until the answer is found the link stays out of step,
        and the exchange that asked is refused with the reason."""
        if hasattr(ser, "reset_input_buffer"):
            ser.reset_input_buffer()
        self._drain_stale(ser)
        deadline = time.monotonic() + _RESYNC_S
        with self._with_timeout(ser, self._timeout_s):
            self._send_line(ser, "*IDN?")
            while time.monotonic() < deadline:
                raw = ser.read_until(b"\n")
                if not raw:
                    break                               # nothing more is coming: no answer to *IDN?
                try:
                    parse_idn(raw.decode("ascii", errors="replace"))
                except (DsoError, ValueError):
                    continue                            # a stale reply, or a piece of a block cut short
                self._out_of_step = False
                log.info("OpenLCR on %s: back in step after a reply that came late", self.port)
                return
        raise ScopeTimeout(f"OpenLCR on {self.port} is out of step after a late or cut-short reply, and did "
                           "not answer *IDN? to put it back; the next command tries again")

    def query(self, cmd: str, timeout_s: float | None = None) -> str:
        with self._lock, self._exchange():
            return self._query_unlocked(cmd, timeout_s=timeout_s)

    def write(self, cmd: str) -> None:
        with self._lock, self._exchange() as ser:
            self._send_line(ser, cmd)

    def read_screen_bmp(self, timeout_s: float = 10.0) -> bytes:
        with self._lock, self._exchange() as ser:
            with self._with_timeout(ser, timeout_s):
                self._send_line(ser, "SCREEN?")
                header = self._readline_unlocked(ser, "SCREEN?")
                nbytes = parse_bmp_header(header)
                bmp = self._read_exact_unlocked(ser, nbytes, "SCREEN?")
                end_line = self._readline_unlocked(ser, "SCREEN? end marker")
                if end_line == "":
                    end_line = self._readline_unlocked(ser, "SCREEN? end marker")
                parse_bmp_end(end_line)
                return bmp

    def read_framed_block(
        self,
        cmd: str,
        begin_marker: str,
        end_marker: str,
        timeout_s: float = 10.0,
    ) -> list[str]:
        with self._lock, self._exchange() as ser:
            with self._with_timeout(ser, timeout_s):
                self._send_line(ser, cmd)
                first = self._readline_unlocked(ser, cmd)
                raise_if_err_reply(first)
                if first.strip() != begin_marker:
                    raise ProtocolError(
                        f"expected start marker {begin_marker!r} for {cmd!r}, got {first!r}"
                    )
                lines: list[str] = []
                deadline = time.monotonic() + float(timeout_s)
                while True:
                    if time.monotonic() > deadline:
                        raise ScopeTimeout(f"OpenLCR timed out before {end_marker!r} for {cmd!r}")
                    line = self._readline_unlocked(ser, cmd)
                    if line.strip() == end_marker:
                        return lines
                    lines.append(line)

    def close(self) -> None:
        with self._lock:
            ser = self._serial
            self._serial = None
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass


class OpenLCR:
    """High-level client for the FNIRSI LC1020E running OpenLCR."""

    def __init__(self, link: OpenLcrLink):
        self._link = link
        self._closed = False

    @classmethod
    def open(cls, port: str | None = None, *, fake: bool = False, timeout_s: float = 3.0) -> OpenLCR:
        """Open a direct serial OpenLCR session, or a simulated `FakeLCRLink` when `fake=True`."""
        if fake:
            from .fake import FakeLCRLink

            return cls(FakeLCRLink())
        if not port:
            raise ValueError("serial port is required when fake=False (for example 'COM7')")
        link = SerialOpenLcrLink(port, timeout_s=timeout_s)
        link.open()
        return cls(link)

    @classmethod
    def connect(
        cls,
        instrument: str | None = None,
        *,
        direct: bool = False,
        port: str | None = None,
        fake: bool = False,
        name: str | None = None,
        kind: str = "client",
        share: bool = False,
        wait_s: float | None = None,
        on_wait: Callable[[dict | None], None] | None = None,
        expect_port: str | None = None,
        cancel: threading.Event | None = None,
        on_socket: Callable[[socket.socket], None] | None = None,
    ) -> OpenLCR:
        """Connect to a configured OpenLCR meter through the MetriDeck service, directly, or fake."""
        if fake:
            return cls.open(None, fake=True)
        from ...service import launch
        from ...service.protocol import check_cancel
        from .remote import RemoteOpenLcrLink, refuse_port_held_by_service

        if direct:
            if port:
                refuse_port_held_by_service(port, cancel=cancel, on_socket=on_socket)
            check_cancel(cancel)
            return cls.open(port, fake=False)

        target_id = instrument or "openlcr"
        watched = {} if cancel is None and on_socket is None else {"cancel": cancel, "on_socket": on_socket}
        for attempt in range(2):
            check_cancel(cancel)
            ep = launch.ensure_service(**watched)
            try:
                link = RemoteOpenLcrLink.connect(
                    ep,
                    target_id,
                    name=name or program_name(),
                    kind=kind,
                    share=share,
                    wait_s=wait_s,
                    on_wait=on_wait,
                    expect_port=expect_port,
                    cancel=cancel,
                    on_socket=on_socket,
                )
            except DsoError as exc:
                if attempt == 0 and str(exc).startswith("lost connection to the scope service"):
                    continue
                raise
            try:
                return cls(link)
            except BaseException:
                link.close()
                raise
        raise AssertionError("unreachable")

    def __enter__(self) -> OpenLCR:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._link.close()

    @property
    def link(self) -> OpenLcrLink:
        return self._link

    @property
    def identity(self) -> LcrIdentity:
        return self._link.identity

    @property
    def service_lost(self) -> str | None:
        return getattr(self._link, "service_lost", None)

    @property
    def service_taken_over(self) -> str | None:
        return getattr(self._link, "service_taken_over", None)

    def hold(self, wait_s: float | None = None) -> contextlib.AbstractContextManager[None]:
        """Keep the meter across several commands when connected through the service."""
        hold_fn = getattr(self._link, "hold", None)
        return contextlib.nullcontext() if hold_fn is None else hold_fn(wait_s)

    def ask_release(self) -> bool:
        ask = getattr(self._link, "ask_release", None)
        return False if ask is None else ask()

    def override(self) -> dict | None:
        over = getattr(self._link, "override", None)
        return None if over is None else over()

    def release(self) -> None:
        rel = getattr(self._link, "release", None)
        if rel is not None:
            rel()

    def abort(self) -> None:
        ab = getattr(self._link, "abort", None)
        if ab is not None:
            ab()

    def check_error(self) -> tuple[int, str]:
        """Query `SYST:ERR?` and return `(code, message)`."""
        return parse_syst_err(self._link.query("SYST:ERR?"))

    def _raise_if_error(self) -> None:
        code, msg = self.check_error()
        if code != 0:
            raise OpenLcrError(code, msg)

    def clear_errors(self) -> None:
        """Clear the stored error slot (`*CLS`)."""
        self._link.write("*CLS")

    def opc(self) -> bool:
        """Verify link responsiveness via `*OPC?`."""
        reply = self._link.query("*OPC?").strip()
        raise_if_err_reply(reply)
        if reply != "1":
            raise ProtocolError(f"unexpected *OPC? reply: {reply!r}")
        return True

    def measure(self) -> LcrReading:
        """Return the current measurement row (`MEAS?`)."""
        return parse_meas_row(self._link.query("MEAS?"))

    def _wait_timeout_ms_and_deadline(self, timeout_ms: int) -> tuple[int, float]:
        ms = int(timeout_ms)
        if ms <= 0:
            ms = 5000
        ms = min(ms, _WAIT_TIMEOUT_CAP_MS)
        return ms, max(3.0, ms / 1000.0 + 2.0)

    def measure_next(self, timeout_ms: int = 5000) -> LcrReading:
        """Wait for the next measurement frame (`MEAS:NEXT? [ms]`)."""
        ms, link_timeout = self._wait_timeout_ms_and_deadline(timeout_ms)
        reply = self._link.query(f"MEAS:NEXT? {ms}", timeout_s=link_timeout)
        return parse_meas_row(reply)

    def measure_stable(self, timeout_ms: int = 5000) -> LcrReading:
        """Wait for a stabilized measurement (`MEAS:STAB? [ms]`)."""
        ms, link_timeout = self._wait_timeout_ms_and_deadline(timeout_ms)
        reply = self._link.query(f"MEAS:STAB? {ms}", timeout_s=link_timeout)
        return parse_meas_row(reply)

    def _query_bool(self, cmd: str) -> bool:
        reply = self._link.query(cmd).strip()
        raise_if_err_reply(reply)
        if reply in ("0", "1"):
            return reply == "1"
        raise ProtocolError(f"expected '0' or '1' from {cmd!r}, got {reply!r}")

    def _query_token(self, cmd: str) -> str:
        reply = self._link.query(cmd).strip()
        raise_if_err_reply(reply)
        return reply

    def config(self) -> LcrConfig:
        """Read the full active meter configuration."""
        freq_str = self._query_token("FREQ?")
        try:
            freq_hz = int(float(freq_str))
        except ValueError as exc:
            raise ProtocolError(f"invalid FREQ? reply: {freq_str!r}") from exc
        lev_str = self._query_token("LEV?")
        try:
            level_v = float(lev_str)
        except ValueError as exc:
            raise ProtocolError(f"invalid LEV? reply: {lev_str!r}") from exc

        return LcrConfig(
            freq_hz=freq_hz,
            freq_auto=self._query_bool("FREQ:AUTO?"),
            level_v=level_v,
            level_auto=self._query_bool("LEV:AUTO?"),
            speed=self._query_token("SPEED?").upper(),
            func=self._query_token("FUNC?").upper(),
            sec=self._query_token("SEC?").upper(),
            circuit=self._query_token("CIRC?").upper(),
            range_mode=self._query_token("RANGE?").upper(),
            bias=self._query_bool("BIAS?"),
            bias_auto=self._query_bool("BIAS:AUTO?"),
            bias_from=self._query_token("BIAS:FROM?"),
        )

    def set_freq(self, freq: int | float | str) -> int:
        """Set test frequency (`100`, `120`, `1K`, `10K`, `100K`, `AUTO`, or numeric Hz)."""
        token = format_freq_arg(freq)
        self._link.write(f"FREQ {token}")
        self._raise_if_error()
        return int(float(self._query_token("FREQ?")))

    def set_level(self, level: float | int | str) -> float:
        """Set AC test level (`0.1`, `0.3`, `0.6`, or `AUTO`)."""
        token = format_level_arg(level)
        self._link.write(f"LEV {token}")
        self._raise_if_error()
        return float(self._query_token("LEV?"))

    def set_speed(self, speed: str) -> str:
        """Set measurement speed (`AUTO`, `PRECISE`, `SLOW`, `MED`, `FAST`)."""
        token = speed.strip().upper()
        if token not in SUPPORTED_SPEEDS:
            raise ValueError(f"unsupported speed {speed!r}; choose from {SUPPORTED_SPEEDS}")
        self._link.write(f"SPEED {token}")
        self._raise_if_error()
        return self._query_token("SPEED?").upper()

    def set_func(self, func: str) -> str:
        """Set primary measurement function (`AUTO`, `R`, `C`, `L`, `Z`)."""
        token = func.strip().upper()
        if token not in SUPPORTED_FUNCS:
            raise ValueError(f"unsupported function {func!r}; choose from {SUPPORTED_FUNCS}")
        self._link.write(f"FUNC {token}")
        self._raise_if_error()
        return self._query_token("FUNC?").upper()

    def set_sec(self, sec: str) -> str:
        """Set secondary measurement parameter (`AUTO`, `ESR`, `D`, `Q`, `THETA`, `X`)."""
        token = sec.strip().upper()
        if token not in SUPPORTED_SECS:
            raise ValueError(f"unsupported secondary parameter {sec!r}; choose from {SUPPORTED_SECS}")
        self._link.write(f"SEC {token}")
        self._raise_if_error()
        return self._query_token("SEC?").upper()

    def set_circuit(self, circuit: str) -> str:
        """Set equivalent circuit model (`AUTO`, `SER`, `PAR`)."""
        token = circuit.strip().upper()
        if token not in SUPPORTED_CIRCUITS:
            raise ValueError(f"unsupported circuit {circuit!r}; choose from {SUPPORTED_CIRCUITS}")
        self._link.write(f"CIRC {token}")
        self._raise_if_error()
        return self._query_token("CIRC?").upper()

    def set_range(self, range_mode: str) -> str:
        """Set measurement range (`AUTO`, `100`, `1K`, `10K`, `100K`)."""
        token = format_range_arg(range_mode)
        self._link.write(f"RANGE {token}")
        self._raise_if_error()
        return self._query_token("RANGE?").upper()

    def set_bias(self, bias: bool | int | str, *, bias_from: str | None = None) -> bool:
        """Set DC bias (`0`/`False`, `1`/`True`, or `'AUTO'`) and optional threshold."""
        if bias_from is not None:
            thresh = bias_from.strip().lower()
            if thresh not in SUPPORTED_BIAS_THRESHOLDS:
                raise ValueError(
                    f"unsupported bias threshold {bias_from!r}; choose from {SUPPORTED_BIAS_THRESHOLDS}"
                )
            self._link.write(f"BIAS:FROM {thresh}")
            self._raise_if_error()
        token = format_bias_arg(bias)
        self._link.write(f"BIAS {token}")
        self._raise_if_error()
        return self._query_bool("BIAS?")

    def auto_all(self) -> LcrConfig:
        """Reset all measurement parameters to automatic (`AUTO:ALL`)."""
        self._link.write("AUTO:ALL")
        self._raise_if_error()
        return self.config()

    def _restore_config(self, cfg: LcrConfig) -> None:
        """Put back a configuration `config()` read. DC bias is switched off first, so restoring a 0.6 V AC
        level never triggers -221, and is put back last. Every step is tried even when one is refused, so one
        refusal does not leave the rest - bias included - as the run left them (review finding 8); the
        refusals are raised together once all were tried. A `BIAS:FROM?` threshold in a form `set_bias` does
        not take (only the simulator's form is known) is matched to a supported one by value, or left as the
        meter has it, and bias itself is still put back."""
        failures: list[str] = []

        def step(what: str, fn: Callable[..., object], *args: object, **kwargs: object) -> None:
            try:
                fn(*args, **kwargs)
            except (DsoError, ValueError) as exc:
                failures.append(f"{what}: {exc}")

        def bias_off() -> None:
            self._link.write("BIAS 0")
            self._raise_if_error()

        step("bias off", bias_off)
        step("frequency", self.set_freq, "AUTO" if cfg.freq_auto else cfg.freq_hz)
        step("AC level", self.set_level, "AUTO" if cfg.level_auto else cfg.level_v)
        step("speed", self.set_speed, cfg.speed)
        step("function", self.set_func, cfg.func)
        step("secondary", self.set_sec, cfg.sec)
        step("circuit", self.set_circuit, cfg.circuit)
        step("range", self.set_range, cfg.range_mode)
        bias_arg: bool | str = "AUTO" if cfg.bias_auto else cfg.bias
        step("bias", self.set_bias, bias_arg, bias_from=_bias_threshold(cfg.bias_from))
        if failures:
            raise ProtocolError("OpenLCR settings were not all restored: " + "; ".join(failures))

    @contextlib.contextmanager
    def preserved(self) -> Iterator[OpenLCR]:
        """Snapshot the initial `LcrConfig`, yield `self`, and restore it on exit. When the run itself failed,
        its own error is what is raised: a restore that fails too is logged and named on that error as
        `restore_failed`, never put in its place."""
        initial = self.config()
        try:
            yield self
        except BaseException as exc:
            try:
                self._restore_config(initial)
            except Exception as restore_exc:  # noqa: BLE001 - the run's own error is the one to raise
                log.warning("OpenLCR: restoring the settings after a failed run failed too: %s", restore_exc)
                with contextlib.suppress(AttributeError):
                    exc.restore_failed = str(restore_exc)  # type: ignore[attr-defined]
            raise
        self._restore_config(initial)

    def screenshot_bmp(self, timeout_s: float = 10.0) -> bytes:
        """Capture the meter screen as a 320x240 RGB565 BMP (`SCREEN?`)."""
        return self._link.read_screen_bmp(timeout_s=timeout_s)

    def export_log(self, timeout_s: float = 10.0) -> list[LcrReading]:
        """Export recorded onboard readings (`LOG?`)."""
        lines = self._link.read_framed_block("LOG?", LOG_BEGIN, LOG_END, timeout_s=timeout_s)
        return parse_log_rows(lines)

    def export_match(self, timeout_s: float = 10.0) -> list[dict[str, Any]]:
        """Export the onboard component matching batch (`MATCH:LIST?`)."""
        lines = self._link.read_framed_block("MATCH:LIST?", MATCH_BEGIN, MATCH_END, timeout_s=timeout_s)
        return parse_match_rows(lines)

    def export_hist(self, span: str | None = None, *, timeout_s: float = 10.0) -> list[dict[str, Any]]:
        """Export trend histogram buckets (`HIST? [span]`)."""
        if span is not None:
            token = span.strip().upper()
            if token not in SUPPORTED_HIST_SPANS:
                raise ValueError(f"unsupported HIST span {span!r}; choose from {SUPPORTED_HIST_SPANS}")
            cmd = f"HIST? {token}"
        else:
            cmd = "HIST?"
        lines = self._link.read_framed_block(cmd, HIST_BEGIN, HIST_END, timeout_s=timeout_s)
        return parse_hist_rows(lines)

    def sweep(
        self,
        freqs: tuple[int, ...] | list[int | str] = SUPPORTED_FREQUENCIES,
        *,
        func: str = "AUTO",
        sec: str = "ESR",
        circuit: str = "SER",
        level: float | str | None = None,
        speed: str = "MED",
        bias: bool | int | str | None = None,
        settle_ms: int = 5000,
        preserve: bool = True,
        name: str = "LCR sweep",
        notes: str = "",
        on_point: Callable[[SweepPoint], None] | None = None,
    ) -> SweepResult:
        """Run an automated multi-frequency LCR sweep."""
        from .workflows import run_sweep

        return run_sweep(
            self,
            freqs=freqs,
            func=func,
            sec=sec,
            circuit=circuit,
            level=level,
            speed=speed,
            bias=bias,
            settle_ms=settle_ms,
            preserve=preserve,
            name=name,
            notes=notes,
            on_point=on_point,
        )

    def batch_session(
        self,
        spec: BatchSpec,
        *,
        name: str = "LCR batch",
        notes: str = "",
        wait_stable_ms: int = 5000,
    ) -> BatchSession:
        """Create a component batch logging session against `spec`."""
        from .workflows import BatchSession

        return BatchSession(
            self,
            spec,
            name=name,
            notes=notes,
            wait_stable_ms=wait_stable_ms,
        )
