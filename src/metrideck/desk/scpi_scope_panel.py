"""Shared Option B Scope-First Desk panel for SCPI oscilloscopes (Siglent HD, Rigol DHO, Hantek 2xx2 handhelds).

Follows `docs/design-system.md` identically to `CaptureTab`:
- Left full-bleed `WaveformView` canvas (`index 0`, stretch `1`) with top action bar (primary blue
  Capture CTA, Live toggle, Save current frame, Depth, Run/Stop/Single/Auto, Hide controls toggle)
- Right collapsible controls inspector (`index 1`, `SETUP_COLUMN_W = 360px`) with channel-accented
  `QGroupBox` cards (`CH1`..`CH4`) via `setup_form.titled()`, plus `Timebase` and `Trigger` cards
- All SCPI socket/service I/O runs off the GUI thread on `QThreadPool.globalInstance()`, guarded
  by a per-panel lock, with non-blocking `shutdown()` and `@Slot` queued completion delivery.
"""
from __future__ import annotations

import copy
import logging
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QSignalBlocker, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..drivers.loader import REGISTRY
from ..errors import DsoError
from ..instruments.models import get_model
from ..instruments.registry import InstrumentConfig
from ..instruments.scpi_scopes import ScpiScopeBase, scope_class
from ..units import format_eng, parse_eng
from ..waveform import Capture
from .. import colours
from . import setup_form
from .capture_bar import CaptureMeta
from .capture_tab import capture_style, live_style
from ..records.library import Library
from .math_keeper import MathKeeper
from .plot import WaveformView
from ..quantities import parse_typed
from .status import instrument_view

log = logging.getLogger(__name__)

_IN_FLIGHT: set[QRunnable] = set()
_DEPTH_CHOICES: tuple[tuple[str, int | None], ...] = (
    ("Full record", None),
    ("4k (fast)", 4_000),
    ("10k", 10_000),
    ("100k", 100_000),
    ("1M", 1_000_000),
)
_LIVE_INTERVAL_MS = 450         # to the next frame, if this one was not new, as while the scope is stopped
_LIVE_GAP_MS = 5                # the least, for the window; the driver says what its scope needs (`live_pause_s`)
_LIVE_AGAIN_MS = 50             # something else is being done at the scope


class _ScopeTask(QRunnable):
    """Execute one scope SCPI/save operation off the GUI thread."""

    class Reports(QObject):
        done = Signal(object, object, str)

    def __init__(self, token: object, fn: Callable[[], Any]) -> None:
        super().__init__()
        self._token = token
        self._fn = fn
        self.reports = self.Reports()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            res, err = self._fn(), ""
        except Exception as exc:  # noqa: BLE001
            log.warning("SCPI scope operation failed: %s", exc)
            res, err = None, str(exc)
        self.reports.done.emit(self._token, res, err)


