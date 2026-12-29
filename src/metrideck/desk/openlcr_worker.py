"""OpenLcrWorker: one FNIRSI LC1020E (OpenLCR) meter on its own QThread."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

from PySide6.QtCore import Q_ARG, QMetaObject, QObject, Qt, QThread, QTimer, Signal, Slot

from ..errors import DsoError, Preempted, ScopeTimeout
from ..instruments.openlcr import OpenLCR
from ..instruments.openlcr.protocol import SUPPORTED_FREQUENCIES
from ..instruments.openlcr.workflows import BatchSession, BatchSpec
from ..instruments.registry import InstrumentConfig
from .worker import is_outage

log = logging.getLogger("metrideck.desk")

POLL_MIN_MS = 250
SLOT_STOPPING = "the MetriDeck service is stopping"


class _Cancelled(Exception):
    """Raised when the worker is shutting down before or during a meter call."""


def batch_params(params: Mapping[str, Any]) -> tuple[BatchSpec, str, str, int, str | None]:
    raw_spec = params.get("spec")
    if isinstance(raw_spec, BatchSpec):
        spec = raw_spec
    elif isinstance(raw_spec, Mapping):
        spec = BatchSpec.from_dict(raw_spec)
    else:
        raw_sec_max = params.get("sec_max")
        raw_sec_min = params.get("sec_min")
        raw_tol_pct = params.get("tol_pct", 10.0)
        raw_tol_low = params.get("tol_low")
        raw_tol_high = params.get("tol_high")
        raw_freq = params.get("freq_hz")
        spec = BatchSpec(
            nominal=float(params.get("nominal", 0.0)),
            unit=str(params.get("unit", "Ohm")),
            param=str(params.get("param", "AUTO")),
            tol_pct=None if raw_tol_pct in (None, "") else float(raw_tol_pct),
            tol_low=None if raw_tol_low in (None, "") else float(raw_tol_low),
            tol_high=None if raw_tol_high in (None, "") else float(raw_tol_high),
            sec_param=None if params.get("sec_param") in (None, "") else str(params["sec_param"]),
            sec_max=None if raw_sec_max in (None, "") else float(raw_sec_max),
            sec_min=None if raw_sec_min in (None, "") else float(raw_sec_min),
            freq_hz=None if raw_freq in (None, "") else int(raw_freq),
        )
    spec.bounds()
    name = str(params.get("name") or "LCR batch")
    notes = str(params.get("notes") or "")
    wait_stable_ms = int(params.get("wait_stable_ms", 5000))
    label = None if params.get("label") is None else str(params["label"])
    return spec, name, notes, wait_stable_ms, label


class OpenLcrWorker(QObject):
    """Owns one `OpenLCR` session on a dedicated `QThread` and exposes queued-safe slots."""

    reading_ready = Signal(object)   # LcrReading
    config_ready = Signal(object)    # LcrConfig
    identity_ready = Signal(object)  # LcrIdentity
    sweep_point = Signal(object)     # SweepPoint
    sweep_finished = Signal(object)  # SweepResult
    batch_row = Signal(object)       # BatchRow
    batch_finished = Signal(object, int)  # BatchResult so far, and the number of the batch (`batch_no` of its params)
    auto_batch_ended = Signal(int)   # the auto-batch run start_auto_batch numbered has stopped
    screen_ready = Signal(bytes)     # BMP bytes
    contact_lost = Signal()          # the last reading is not a present one any more
    busy = Signal(bool)
    failed = Signal(str)
    message = Signal(str)

    def __init__(
        self,
        config: InstrumentConfig,
        *,
        connect_fn: Callable[[], OpenLCR] | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.instrument_id = config.id
        self._connect_fn = connect_fn
        self.qthread: QThread | None = None
        self._poll_timer: QTimer | None = None
        self._polling = False
        self._poll_interval_ms = POLL_MIN_MS
        self._lcr: OpenLCR | None = None
        self._batch_session: BatchSession | None = None
        self._batch_no = 0
        self._state_lock = threading.Lock()
        self._stopping = threading.Event()
        self._cancel = threading.Event()
        self._busy = False
        self._batch_running = False
        self._batch_gen = 0
        self._cleaned = False
        self._outage: str | None = None

    # ---- thread lifecycle -----------------------------------------------------------------

    def start(self) -> OpenLcrWorker:
        if self.qthread is not None:
            return self
        self.qthread = QThread()
        self.qthread.setObjectName(f"openlcr-worker-{self.instrument_id}")
        self.moveToThread(self.qthread)
        self.qthread.started.connect(self._on_started)
        self.qthread.start()
        return self

    @Slot()
    def _on_started(self) -> None:
        if self._poll_timer is None:
            self._poll_timer = QTimer(self)
            self._poll_timer.setSingleShot(True)
            self._poll_timer.timeout.connect(self._poll_tick)

    def shutdown(self, timeout_s: float = 2.0) -> bool:
        """Stop polling/auto-batch, abort any active link, close cleanly on worker thread, and quit."""
        self._stopping.set()
        self._cancel.set()
        with self._state_lock:
            self._batch_running = False
            self._batch_gen += 1
            lcr = self._lcr
        if lcr is not None:
            try:
                lcr.abort()
            except Exception:  # noqa: BLE001 - shutting down anyway
                pass

        t = self.qthread
        if t is None or not t.isRunning():
            self._cleanup()
            return True
        if QThread.currentThread() is t:
            self._cleanup()
            t.quit()
            return True

        QMetaObject.invokeMethod(self, "_finish", Qt.QueuedConnection)
        return bool(t.wait(max(0, int(float(timeout_s) * 1000))))

    @Slot()
    def _finish(self) -> None:
        self._cleanup()
        thread = self.thread()
        if thread is not None:
            thread.quit()

    def _cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        if QThread.currentThread() is self.thread():
            if self._poll_timer is not None:
                self._poll_timer.stop()
        with self._state_lock:
            lcr, self._lcr = self._lcr, None
            self._batch_session = None
            self._batch_running = False
        if lcr is not None:
            try:
                lcr.close()
            except Exception:  # noqa: BLE001 - closing anyway
                pass

    # ---- connection & job runner ----------------------------------------------------------

    def _connect_meter(self) -> OpenLCR:
        if self._connect_fn is not None:
            return self._connect_fn()
        return OpenLCR.connect(
            self.config.id,
            kind="gui",
            share=True,
            name="MetriDeck",
            expect_port=self.config.port,
            cancel=self._cancel,
        )

    def _ensure(self) -> OpenLCR:
        if self._stopping.is_set():
            raise _Cancelled()
        with self._state_lock:
            if self._lcr is not None:
                return self._lcr
        connected = self._connect_meter()
        with self._state_lock:
            if self._stopping.is_set():
                try:
                    connected.close()
                except Exception:  # noqa: BLE001
                    pass
                raise _Cancelled()
            self._lcr = connected
            return connected

    def _drop(self) -> None:
        with self._state_lock:
            lcr, self._lcr = self._lcr, None        # (the batch goes on with the next connection)
        if lcr is not None:
            try:
                lcr.close()
            except Exception:  # noqa: BLE001
                pass
        self._emit(self.contact_lost)

    def _emit(self, signal: Any, *args: object) -> None:
        if self._stopping.is_set():
            return
        signal.emit(*args)

    def _run(self, fn: Callable[[], object], *, busy: bool = True) -> object:
        if self._cleaned or self._stopping.is_set():
            return None
        if busy:
            with self._state_lock:
                self._busy = True
            self._emit(self.busy, True)
        try:
            result = fn()
            self._outage = None
            return result
        except Exception as exc:  # noqa: BLE001 - worker thread must survive any meter/protocol error
            self._failure(exc)
            return None
        finally:
            if busy:
                with self._state_lock:
                    self._busy = False
                self._emit(self.busy, False)

    def _failure(self, exc: Exception) -> None:
        if isinstance(exc, _Cancelled) or self._stopping.is_set():
            return
        if isinstance(exc, Preempted):
            self._drop()
            self._emit(self.failed, str(exc))
            return
        if is_outage(exc) or str(exc).startswith(SLOT_STOPPING):
            self._drop()
            if self._outage is None:
                self._outage = str(exc)
                self._emit(self.failed, str(exc))
            return
        restore = getattr(exc, "restore_failed", None)       # a sweep's settings restore failed as well
        also = f" (and the settings it changed were not all put back: {restore})" if restore else ""
        if isinstance(exc, (DsoError, ValueError, TypeError)):
            self._emit(self.failed, f"{exc}{also}")
            return
        log.exception("OpenLCR worker job failed")
        self._emit(self.failed, f"{type(exc).__name__}: {exc}{also}")

    # ---- public GUI-thread-safe methods ---------------------------------------------------

    @Slot()
    def read_once(self) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "read_once", Qt.QueuedConnection)
            return

        def act() -> None:
            lcr = self._ensure()
            self._emit(self.identity_ready, lcr.identity)
            self._emit(self.reading_ready, lcr.measure())

        self._run(act)

    @Slot()
    def read_config(self) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "read_config", Qt.QueuedConnection)
            return

        def act() -> None:
            lcr = self._ensure()
            self._emit(self.identity_ready, lcr.identity)
            self._emit(self.config_ready, lcr.config())

        self._run(act)

    @Slot(str, "QVariant")
    def apply_setting(self, kind: str, value: object) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(
                self,
                "apply_setting",
                Qt.QueuedConnection,
                Q_ARG(str, str(kind)),
                Q_ARG("QVariant", value),
            )
            return

        def act() -> None:
            lcr = self._ensure()
            setting = kind.strip().lower()
            try:
                if setting == "freq":
                    lcr.set_freq(value)  # type: ignore[arg-type]
                elif setting == "level":
                    lcr.set_level(value)  # type: ignore[arg-type]
                elif setting == "speed":
                    lcr.set_speed(str(value))
                elif setting == "func":
                    lcr.set_func(str(value))
                elif setting == "sec":
                    lcr.set_sec(str(value))
                elif setting == "circuit":
                    lcr.set_circuit(str(value))
                elif setting == "range":
                    lcr.set_range(str(value))
                elif setting == "bias":
                    lcr.set_bias(value)  # type: ignore[arg-type]
                elif setting == "bias_from":
                    cfg = lcr.config()
                    bias_arg: bool | str = "AUTO" if cfg.bias_auto else cfg.bias
                    lcr.set_bias(bias_arg, bias_from=str(value))
                else:
                    raise ValueError(f"unsupported OpenLCR setting {kind!r}")
            except Exception:
                # Re-sync UI controls to the actual meter config when a setting is rejected (e.g. -221).
                try:
                    self._emit(self.config_ready, lcr.config())
                except Exception:  # noqa: BLE001
                    pass
                raise
            self._emit(self.config_ready, lcr.config())

        self._run(act)

    @Slot()
    def auto_all(self) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "auto_all", Qt.QueuedConnection)
            return

        def act() -> None:
            lcr = self._ensure()
            cfg = lcr.auto_all()
            self._emit(self.config_ready, cfg)
            self._emit(self.message, "Reset all OpenLCR settings to AUTO")

        self._run(act)

    @Slot("QVariant")
    def start_sweep(self, params: dict) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(
                self,
                "start_sweep",
                Qt.QueuedConnection,
                Q_ARG("QVariant", dict(params)),
            )
            return

        def act() -> None:
            lcr = self._ensure()
            freqs = list(params.get("freqs", SUPPORTED_FREQUENCIES))
            preserve = bool(params.get("preserve", True))
            with lcr.hold():
                res = lcr.sweep(
                    freqs=freqs,
                    func=str(params.get("func", "AUTO")),
                    sec=str(params.get("sec", "ESR")),
                    circuit=str(params.get("circuit", "SER")),
                    level=params.get("level", None),
                    speed=str(params.get("speed", "MED")),
                    bias=params.get("bias", None),
                    settle_ms=int(params.get("settle_ms", 5000)),
                    preserve=preserve,
                    name=str(params.get("name") or "LCR sweep"),
                    notes=str(params.get("notes") or ""),
                    on_point=lambda pt: self._emit(self.sweep_point, pt),
                )
            self._emit(self.sweep_finished, res)
            if not preserve:
                self._emit(self.config_ready, lcr.config())
            self._emit(self.message, f"Sweep complete ({len(res.points)} points)")

        self._run(act)

    def _get_or_create_batch_session(
        self,
        lcr: OpenLCR,
        spec: BatchSpec,
        name: str,
        notes: str,
        wait_stable_ms: int,
        batch_no: int,
    ) -> BatchSession:
        session = self._batch_session
        if session is None or session.spec != spec or batch_no != self._batch_no:
            session = lcr.batch_session(
                spec,
                name=name,
                notes=notes,
                wait_stable_ms=wait_stable_ms,
            )
            self._batch_session, self._batch_no = session, batch_no
        session.go_on_with(lcr)                 # the connection may be a new one: the parts so far are kept
        return session

    @Slot("QVariant")
    def record_batch_manual(self, params: dict) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(
                self,
                "record_batch_manual",
                Qt.QueuedConnection,
                Q_ARG("QVariant", dict(params)),
            )
            return

        def act() -> None:
            lcr = self._ensure()
            spec, name, notes, wait_stable_ms, label = batch_params(params)
            batch_no = int(params.get("batch_no", 0))
            session = self._get_or_create_batch_session(lcr, spec, name, notes, wait_stable_ms, batch_no)
            row = session.record_manual(label=label)
            self._emit(self.batch_row, row)
            self._emit(self.batch_finished, session.result(), batch_no)

        self._run(act)

    @Slot()
    def reset_batch(self) -> None:
        with self._state_lock:
            self._batch_running = False
            self._batch_gen += 1
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "_do_reset_batch", Qt.QueuedConnection)
            return
        self._do_reset_batch()

    @Slot()
    def _do_reset_batch(self) -> None:
        self._batch_session = None

    @Slot("QVariant")
    def start_auto_batch(self, params: dict) -> int | None:
        """Start an auto batch and return its run number; `auto_batch_ended` carries it when the run stops,
        whether it was stopped or failed. Other jobs' `busy(False)` say nothing about it (review finding 10)."""
        if self._stopping.is_set():
            return None
        if QThread.currentThread() is not self.thread():
            with self._state_lock:
                self._batch_gen += 1
                self._batch_running = True
                gen = self._batch_gen
            QMetaObject.invokeMethod(
                self,
                "_run_auto_batch",
                Qt.QueuedConnection,
                Q_ARG(int, gen),
                Q_ARG("QVariant", dict(params)),
            )
            return gen
        with self._state_lock:
            self._batch_gen += 1
            self._batch_running = True
            gen = self._batch_gen
        self._run_auto_batch(gen, dict(params))
        return gen

    @Slot(int, "QVariant")
    def _run_auto_batch(self, gen: int, params: dict) -> None:
        def act() -> None:
            with self._state_lock:
                active = self._batch_running and gen == self._batch_gen
            if not active or self._stopping.is_set():
                return
            lcr = self._ensure()
            spec, name, notes, wait_stable_ms, label = batch_params(params)
            batch_no = int(params.get("batch_no", 0))
            session = self._get_or_create_batch_session(lcr, spec, name, notes, wait_stable_ms, batch_no)
            while True:
                with self._state_lock:
                    active = self._batch_running and gen == self._batch_gen
                if not active or self._stopping.is_set():
                    break
                try:
                    row = session.wait_next_part(timeout_s=1.0, poll_s=0.05, label=label)
                except ScopeTimeout:
                    continue
                self._emit(self.batch_row, row)
                self._emit(self.batch_finished, session.result(), batch_no)

        try:
            self._run(act)
        finally:
            with self._state_lock:
                if gen == self._batch_gen:
                    self._batch_running = False
            self._emit(self.auto_batch_ended, gen)

    @Slot()
    def stop_auto_batch(self) -> None:
        with self._state_lock:
            self._batch_running = False
            self._batch_gen += 1

    @Slot()
    def capture_screen(self) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "capture_screen", Qt.QueuedConnection)
            return

        def act() -> None:
            lcr = self._ensure()
            bmp = lcr.screenshot_bmp()
            self._emit(self.screen_ready, bmp)

        self._run(act)

    @Slot(float)
    def poll_readings(self, interval_s: float = 0.5) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(
                self,
                "poll_readings",
                Qt.QueuedConnection,
                Q_ARG(float, float(interval_s)),
            )
            return
        if self._poll_timer is None:
            self._on_started()
        assert self._poll_timer is not None
        was_polling = self._polling
        self._poll_interval_ms = max(POLL_MIN_MS, int(float(interval_s) * 1000))
        self._polling = True
        if not was_polling:
            self._poll_timer.stop()
            QTimer.singleShot(0, self._poll_tick)
        elif not self._poll_timer.isActive():
            self._poll_timer.start(self._poll_interval_ms)

    @Slot()
    def stop_polling(self) -> None:
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "stop_polling", Qt.QueuedConnection)
            return
        self._polling = False
        if self._poll_timer is not None:
            self._poll_timer.stop()

    @Slot()
    def _poll_tick(self) -> None:
        if not self._polling or self._stopping.is_set() or self._cleaned:
            return
        try:
            with self._state_lock:
                if self._busy or self._batch_running:
                    return

            def act() -> None:
                lcr = self._ensure()
                self._emit(self.reading_ready, lcr.measure())

            self._run(act, busy=False)
        finally:
            if self._polling and not self._stopping.is_set() and not self._cleaned and self._poll_timer is not None:
                self._poll_timer.start(self._poll_interval_ms)

    @Slot()
    def ask_release(self) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "ask_release", Qt.QueuedConnection)
            return

        def act() -> None:
            ok = self._ensure().ask_release()
            self._emit(
                self.message,
                "Release requested from current OpenLCR holder"
                if ok
                else "Current OpenLCR holder does not listen for release requests",
            )

        self._run(act, busy=False)

    @Slot()
    def override(self) -> None:
        if self._stopping.is_set():
            return
        if QThread.currentThread() is not self.thread():
            QMetaObject.invokeMethod(self, "override", Qt.QueuedConnection)
            return

        def act() -> None:
            revoked = self._ensure().override()
            if revoked is not None:
                who = f"{revoked.get('name', '?')} (PID {revoked.get('pid', '?')})"
                self._emit(self.message, f"Took OpenLCR control from {who}")
            else:
                self._emit(self.message, "OpenLCR override requested")

        self._run(act, busy=False)