class ScpiScopePanel(QWidget):
    """Waveforms workspace panel for any `ScpiScopeBase` oscilloscope."""

    capture_saved = Signal(object)                           # CaptureRecord
    record_changed = Signal(object)                          # CaptureRecord
    controls_changed = Signal()
    message = Signal(str)
    bench_capture_done = Signal(object, object, object)      # (tag, CaptureRecord | None, reason)
    saves_finished = Signal()

    def __init__(
        self,
        config: InstrumentConfig,
        library: Library,
        parent: QWidget | None = None,
        *,
        fake: bool = False,
        driver: ScpiScopeBase | None = None,
        device_math=None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.instrument_id = config.id
        self.library = library
        self.worker = None  # no dedicated QThread; uses QThreadPool + saves_pending()/saves_finished
        self._can_live = True
        self.last_failure: str | None = None
        self._fake = bool(fake)
        self._driver: ScpiScopeBase | None = driver
        self._owns_driver = driver is None
        self._driver_lock = threading.Lock()
        self._dark = True
        self._busy = False
        self._capturing = False
        self._in_flight_count = 0
        self._closed = False
        self._live = False
        self._live_timer = QTimer(self)
        self._live_timer.setSingleShot(True)
        self._live_timer.timeout.connect(self._on_live_tick)
        self._live_reread = True                # something else was done at the scope since the last frame
        self._remote_asked = False              # Live has asked for the remote mode, and it was not ended yet

        self._op_queue: deque[tuple[str, Callable[[], Any], Callable[[Any, str], None]]] = deque()
        self._active_callbacks: dict[object, tuple[str, _ScopeTask, Callable[[Any, str], None]]] = {}

        # Latest capture metadata exposed to BenchView
        self._last_capture: Capture | None = None
        self._last_capture_name: str | None = None
        self._last_capture_settings: dict[str, str] | None = None
        self._last_capture_record: object = None
        self._last_summary = "settings not read"
        self._settings_seen = False
        self._bench_saving: object = None
        self._abandoned_tags: set[object] = set()

        desc = get_model(config.model)
        self._scope = scope_class(config.model)
        self._display_name = desc.display_name if desc is not None else config.model
        self._channel_names: tuple[str, ...] = (
            desc.channels if (desc is not None and desc.channels) else ("CH1", "CH2", "CH3", "CH4")
        )
        self._channel_count = len(self._channel_names)
        self._untested = desc is None or desc.tested_firmware is None
        self._titled: list[tuple[QGroupBox, str]] = []

        # Control widget maps
        self.ch_boxes: dict[int, QCheckBox] = {}
        self.vdiv_edits: dict[int, setup_form.StepCombo] = {}
        self.offset_edits: dict[int, QLineEdit] = {}
        self.coupling_combos: dict[int, QComboBox] = {}
        self.probe_combos: dict[int, QComboBox] = {}
        self._confirmed: dict[QWidget, str | bool | None] = {}     # what a list or tick box goes back to if the scope refuses

        self._build_ui()
        # the math of this scope: kept for it, saved with every capture, and written again to the one shown when edited
        self.math_keeper = MathKeeper(self, config.id, self.view, library, device_math, self._math_failed,
                                      on_rewritten=self._on_math_rewritten)
        self.primary_capture_button = self.capture_button
        self.capture_buttons = {"normal": self.capture_button}
        self.refresh_button = self.read_button
        self.apply_theme(True)

    # ---- BenchView properties --------------------------------------------------------------------
    @property
    def last_capture(self) -> Capture | None:
        return self._last_capture

    @property
    def last_capture_name(self) -> str | None:
        return self._last_capture_name

    @property
    def last_capture_settings(self) -> dict[str, str] | None:
        return self._last_capture_settings

    @property
    def last_capture_math(self) -> list[dict]:
        """The math the bench lane draws: the saved record's own, else this page's setup."""
        rec = self._last_capture_record
        return self.view.math() if rec is None else copy.deepcopy(list(rec.math))

    def _math_failed(self, text: str) -> None:
        self._status_label.setText("Error")
        self._status_label.setToolTip(text)
        self.message.emit(self._named(text))

    def _on_math_rewritten(self, fresh) -> None:
        if self._last_capture_record is not None and self._last_capture_record.npz == fresh.npz:
            self._last_capture_record = fresh
        self.record_changed.emit(fresh)

    # ---- UI construction (Option B: Scope-First Canvas) ------------------------------------------
    def _build_ui(self) -> None:
        # Left canvas pane
        canvas = QWidget()
        canvas_layout = QVBoxLayout(canvas)
        canvas_layout.setContentsMargins(6, 6, 6, 6)
        canvas_layout.setSpacing(6)

        # Action bar
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.capture_button = QPushButton("Capture")
        self.capture_button.setMinimumWidth(96)
        self.capture_button.setCursor(Qt.PointingHandCursor)
        self.capture_button.clicked.connect(self.request_capture)

        self.live_button = QPushButton("Live")
        self.live_button.setCheckable(True)
        self.live_button.setCursor(Qt.PointingHandCursor)
        self.live_button.toggled.connect(self._on_live_toggled)

        self.remote_box = QCheckBox("Remote mode")
        self.remote_box.setToolTip("Live gets up to about 60 captures a second instead of 20.\n"
                                   "The scope does not draw its own traces meanwhile.")
        self.remote_box.setVisible(self._scope.has_remote_mode)

        self.save_frame_button = QPushButton("Save current frame")
        self.save_frame_button.setEnabled(False)
        self.save_frame_button.clicked.connect(self.request_save_current_frame)

        self.depth_combo = setup_form.NoWheelCombo()
        for label, pts in _DEPTH_CHOICES:
            if pts is None or self._scope.max_points is None or pts < self._scope.max_points:
                self.depth_combo.addItem(label, pts)
        self.depth_combo.setToolTip("Points per channel to transfer on Capture")

        self.run_button = QPushButton("Run")
        self.run_button.clicked.connect(lambda: self._send_simple_cmd("Run", lambda d: d.run()))
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(lambda: self._send_simple_cmd("Stop", lambda d: d.stop()))
        self.single_button = QPushButton("Single")
        self.single_button.clicked.connect(lambda: self._send_simple_cmd("Single", lambda d: d.single()))
        self.auto_button = QPushButton("Auto")
        self.auto_button.clicked.connect(lambda: self._send_simple_cmd("Auto", lambda d: d.auto(), reread=True))

        bar.addWidget(self.capture_button)
        bar.addWidget(self.live_button)
        if self._scope.has_remote_mode:
            bar.addWidget(self.remote_box)
        bar.addWidget(self.save_frame_button)
        bar.addWidget(QLabel("Depth"))
        bar.addWidget(self.depth_combo)
        bar.addSpacing(6)
        bar.addWidget(self.run_button)
        bar.addWidget(self.stop_button)
        bar.addWidget(self.single_button)
        bar.addWidget(self.auto_button)
        bar.addStretch(1)

        # Right collapsible controls inspector
        controls_inner = QWidget()
        controls_layout = QVBoxLayout(controls_inner)
        controls_layout.setContentsMargins(6, 6, 6, 6)
        controls_layout.setSpacing(8)

        # Header inside inspector
        insp_hdr = QHBoxLayout()
        self.read_button = QPushButton("Read settings")
        self.read_button.setCursor(Qt.PointingHandCursor)
        self.read_button.clicked.connect(self.request_read_settings)
        self.settings_state = QLabel("Simulated" if self._fake else (self.config.endpoint or "LAN"))
        self.settings_state.setWordWrap(True)
        insp_hdr.addWidget(self.read_button)
        insp_hdr.addWidget(self.settings_state, 1)
        controls_layout.addLayout(insp_hdr)

        if self._untested:
            self._untested_badge = QLabel("Protocol-compatible (not yet hardware-verified)")
            self._untested_badge.setWordWrap(True)
            controls_layout.addWidget(self._untested_badge)
        else:
            self._untested_badge = None

        # Channel cards (CH1..CH2 or CH1..CH4)
        for ch in range(1, self._channel_count + 1):
            box = QGroupBox()
            setup_form.titled(box, f"CH{ch}", f"ch{ch}", self._dark)
            self._titled.append((box, f"ch{ch}"))
            form = QFormLayout(box)
            form.setContentsMargins(8, 8, 8, 8)
            form.setSpacing(5)

            en = QCheckBox("Enabled")
            self._show_tick(en, None)
            en.toggled.connect(lambda checked, c=ch, w=en: self._tick_channel(c, w, checked))
            en.clicked.connect(lambda checked, c=ch, w=en: w.isTristate() and self._tick_channel(c, w, checked))
            form.addRow("", en)
            self.ch_boxes[ch] = en

            vdiv = setup_form.edit(
                form, "V/div", "V", self._scope.vdiv_choices,
                commit=lambda w, c=ch: self._commit_vdiv(c, w),
            )
            vdiv.shown = ""
            self.vdiv_edits[ch] = vdiv

            offs = setup_form.edit(
                form, "Offset", "V",
                commit=lambda w, c=ch: self._commit_offset(c, w),
            )
            offs.shown = ""
            self.offset_edits[ch] = offs

            coup = setup_form.combo(
                form, "Coupling", ("DC", "AC", "GND"),
                pick=lambda w, c=ch: self._apply_channel(c, w, coupling=w.currentText()),
            )
            coup.setCurrentIndex(-1)
            self.coupling_combos[ch] = coup

            probe = setup_form.combo(
                form, "Probe", tuple(f"{times}x" for times in self._scope.probe_choices),
                pick=lambda w, c=ch: self._apply_channel(c, w, probe=float(w.currentText().rstrip("x"))),
            )
            probe.setCurrentIndex(-1)
            self.probe_combos[ch] = probe

            controls_layout.addWidget(box)

        # Timebase card
        tb_box = QGroupBox("Timebase")
        tb_form = QFormLayout(tb_box)
        tb_form.setContentsMargins(8, 8, 8, 8)
        tb_form.setSpacing(5)
        self.timebase_edit = setup_form.edit(
            tb_form, "Scale", "s", self._scope.timebase_choices,
            commit=self._commit_timebase,
        )
        self.timebase_edit.shown = ""
        self.mdepth_combo = setup_form.combo(
            tb_form, "Memory", self._scope.memory_depths,
            pick=lambda w: self._send_simple_cmd(f"Memory {w.currentText()}", lambda d, v=w.currentText(): d.set_memory_depth(v), w),
        )
        self.mdepth_combo.setCurrentIndex(-1)
        controls_layout.addWidget(tb_box)

        # Edge Trigger card
        trig_box = QGroupBox("Trigger")
        trig_form = QFormLayout(trig_box)
        trig_form.setContentsMargins(8, 8, 8, 8)
        trig_form.setSpacing(5)
        self.trig_source = setup_form.combo(
            trig_form, "Source", list(self._channel_names),
            pick=lambda w: self._send_simple_cmd(f"Trigger {w.currentText()}", lambda d, v=w.currentText(): d.set_trigger(source=v), w),
        )
        self.trig_source.setCurrentIndex(-1)
        self.trig_slope = setup_form.combo(
            trig_form, "Slope", ("Rising", "Falling", "Alternate"),
            pick=lambda w: self._send_simple_cmd(f"Slope {w.currentText()}", lambda d, v=w.currentText(): d.set_trigger(slope=v), w),
        )
        self.trig_slope.setCurrentIndex(-1)
        self.trig_level = setup_form.edit(
            trig_form, "Level", "V",
            commit=self._commit_trig_level,
        )
        self.trig_level.shown = ""
        self.trig_mode = setup_form.combo(
            trig_form, "Mode", ("Auto", "Normal", "Single"),
            pick=lambda w: self._send_simple_cmd(f"Mode {w.currentText()}", lambda d, v=w.currentText(): d.set_trigger(mode=v), w),
        )
        self.trig_mode.setCurrentIndex(-1)
        for box in (self.mdepth_combo, self.trig_source, self.trig_slope, self.trig_mode,
                    *self.coupling_combos.values(), *self.probe_combos.values()):
            self._confirmed[box] = box.currentText()
        controls_layout.addWidget(trig_box)
        controls_layout.addStretch(1)

        self._controls_scroll = setup_form.scroll_column(controls_inner, object_name="scpiScopeControls")

        # Main waveform view
        self.view = WaveformView()
        self.view.set_empty_text(f"{self._display_name} — click Capture or Live to acquire waveforms")
        self.meta = CaptureMeta(self._display_name)
        self._status_label = QLabel("Ready")

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.addWidget(self.meta, 1)
        meta_row.addWidget(self._status_label)

        canvas_layout.addLayout(bar)
        canvas_layout.addLayout(meta_row)
        canvas_layout.addWidget(self.view, 1)

        self.splitter = setup_form.split(self._controls_scroll, canvas, controls_on_right=True)
        self.controls_toggle = setup_form.make_controls_toggle(self._controls_scroll, self.splitter)
        bar.addWidget(self.controls_toggle)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.splitter)

    # ---- Driver & thread-safe background queue ---------------------------------------------------
    def _ensure_driver_locked(self) -> ScpiScopeBase:
        if self._closed:
            raise RuntimeError(f"{self._display_name}: panel is closed")
        if self._driver is not None:
            return self._driver
        inst = REGISTRY.open_driver(
            self.config.model,
            self.config.endpoint,
            fake=self._fake,
            options=self.config.options_dict,
            instrument_id=None if self._fake else self.config.id,
        )
        if not isinstance(inst, ScpiScopeBase):
            raise RuntimeError(f"expected ScpiScopeBase for {self.config.model!r}")
        if self._closed:
            try:
                inst.close()
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"{self._display_name}: panel closed during connect")
        self._driver = inst
        return self._driver

    def _close_driver_locked(self) -> None:
        if self._driver is not None and self._owns_driver:
            drv, self._driver = self._driver, None
            try:
                drv.close()
            except Exception:  # noqa: BLE001
                pass

    def _run_with_driver(self, op: Callable[[ScpiScopeBase], Any]) -> Any:
        with self._driver_lock:
            drv = self._ensure_driver_locked()
            try:
                return op(drv)
            except (DsoError, OSError):
                # Drop broken/disconnected transport so the next operation re-discovers or reconnects (M3).
                self._close_driver_locked()
                raise
            finally:
                if self._closed:
                    self._close_driver_locked()

    def _enqueue(
        self,
        kind: str,
        op: Callable[[ScpiScopeBase], Any],
        on_done: Callable[[Any, str], None],
        *,
        needs_driver: bool = True,
    ) -> None:
        if self._closed:
            return
        if kind == "live":
            if self._busy or any(k == "live" for k, _, _ in self._op_queue):
                return
        runner = (lambda: self._run_with_driver(op)) if needs_driver else (lambda: op(None))  # type: ignore[arg-type]
        self._op_queue.append((kind, runner, on_done))
        self._pump_queue()

    def _pump_queue(self) -> None:
        if self._busy or not self._op_queue:            # once closed, only the saves are left in it
            return
        kind, fn, on_done = self._op_queue.popleft()
        self._busy = True
        self._live_reread = self._live_reread or kind not in ("live", "save", "remote")
        self._in_flight_count += 1
        if kind != "live" or self._status_label.text() != self._connected_text():       # or it flickers with each frame
            self._status_label.setText("Working…")
        token = object()
        task = _ScopeTask(token, fn)
        _IN_FLIGHT.add(task)
        self._active_callbacks[token] = (kind, task, on_done)
        task.reports.done.connect(self._on_task_finished, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    @Slot(object, object, str)
    def _on_task_finished(self, token: object, result: Any, error: str) -> None:
        entry = self._active_callbacks.pop(token, None)
        if entry is not None:
            kind, task, on_done = entry
            _IN_FLIGHT.discard(task)
        else:
            kind, on_done = "", None
        self._busy = False
        self._in_flight_count = max(0, self._in_flight_count - 1)

        if self._closed:
            if error and kind in ("capture", "bench", "save"):
                log.warning("%s: %s", self._display_name, error)
                self.message.emit(self._named(error))
            if kind in ("bench", "save") and on_done is not None:
                # Deliver already-saved Capture-all answer even while panel is closing (M4).
                on_done(result, error)
            if self._driver_lock.acquire(blocking=False):
                try:
                    self._close_driver_locked()
                finally:
                    self._driver_lock.release()
            self._pump_queue()
            if self._in_flight_count == 0:
                self.saves_finished.emit()
            return

        if error:
            self.last_failure = error
            self._status_label.setText("Error")
            self._status_label.setToolTip(error)
            self.message.emit(self._named(error))
        else:
            self.last_failure = None
            self._status_label.setToolTip("")
            self._status_label.setText(self._connected_text())

        if on_done is not None:
            on_done(result, error)

        if self._in_flight_count == 0 and not self._op_queue:
            self.saves_finished.emit()
        self._pump_queue()

    def _connected_text(self) -> str:
        return "Simulated" if self._fake else "Connected"

    def _named(self, error: str) -> str:
        """An error with the name of the scope before it. Most drivers have put it there already."""
        return error if error.startswith(self._display_name) else f"{self._display_name}: {error}"

    # ---- Capture, Live & Save --------------------------------------------------------------------
    def _selected_depth(self) -> int | None:
        val = self.depth_combo.currentData()
        return int(val) if isinstance(val, int) and val > 0 else None

    @Slot()
    def request_capture(self) -> None:
        """Capture waveforms, display on canvas, and save to Library."""
        self.stop_live()
        depth = self._selected_depth()
        name, notes = self.meta.take()
        math = self.view.math()
        self._capturing = True
        self.capture_button.setEnabled(False)

        def _do(drv: ScpiScopeBase):
            cap, st = drv.capture_with_settings(depth=depth)
            rec = self.library.save_capture(
                cap,
                name=name,
                notes=notes,
                settings=st,
                math=math,
            )
            return cap, st, rec

        def _done(result: Any, error: str) -> None:
            self._capturing = False
            self.capture_button.setEnabled(True)
            if error or not isinstance(result, tuple):
                return
            cap, st, rec = result
            self._present_capture(cap, st, rec=rec)
            self.meta.advance(rec.name)
            self.capture_saved.emit(rec)
            self.controls_changed.emit()

        self._enqueue("capture", _do, _done)

    @Slot(bool)
    def _on_live_toggled(self, checked: bool) -> None:
        self._live = bool(checked)
        self.live_button.setStyleSheet(live_style(self._dark) if self._live else "")
        if self._live:
            self._on_live_tick()
        else:
            self._live_timer.stop()
            self._end_remote_mode()

    @Slot()
    def _on_live_tick(self) -> None:
        if not self._live or self._closed:
            return
        if self._busy or self._op_queue:
            self._live_timer.start(_LIVE_AGAIN_MS)
            return
        remote = self.remote_box.isChecked()
        reread, self._live_reread = self._live_reread, False
        self._remote_asked = self._remote_asked or remote
        refused: list[str] = []

        def _do(drv: ScpiScopeBase):
            if drv.has_remote_mode and drv.remote_mode != remote:
                try:
                    drv.set_remote_mode(remote)
                except DsoError as exc:                         # Live goes on without it
                    refused.append(str(exc))
            return drv.live_frame(depth=4000, reread=reread)

        def _done(result: Any, error: str) -> None:
            if refused:
                self.remote_box.setChecked(False)
                if not error:
                    self.message.emit(self._named(refused[0]))
            if error or not isinstance(result, tuple):
                # Stop Live immediately on error instead of spamming every tick (M5).
                self.stop_live()
                return
            cap, st = result
            self._present_capture(cap, st, rec=None, live=True)
            self.save_frame_button.setEnabled(True)
            if self._live:
                pause = self._driver.live_pause_s(cap) if cap.fresh and self._driver is not None else None
                self._live_timer.start(_LIVE_INTERVAL_MS if pause is None else max(_LIVE_GAP_MS, round(1000 * pause)))

        self._enqueue("live", _do, _done)

    def _end_remote_mode(self) -> None:
        """The scope draws its traces again. Closing the connection does the same."""
        if self._remote_asked:
            self._remote_asked = False
            self._enqueue("remote", lambda drv: drv.remote_mode and drv.set_remote_mode(False), lambda _res, _err: None)

    @Slot()
    def request_save_current_frame(self) -> None:
        if self._last_capture is None:
            return
        cap = self._last_capture
        st = dict(self._last_capture_settings or {})
        name, notes = self.meta.take()
        math, save = self.view.math(), object()
        self.math_keeper.begin(save, cap)               # an edit from now on waits for the file

        def _save(_drv: Any):
            return self.library.save_capture(cap, name=name, notes=notes, settings=st, math=math)

        def _done(rec: Any, error: str) -> None:
            if error or rec is None:
                self.math_keeper.saved(save, None, cap, False)
                return
            if self._last_capture is cap:                       # else Live has gone on to the next frame
                self._last_capture_record = rec
                self._last_capture_name = rec.name
                self.view.set_capture_info(rec.name, cap, st)
            self.math_keeper.saved(save, rec, cap, False)
            self.meta.advance(rec.name)
            self.capture_saved.emit(rec)
            self.message.emit(f"{self._display_name}: saved frame {rec.name}")

        self._enqueue("save", _save, _done, needs_driver=False)

    def _present_capture(self, cap: Capture, st: dict[str, str], *, rec: object | None, live: bool = False) -> None:
        self._last_capture = cap
        self._last_capture_settings = dict(st)
        self._last_capture_record = rec
        self._last_capture_name = getattr(rec, "name", None) or self._display_name
        self._update_summary(st)
        if not live and not self._change_waits():
            self._show_settings(st, typed_too=False)        # somebody may have turned a knob
        self.view.set_capture_info(None if live else self._last_capture_name, cap, st, live=live)
        self.view.show_capture(cap)
        if rec is None:
            self.math_keeper.show(cap)
        else:                                           # with the math of now, if it was edited meanwhile
            self.math_keeper.saved(None, rec, cap, True)

    def _update_summary(self, st: dict[str, str]) -> None:
        parts: list[str] = []
        tb = st.get(":TIMebase:SCALe")
        if tb:
            try:
                parts.append(f"{format_eng(float(tb), 's')}/div")
            except ValueError:
                pass
        for ch in range(1, self._channel_count + 1):
            if st.get(f":CHANnel{ch}:DISPlay", "").upper() == "ON":
                vd = st.get(f":CHANnel{ch}:SCALe")
                if vd:
                    try:
                        parts.append(f"CH{ch} {format_eng(float(vd), 'V')}/div")
                    except ValueError:
                        pass
        self._last_summary = " · ".join(parts) if parts else self._display_name

    # ---- BenchView Capture All protocol ----------------------------------------------------------
    def request_bench_capture(self, tag: object, group: dict, *, captures_dir: Path | None = None) -> None:
        self.stop_live()                    # as Capture does: the next frame would replace what was captured
        self._bench_saving = tag
        depth, math = self._selected_depth(), self.view.math()

        def _do(drv: ScpiScopeBase):
            cap, st = drv.capture_with_settings(depth=depth)
            rec = self.library.save_capture(
                cap,
                name=self._display_name,
                settings=st,
                group=group,
                captures_dir=captures_dir,
                math=math,
            )
            return cap, st, rec

        def _done(result: Any, error: str) -> None:
            if self._bench_saving == tag:
                self._bench_saving = None
            if tag in self._abandoned_tags:
                self._abandoned_tags.discard(tag)
                return
            if error or not isinstance(result, tuple):
                self.bench_capture_done.emit(tag, None, error or "capture failed")
                return
            cap, st, rec = result
            if not self._closed:
                self._present_capture(cap, st, rec=rec)
            self.capture_saved.emit(rec)
            self.bench_capture_done.emit(tag, rec, None)

        self._enqueue("bench", _do, _done)

    def bench_capture_abandoned(self, tag: object) -> None:
        self._abandoned_tags.add(tag)

    def bench_saving(self) -> object:
        return self._bench_saving

    def bench_summary(self) -> str:
        return self._last_summary

    # ---- Settings read & write -------------------------------------------------------------------
    @Slot()
    def request_read_settings(self) -> None:
        self._enqueue("user", lambda drv: drv.settings(), self._on_settings_read)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        """The controls are empty until the scope is read, so opening the page reads it (again, if that failed)."""
        super().showEvent(event)
        if not self._settings_seen and not self._change_waits():
            self._enqueue("user", lambda drv: drv.settings(), self._on_settings_reread)

    def _change_waits(self) -> bool:
        """What was read before it is made would show the old value again."""
        return any(kind == "user" for kind, _fn, _done in self._op_queue)

    def _on_settings_reread(self, result: Any, error: str) -> None:
        if error or not isinstance(result, dict) or self._change_waits():
            return
        self._update_summary(result)
        self._show_settings(result, typed_too=False)
        self.controls_changed.emit()

    def _on_settings_read(self, result: Any, error: str) -> None:
        if error or not isinstance(result, dict):
            return
        self._update_summary(result)
        self._show_settings(result)
        self.settings_state.setText("Settings synced")
        self.controls_changed.emit()

    def _show_settings(self, result: dict[str, str], *, typed_too: bool = True) -> None:
        """Show the settings of the scope in the controls. `typed_too`: also in a field with something typed that the
        scope does not have."""
        self._settings_seen = self._settings_seen or bool(result)
        def show_read(field: Any, text: str | None) -> None:
            if typed_too or field.text().strip() == field.shown:
                self._show_read(field, text)

        show_read(self.timebase_edit, result.get(":TIMebase:SCALe"))
        if md := result.get(":ACQuire:MDEPth"):
            self._show_choice(self.mdepth_combo, self._listed_depth(md.strip()))
        for ch in range(1, self._channel_count + 1):
            disp = result.get(f":CHANnel{ch}:DISPlay")
            if disp is not None:
                self._show_tick(self.ch_boxes[ch], disp.upper() == "ON")
            show_read(self.vdiv_edits[ch], result.get(f":CHANnel{ch}:SCALe"))
            show_read(self.offset_edits[ch], result.get(f":CHANnel{ch}:OFFSet"))
            if coup := result.get(f":CHANnel{ch}:COUPling"):
                self._show_choice(self.coupling_combos[ch], coup.strip().upper())
            probe = result.get(f":CHANnel{ch}:PROBe")
            if probe:
                try:
                    pval = float(probe)
                    ptxt = f"{int(round(pval))}x" if abs(pval - round(pval)) < 1e-6 else f"{pval:g}x"
                    self._show_choice(self.probe_combos[ch], ptxt)
                except ValueError:
                    pass
        tsrc = result.get(":TRIGger:EDGE:SOURce")
        if tsrc:
            norm_src = tsrc.strip().upper().replace("CHAN", "CH")
            if norm_src.startswith("C") and norm_src[1:].isdigit():
                norm_src = f"CH{norm_src[1:]}"
            self._show_choice(self.trig_source, norm_src)
        tslope = result.get(":TRIGger:EDGE:SLOPe")
        if tslope:
            su = tslope.strip().upper()
            self._show_choice(self.trig_slope, next((name for name, starts in (
                ("Falling", ("FALL", "NEG")), ("Alternate", ("ALT", "RFAL")), ("Rising", ("RIS", "POS")))
                if su.startswith(starts)), su))
        show_read(self.trig_level, result.get(":TRIGger:EDGE:LEVel"))
        tmode = result.get(":TRIGger:MODE")
        if tmode:
            mu = tmode.strip().upper()
            self._show_choice(self.trig_mode, "Normal" if mu.startswith("NORM") else
                              "Single" if mu.startswith("SING") else "Auto" if mu.startswith("AUTO") else mu)

    @staticmethod
    def _show(field: Any, value: float) -> None:
        """Put a value of the scope into a field. Leaving the field unchanged then sends nothing."""
        field.setText(setup_form.show(value, field.unit))
        field.shown = field.text().strip()

    def _show_read(self, field: Any, text: str | None) -> None:
        try:
            value = float(text)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return
        self._show(field, value)

    def _show_tick(self, box: QCheckBox, on: bool | None) -> None:
        """None: not read from the scope yet, shown as neither on nor off."""
        self._confirmed[box] = on
        with QSignalBlocker(box):
            if on is None:
                box.setCheckState(Qt.PartiallyChecked)
            else:
                box.setTristate(False)
                box.setChecked(on)

    def _tick_channel(self, ch: int, box: QCheckBox, on: bool) -> None:
        box.setTristate(False)
        self._apply_channel(ch, box, enabled=on)

    def _show_choice(self, box: QComboBox, text: str) -> None:
        """Show what the scope is set to, also if it is not one of the choices: another one would be untrue."""
        self._confirmed[box] = text
        with QSignalBlocker(box):
            if text and box.findText(text) < 0:
                box.addItem(text)
            box.setCurrentIndex(box.findText(text))

    def _listed_depth(self, text: str) -> str:
        """The scope's words for the memory depth ("1.0E+4", "10K") as the choice that means the same."""
        def points(t: str) -> float | None:
            try:
                return parse_eng(t.lower().removesuffix("pts").replace("m", "M"))
            except ValueError:
                return None

        want = points(text)
        return next((t for i in range(self.mdepth_combo.count())
                     if (t := self.mdepth_combo.itemText(i)) == text or want is not None and points(t) == want), text)

    def _send_simple_cmd(self, label: str, fn: Callable[[ScpiScopeBase], Any], field: Any = None, *,
                         reread: bool = False) -> None:
        """`field`: the control that asks for it. `reread`: the scope changes other settings along with this one."""
        choice = (field.isChecked() if isinstance(field, QCheckBox) else field.currentText()
                  if field in self._confirmed else None) if field is not None else None

        def _done(_res: Any, err: str) -> None:
            if not err:
                if choice is not None:
                    self._confirmed[field] = choice
                self.controls_changed.emit()
                if reread and not self._change_waits():
                    self._enqueue("user", lambda drv: drv.settings(), self._on_settings_reread)
            elif choice is None:
                if field is not None:
                    field.shown = ""                            # the same text can be sent again
            elif isinstance(field, QCheckBox):
                if field.isChecked() == choice:                 # else something else has been chosen meanwhile
                    self._show_tick(field, self._confirmed.get(field))
            elif field.currentText() == choice:
                self._show_choice(field, str(self._confirmed[field]))

        self._enqueue("user", fn, _done)

    def _apply_channel(self, ch: int, field: Any = None, **kwargs: Any) -> None:
        # with the probe goes V/div, with V/div the offset, and with a channel perhaps the trigger source
        self._send_simple_cmd(f"CH{ch}", lambda drv: drv.set_channel(ch, **kwargs), field,
                              reread=bool(kwargs.keys() & {"enabled", "probe", "vdiv"}))

    def _typed(self, field: Any, what: str) -> float | None:
        """The value of a field that was changed; None: unchanged (the focus only moved on), or not a value."""
        text = field.text().strip()
        if not text or text == field.shown:
            return None
        try:
            value = parse_typed(text, field.unit)
        except ValueError as exc:
            self.message.emit(f"{what}: {exc}")
            return None
        field.shown = text
        return value

    def _commit_vdiv(self, ch: int, widget: setup_form.StepCombo) -> None:
        if (val := self._typed(widget, f"CH{ch} V/div")) is not None:
            self._apply_channel(ch, widget, vdiv=val)

    def _commit_offset(self, ch: int, widget: QLineEdit) -> None:
        if (val := self._typed(widget, f"CH{ch} Offset")) is not None:
            self._apply_channel(ch, widget, offset=val)

    def _commit_timebase(self, widget: setup_form.StepCombo) -> None:
        if (val := self._typed(widget, "Timebase")) is not None:
            self._send_simple_cmd("Timebase", lambda drv: drv.set_timebase(val), widget)

    def _commit_trig_level(self, widget: QLineEdit) -> None:
        if (val := self._typed(widget, "Trigger level")) is not None:
            self._send_simple_cmd("Trigger level", lambda drv: drv.set_trigger(level=val), widget)

    # ---- another program holds the scope ---------------------------------------------------------
    def ask_release(self) -> None:
        def _done(delivered: Any, error: str) -> None:
            if not error:
                self.message.emit(f"Asked for {self._display_name} to be released" if delivered else
                                  f"The program that uses {self._display_name} doesn't respond to release requests: "
                                  "use Override to take it")

        self._ask_service("release", lambda link: link.ask_release(), _done)

    def override(self) -> None:
        self._ask_service("override", lambda link: link.override(), lambda _res, _err: None)

    def _ask_service(self, what: str, ask: Callable[[Any], Any], on_done: Callable[[Any, str], None]) -> None:
        """On a connection of its own and at once: this panel's own may be waiting for that very program."""
        from ..service import launch
        from ..service.client import RemoteScpiTransport

        ident = self.instrument_id

        def _do() -> Any:
            found = launch.service_entry(ident)
            if found is None:
                raise RuntimeError("the MetriDeck service does not have this instrument any more")
            link = RemoteScpiTransport.connect(found[0], ident, kind="gui")
            try:
                return ask(link)
            finally:
                link.close()

        def _finished(_token: object, result: Any, error: str) -> None:
            _IN_FLIGHT.discard(task)
            if self._closed:
                return
            if error:
                self.message.emit(f"{self._display_name}: {what}: {error}")
            on_done(result, error)

        task = _ScopeTask(object(), _do)
        _IN_FLIGHT.add(task)
        task.reports.done.connect(_finished, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    # ---- Lifecycle & theme -----------------------------------------------------------------------
    def stop_live(self) -> None:
        self._live_timer.stop()
        if self._live:
            self._live = False
            self.live_button.blockSignals(True)
            self.live_button.setChecked(False)
            self.live_button.blockSignals(False)
            self.live_button.setStyleSheet("")
        self._end_remote_mode()

    def capture_in_progress(self) -> bool:
        return self._capturing or self._bench_saving is not None

    def saves_pending(self) -> bool:
        return self._in_flight_count > 0

    def set_status(self, public: dict | None, me_pid: int) -> None:
        if public is None:
            return
        sv = instrument_view(public, me_pid)
        if not self._busy and self.last_failure is None:
            self._status_label.setText(sv.text or "Ready")

    def shutdown(self) -> bool:
        """False: something is still being read or saved. A frame that was to be saved is, before this is True."""
        self.stop_live()
        self._closed = True
        self._op_queue = deque(op for op in self._op_queue if op[0] == "save")
        self._pump_queue()
        if self._driver_lock.acquire(blocking=False):
            try:
                self._close_driver_locked()
            finally:
                self._driver_lock.release()
        return self._in_flight_count == 0

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.capture_button.setStyleSheet(capture_style(dark))
        self.live_button.setStyleSheet(live_style(dark) if self._live else "")
        self.view.apply_theme(dark)
        self._status_label.setStyleSheet(colours.style("muted", dark))
        self.settings_state.setStyleSheet(colours.style("muted", dark))
        if self._untested_badge is not None:
            warn_fg = colours.trace("amber", dark)
            warn_bg = "#3c311e" if dark else "#fef4e0"
            self._untested_badge.setStyleSheet(
                f"background: {warn_bg}; color: {warn_fg}; border-radius: 4px; padding: 3px 6px; font-size: 8.5pt;"
            )
        for box, key in self._titled:
            setup_form.titled(box, box.title(), key, dark)
