"""Configurable live watch deck for the Meters workspace.

Provides `SparklineWidget`, `MeterTileConfig`, `MeterReadoutTile`, and `MeterWatchDeck`
along with preset layouts (`overview`, `all_channels`, `compact`, `custom`) and
per-model reading definitions for Fluke ScopeMeters and OpenLCR bridges.
"""
from __future__ import annotations

import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..instruments.fluke.profiles import PROFILES
from ..instruments.models import MODELS
from ..instruments.registry import InstrumentConfig
from ..units import format_eng
from . import colours
from .status import instrument_view

PRESETS: tuple[tuple[str, str], ...] = (
    ("overview", "All Meters (Overview)"),
    ("all_channels", "All Channels (Expanded)"),
    ("compact", "Compact Bench"),
    ("custom", "Custom"),
)

_PRESET_KEYS = frozenset(k for k, _ in PRESETS)

_SI_BASE_UNITS: dict[str, str] = {
    "F": "F",
    "H": "H",
    "Ohm": "Ω",
    "Ω": "Ω",
    "V": "V",
    "A": "A",
    "Hz": "Hz",
}

_FLUKE_120_READINGS: list[tuple[str, str]] = [
    ("A.main", "CH A (main)"),
    ("A.sub", "CH A (sub)"),
    ("B.main", "CH B (main)"),
    ("B.sub", "CH B (sub)"),
]

_OPENLCR_READINGS: list[tuple[str, str]] = [
    ("primary", "Primary (Z/C/L/R)"),
    ("secondary", "Secondary (ESR/D/Q/θ)"),
    ("z", "Impedance |Z|"),
    ("theta", "Phase θ"),
]

_SHORT_TITLES: dict[str, str] = {
    "A.main": "CH A",
    "A.sub": "CH A (sub)",
    "B.main": "CH B",
    "B.sub": "CH B (sub)",
    "primary": "Primary",
    "secondary": "Secondary",
    "z": "|Z|",
    "theta": "θ",
}

DECK_MAX_HEIGHT = 270
_MISSING = "–"


def _is_meter_model(model: str) -> bool:
    return model in PROFILES or model == "openlcr"


def format_reading_value(value: float | None, unit: str | None = None, *, digits: int = 4) -> str:
    """Format a scalar meter reading cleanly with its native unit or SI prefix."""
    if value is None:
        return _MISSING
    try:
        num = float(value)
    except (TypeError, ValueError):
        return _MISSING
    if not math.isfinite(num):
        return _MISSING
    raw_unit = (unit or "").strip()
    if raw_unit in _SI_BASE_UNITS:
        si_unit = _SI_BASE_UNITS[raw_unit]
        text = format_eng(num, si_unit, digits)
        val_part, sep, unit_part = text.partition(" ")
        if sep and unit_part.startswith("u") and unit_part[1:] == si_unit:
            return f"{val_part} µ{si_unit}"
        return text
    if raw_unit:
        return f"{num:.{digits}g} {raw_unit}"
    return f"{num:.{digits}g}"


def _format_freq_badge(freq_hz: int | float) -> str:
    try:
        hz = float(freq_hz)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(hz) or hz <= 0:
        return ""
    return format_eng(hz, "Hz", 4)


@dataclass(frozen=True)
class MeterTileConfig:
    """Persistent specification for one live watch tile in the deck."""

    instrument: str
    reading: str
    label: str | None = None

    def to_dict(self) -> dict[str, str]:
        data: dict[str, str] = {"instrument": self.instrument, "reading": self.reading}
        if self.label is not None:
            data["label"] = self.label
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MeterTileConfig:
        instrument = str(data.get("instrument") or "").strip()
        reading = str(data.get("reading") or "").strip()
        if not instrument or not reading:
            raise ValueError(f"invalid MeterTileConfig payload: {data!r}")
        raw_label = data.get("label")
        label = str(raw_label) if raw_label is not None and str(raw_label) != "" else None
        return cls(instrument=instrument, reading=reading, label=label)


def available_readings_for(config: InstrumentConfig) -> list[tuple[str, str]]:
    """Return `(reading_key, human_label)` choices for a configured meter."""
    desc = MODELS.get(config.model)
    if desc is None or not _is_meter_model(config.model):
        return []
    if config.model == "openlcr":
        return list(_OPENLCR_READINGS)
    if "A.main" in desc.readings:
        return list(_FLUKE_120_READINGS)
    if "R1" in desc.readings:
        return [(slot, f"Display {slot}") for slot in desc.readings]
    return [(reading, reading) for reading in desc.readings]


def default_tiles_for(configs: list[InstrumentConfig], preset: str) -> list[MeterTileConfig]:
    """Build default tile configurations for `configs` under `preset`."""
    tiles: list[MeterTileConfig] = []
    expanded = preset == "all_channels"
    for config in configs:
        desc = MODELS.get(config.model)
        if desc is None or not _is_meter_model(config.model):
            continue
        if config.model == "openlcr":
            keys = ("primary", "secondary") if expanded else ("primary",)
        elif "A.main" in desc.readings:
            keys = ("A.main", "B.main") if expanded else ("A.main",)
        elif "R1" in desc.readings:
            keys = desc.readings if expanded else ("R1",)
        else:
            keys = desc.readings[:2] if expanded else desc.readings[:1]
        for key in keys:
            tiles.append(MeterTileConfig(instrument=config.id, reading=key))
    return tiles


def _tile_title(tile_cfg: MeterTileConfig, configs: Mapping[str, InstrumentConfig]) -> str:
    if tile_cfg.label:
        return tile_cfg.label
    config = configs.get(tile_cfg.instrument)
    if config is not None and config.model in MODELS:
        meter_name = MODELS[config.model].display_name
    else:
        meter_name = tile_cfg.instrument
    short = _SHORT_TITLES.get(tile_cfg.reading, tile_cfg.reading)
    return f"{meter_name} · {short}"


class SparklineWidget(QWidget):
    """Lightweight QPainter rolling sparkline strip with min/avg/max tracking."""

    def __init__(
        self,
        max_samples: int = 60,
        *,
        accent_key: str = "ch2",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._max_samples = max(2, int(max_samples))
        self._accent_key = accent_key
        self._dark = True
        self._samples: deque[float | None] = deque(maxlen=self._max_samples)
        self.min_val: float | None = None
        self.avg_val: float | None = None
        self.max_val: float | None = None
        self.setMinimumHeight(34)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def sizeHint(self) -> QSize:
        return QSize(140, 38)

    def samples(self) -> list[float | None]:
        return list(self._samples)

    def push(self, value: float | None) -> None:
        val: float | None
        if value is None:
            val = None
        else:
            try:
                f = float(value)
            except (TypeError, ValueError):
                f = float("nan")
            val = f if math.isfinite(f) else None
        self._samples.append(val)
        self._recompute_stats()
        self.update()

    def clear(self) -> None:
        self._samples.clear()
        self.min_val = None
        self.avg_val = None
        self.max_val = None
        self.update()

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.update()

    def _recompute_stats(self) -> None:
        finite = [v for v in self._samples if v is not None]
        if not finite:
            self.min_val = None
            self.avg_val = None
            self.max_val = None
            return
        self.min_val = min(finite)
        self.max_val = max(finite)
        self.avg_val = sum(finite) / len(finite)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(2.0, 2.0, -2.0, -2.0)
        if rect.width() <= 2 or rect.height() <= 2:
            painter.end()
            return

        bg = QColor("#222226" if self._dark else "#f6f6f8")
        border = QColor("#3c3c42" if self._dark else "#d6d6dc")
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(rect, 3.0, 3.0)

        plot = rect.adjusted(3.0, 3.0, -3.0, -3.0)
        ref_color = QColor(colours.muted(self._dark))
        ref_color.setAlpha(130)
        ref_pen = QPen(ref_color, 1.0, Qt.PenStyle.DashLine)
        painter.setPen(ref_pen)
        painter.drawLine(QPointF(plot.left(), plot.top()), QPointF(plot.right(), plot.top()))
        painter.drawLine(QPointF(plot.left(), plot.bottom()), QPointF(plot.right(), plot.bottom()))

        if self.min_val is None or self.max_val is None or not self._samples:
            painter.end()
            return

        span = self.max_val - self.min_val
        n = len(self._samples)
        accent = QColor(colours.trace(self._accent_key, self._dark))
        pen = QPen(accent, 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)

        def y_for(val: float) -> float:
            if span <= 0.0:
                return plot.center().y()
            frac = (val - self.min_val) / span
            return plot.bottom() - frac * plot.height()

        if n == 1:
            only = self._samples[0]
            if only is not None:
                painter.setBrush(accent)
                painter.drawEllipse(QPointF(plot.center().x(), y_for(only)), 2.2, 2.2)
            painter.end()
            return

        path = QPainterPath()
        drawing = False
        for idx, val in enumerate(self._samples):
            if val is None:
                drawing = False
                continue
            x = plot.left() + (idx / (n - 1)) * plot.width()
            y = y_for(val)
            pt = QPointF(x, y)
            if not drawing:
                path.moveTo(pt)
                drawing = True
            else:
                path.lineTo(pt)
        painter.drawPath(path)
        painter.end()


DEFAULT_ROW_HEIGHT = 162
COMPACT_ROW_HEIGHT = 92
MIN_ROW_HEIGHT = 72
MAX_ROW_HEIGHT = 440


def _reset_icon(dark: bool) -> QIcon:
    """Crisp circular reset arrow drawn with QPainter so it never depends on platform Unicode fonts."""
    pm = QPixmap(14, 14)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    pen = QPen(QColor("#d4d4dc" if dark else "#303038"), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    p.drawArc(QRectF(2.5, 2.5, 9.0, 9.0), 40 * 16, 285 * 16)
    # Small arrowhead at top-right of the arc
    p.drawLine(QPointF(9.8, 2.2), QPointF(10.6, 5.1))
    p.drawLine(QPointF(7.6, 4.7), QPointF(10.6, 5.1))
    p.end()
    return QIcon(pm)


class _RowResizeGrip(QWidget):
    """Subtle bottom-edge vertical drag handle for adjusting a watch-deck row's height."""

    delta_moved = Signal(int)
    drag_finished = Signal()
    reset_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._dark = True
        self._dragging = False
        self._last_y = 0
        self.setFixedHeight(7)
        self.setCursor(Qt.SizeVerCursor)
        self.setToolTip("Drag vertically to resize this row (double-click to reset height)")

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        col = QColor("#666670" if self._dark else "#a8aab4")
        col.setAlpha(180 if self._dragging else 120)
        painter.setPen(QPen(col, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(QPointF(cx - 14.0, cy), QPointF(cx + 14.0, cy))
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._last_y = int(event.globalPosition().y())
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._dragging:
            y = int(event.globalPosition().y())
            dy = y - self._last_y
            if dy:
                self._last_y = y
                self.delta_moved.emit(dy)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if self._dragging and event.button() == Qt.LeftButton:
            self._dragging = False
            self.update()
            self.drag_finished.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self._dragging = False
            self.reset_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class MeterReadoutTile(QFrame):
    """High-visibility live readout card for one meter channel or reading slot."""

    activated = Signal(str)
    remove_requested = Signal(object)
    move_requested = Signal(object, int)
    row_resize_delta = Signal(object, int)
    row_resize_finished = Signal()
    row_resize_reset = Signal(object)

    def __init__(
        self,
        config: MeterTileConfig,
        title: str,
        *,
        dark: bool = True,
        compact: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._title = title
        self._dark = bool(dark)
        self._compact = bool(compact)
        self._active = False
        self._status_color = "green"
        self._last_value: float | None = None
        self._last_unit: str | None = None
        self._badge = ""
        self._secondary = ""

        self.setFrameShape(QFrame.StyledPanel)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self.status_dot = QLabel()
        self.status_dot.setFixedSize(10, 10)
        self.title_label = QLabel(title)
        self.title_label.setTextFormat(Qt.PlainText)
        self.title_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        self.badge_label = QLabel()
        self.badge_label.setTextFormat(Qt.PlainText)
        self.badge_label.hide()

        self.reset_button = self._header_button("", "Reset min / avg / max for this tile")
        self.reset_button.setIcon(_reset_icon(self._dark))
        self.reset_button.setIconSize(QSize(13, 13))
        self.move_left_button = self._header_button("←", "Move tile left")
        self.move_right_button = self._header_button("→", "Move tile right")
        self.remove_button = self._header_button("×", "Remove tile")
        self.reset_button.clicked.connect(self.reset_stats)
        self.move_left_button.clicked.connect(lambda: self.move_requested.emit(self.config, -1))
        self.move_right_button.clicked.connect(lambda: self.move_requested.emit(self.config, +1))
        self.remove_button.clicked.connect(lambda: self.remove_requested.emit(self.config))

        self.value_label = QLabel(_MISSING)
        self.value_label.setTextFormat(Qt.PlainText)
        self.value_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self.secondary_label = QLabel()
        self.secondary_label.setTextFormat(Qt.PlainText)
        self.secondary_label.hide()

        self.stats_label = QLabel(f"min {_MISSING} · avg {_MISSING} · max {_MISSING}")
        self.stats_label.setTextFormat(Qt.PlainText)

        self.sparkline = SparklineWidget(parent=self)
        self.resize_grip = _RowResizeGrip(self)
        self.resize_grip.delta_moved.connect(lambda dy: self.row_resize_delta.emit(self.config, dy))
        self.resize_grip.drag_finished.connect(self.row_resize_finished)
        self.resize_grip.reset_requested.connect(lambda: self.row_resize_reset.emit(self.config))

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(5)
        header.addWidget(self.status_dot)
        header.addWidget(self.title_label, 1)
        header.addWidget(self.badge_label)
        header.addWidget(self.reset_button)
        header.addWidget(self.move_left_button)
        header.addWidget(self.move_right_button)
        header.addWidget(self.remove_button)

        body = QVBoxLayout(self)
        body.setSpacing(3)
        self._body_layout = body
        body.addLayout(header)
        body.addWidget(self.value_label)
        body.addWidget(self.secondary_label)
        body.addWidget(self.stats_label)
        body.addWidget(self.sparkline, 1)
        body.addWidget(self.resize_grip)

        self._apply_compact_layout()
        self.apply_theme(self._dark)

    @staticmethod
    def _header_button(text: str, tooltip: str) -> QToolButton:
        btn = QToolButton()
        btn.setText(text)
        btn.setToolTip(tooltip)
        btn.setAutoRaise(True)
        btn.setFixedSize(20, 20)
        btn.setCursor(Qt.ArrowCursor)
        return btn

    def set_title(self, title: str) -> None:
        self._title = title
        self.title_label.setText(title)

    def update_reading(
        self,
        value: float | None,
        *,
        unit: str | None = None,
        badge: str | None = None,
        secondary: str | None = None,
    ) -> None:
        self._last_value = value
        self._last_unit = unit
        self.value_label.setText(format_reading_value(value, unit))
        self.sparkline.push(value)
        self._refresh_stats_text(unit)

        if badge is not None:
            self._badge = badge.strip()
        self.badge_label.setText(self._badge)
        self.badge_label.setVisible(bool(self._badge))

        if secondary is not None:
            self._secondary = secondary.strip()
        self.secondary_label.setText(self._secondary)
        self.secondary_label.setVisible(bool(self._secondary))

    def _refresh_stats_text(self, unit: str | None) -> None:
        mn = format_reading_value(self.sparkline.min_val, unit)
        av = format_reading_value(self.sparkline.avg_val, unit)
        mx = format_reading_value(self.sparkline.max_val, unit)
        self.stats_label.setText(f"min {mn} · avg {av} · max {mx}")

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self._paint_styles()

    def set_status_color(self, color: str, tooltip: str = "") -> None:
        self._status_color = color
        if tooltip:
            self.status_dot.setToolTip(tooltip)
        self._paint_dot()

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self._apply_compact_layout()

    def reset_stats(self) -> None:
        self.sparkline.clear()
        self._refresh_stats_text(self._last_unit)

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.sparkline.apply_theme(self._dark)
        self.resize_grip.apply_theme(self._dark)
        self.reset_button.setIcon(_reset_icon(self._dark))
        self._paint_dot()
        self._paint_styles()

    def _apply_compact_layout(self) -> None:
        self.sparkline.setVisible(not self._compact)
        self.setMinimumHeight(MIN_ROW_HEIGHT if self._compact else 112)
        margins = (6, 4, 6, 2) if self._compact else (8, 6, 8, 2)
        self._body_layout.setContentsMargins(*margins)
        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        mono.setBold(True)
        mono.setPointSize(15 if self._compact else 18)
        self.value_label.setFont(mono)
        title_font = QFont(self.title_label.font())
        title_font.setBold(True)
        self.title_label.setFont(title_font)

    def _paint_dot(self) -> None:
        hex_col = colours.trace(self._status_color, self._dark)
        self.status_dot.setStyleSheet(f"background: {hex_col}; border-radius: 5px;")

    def _paint_styles(self) -> None:
        bg = "#26262a" if self._dark else "#ffffff"
        fg = "#f0f0f0" if self._dark else "#18181b"
        muted = colours.muted(self._dark)
        if self._active:
            border_col = colours.CAPTURE_FILL
            border_px = 2
        else:
            border_col = "#3e3e44" if self._dark else "#d0d0d8"
            border_px = 1
        badge_bg = "#35353c" if self._dark else "#e6e8ee"
        badge_fg = "#d8dce6" if self._dark else "#2b303a"

        self.setStyleSheet(
            f"MeterReadoutTile {{ background: {bg}; border: {border_px}px solid {border_col}; "
            f"border-radius: 6px; }}"
        )
        self.title_label.setStyleSheet(f"color: {fg}; background: transparent; border: none;")
        self.value_label.setStyleSheet(f"color: {fg}; background: transparent; border: none;")
        self.secondary_label.setStyleSheet(f"color: {muted}; background: transparent; border: none;")
        self.stats_label.setStyleSheet(f"color: {muted}; font-size: 11px; background: transparent; border: none;")
        self.badge_label.setStyleSheet(
            f"background: {badge_bg}; color: {badge_fg}; border-radius: 3px; "
            f"padding: 1px 5px; font-size: 11px;"
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self.activated.emit(self.config.instrument)
        super().mousePressEvent(event)


class MeterWatchDeck(QWidget):
    """Top watch deck of configurable readout tiles with presets, column selector, and persistence."""

    instrument_selected = Signal(str)
    live_all_toggled = Signal(bool)
    add_meter_requested = Signal()
    capture_all_requested = Signal()
    collapsed_changed = Signal(bool)
    layout_changed = Signal(dict)

    def __init__(
        self,
        configs: list[InstrumentConfig] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._configs_list: list[InstrumentConfig] = []
        self._configs: dict[str, InstrumentConfig] = {}
        self._tiles: list[MeterTileConfig] = []
        self._tile_widgets: list[MeterReadoutTile] = []
        self._preset = "overview"
        self._columns: str | int = "auto"
        self._collapsed = False
        self._saved_height: int | None = None
        self._row_heights: dict[int, int] = {}
        self._dark = True
        self._active_instrument: str | None = None
        self._status: dict | None = None
        self._me_pid = 0
        self._last_auto_cols = 0

        self.preset_combo = QComboBox()
        self.preset_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.preset_combo.setMinimumContentsLength(22)
        for key, label in PRESETS:
            self.preset_combo.addItem(label, key)

        self.columns_combo = QComboBox()
        self.columns_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.columns_combo.setMinimumContentsLength(9)
        self.columns_combo.addItem("Auto", "auto")
        self.columns_combo.addItem("1 per row", 1)
        self.columns_combo.addItem("2 per row", 2)
        self.columns_combo.addItem("3 per row", 3)
        self.columns_combo.addItem("4 per row", 4)

        self._add_tile_menu = QMenu(self)
        self._add_tile_menu.aboutToShow.connect(self._rebuild_add_tile_menu)
        self.add_tile_button = QPushButton("+ Add tile")
        self.add_tile_button.setMenu(self._add_tile_menu)

        self.reset_stats_button = QPushButton("Reset stats")
        self.reset_stats_button.setToolTip("Reset min / avg / max and sparkline history for all watch-deck tiles")

        self.live_all_button = QPushButton("Live All")
        self.live_all_button.setCheckable(True)

        self.add_meter_button = QPushButton("+ Add meter")
        self.capture_all_button = QPushButton("Capture all")

        self.collapse_button = QPushButton("Hide deck")
        self.collapse_button.setCheckable(True)

        toolbar_widget = QWidget()
        toolbar_widget.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._toolbar_widget = toolbar_widget
        toolbar = QHBoxLayout(toolbar_widget)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(6)
        toolbar.addWidget(QLabel("Deck:"))
        toolbar.addWidget(self.preset_combo)
        toolbar.addWidget(self.columns_combo)
        toolbar.addWidget(self.add_tile_button)
        toolbar.addStretch(1)
        toolbar.addWidget(self.reset_stats_button)
        toolbar.addWidget(self.live_all_button)
        toolbar.addWidget(self.add_meter_button)
        toolbar.addWidget(self.capture_all_button)
        toolbar.addWidget(self.collapse_button)

        self._grid_container = QWidget()
        self._grid_outer = QVBoxLayout(self._grid_container)
        self._grid_outer.setContentsMargins(0, 0, 0, 0)
        self._grid_outer.setSpacing(0)
        self._grid = QGridLayout()
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(8)
        self._grid_outer.addLayout(self._grid)
        self._grid_outer.addStretch(1)

        self._grid_scroll = QScrollArea()
        self._grid_scroll.setWidgetResizable(True)
        self._grid_scroll.setFrameShape(QFrame.NoFrame)
        self._grid_scroll.setWidget(self._grid_container)

        self._empty_label = QLabel("No watch tiles configured.")
        self._empty_label.setAlignment(Qt.AlignCenter)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)
        root.addWidget(toolbar_widget)
        root.addWidget(self._grid_scroll, 1)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self._grid_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self.preset_combo.currentIndexChanged.connect(self._on_preset_combo)
        self.columns_combo.currentIndexChanged.connect(self._on_columns_combo)
        self.reset_stats_button.clicked.connect(self.reset_all_stats)
        self.live_all_button.toggled.connect(self.live_all_toggled)
        self.add_meter_button.clicked.connect(self.add_meter_requested)
        self.capture_all_button.clicked.connect(self.capture_all_requested)
        self.collapse_button.toggled.connect(self.set_collapsed)

        if configs is not None:
            self.set_instruments(configs)
        else:
            self._rebuild_add_tile_menu()
            self._sync_toolbar_controls()
            self._rebuild_tiles()

    # ---- state queries ---------------------------------------------------------------------------
    def tiles(self) -> list[MeterTileConfig]:
        return list(self._tiles)

    def tile_widgets(self) -> list[MeterReadoutTile]:
        return list(self._tile_widgets)

    def preset(self) -> str:
        return self._preset

    def columns(self) -> str | int:
        return self._columns

    def is_collapsed(self) -> bool:
        return self._collapsed

    def toolbar_height(self) -> int:
        return max(self._toolbar_widget.sizeHint().height(), 28)

    def saved_height(self) -> int | None:
        return self._saved_height

    def set_saved_height(self, height: int | None, *, emit: bool = False) -> None:
        val = int(height) if height is not None and int(height) >= 60 else None
        if val == self._saved_height:
            return
        self._saved_height = val
        if emit:
            self.layout_changed.emit(self.export_state())

    def default_row_height(self) -> int:
        return COMPACT_ROW_HEIGHT if self._preset == "compact" else DEFAULT_ROW_HEIGHT

    def row_count(self) -> int:
        if not self._tile_widgets:
            return 0
        return math.ceil(len(self._tile_widgets) / max(1, self.effective_columns()))

    def row_height(self, row: int) -> int:
        default = self.default_row_height()
        custom = self._row_heights.get(int(row))
        if custom is None:
            return default
        floor = MIN_ROW_HEIGHT if self._preset == "compact" else 112
        return max(floor, min(MAX_ROW_HEIGHT, int(custom)))

    def row_heights(self) -> dict[int, int]:
        return {r: self.row_height(r) for r in range(self.row_count())}

    def set_row_height(self, row: int, height: int | None, *, emit: bool = True) -> None:
        idx = int(row)
        if idx < 0:
            return
        if height is None:
            self._row_heights.pop(idx, None)
        else:
            floor = MIN_ROW_HEIGHT if self._preset == "compact" else 112
            self._row_heights[idx] = max(floor, min(MAX_ROW_HEIGHT, int(height)))
        self._apply_row_heights()
        if emit:
            self.layout_changed.emit(self.export_state())

    def reset_all_stats(self) -> None:
        """Reset min / avg / max and sparkline history for every tile in the watch deck."""
        for widget in self._tile_widgets:
            widget.reset_stats()

    def preferred_height(self) -> int:
        """Ideal vertical height for the deck: fits configured rows cleanly without clipping."""
        bar_h = self.toolbar_height()
        if self._collapsed:
            return bar_h
        if not self._tile_widgets:
            return bar_h + 44
        rows = self.row_count()
        total_rows_h = sum(self.row_height(r) for r in range(rows))
        grid_h = total_rows_h + max(0, rows - 1) * self._grid.verticalSpacing()
        return bar_h + 6 + min(grid_h, 420) + 8

    def sizeHint(self) -> QSize:
        return QSize(super().sizeHint().width(), self.preferred_height())

    def _apply_collapse_constraints(self) -> None:
        if self._collapsed:
            bar_h = self.toolbar_height()
            self.setMinimumHeight(bar_h)
            self.setMaximumHeight(bar_h)
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        else:
            self.setMinimumHeight(self.toolbar_height() + 44)
            self.setMaximumHeight(16_777_215)
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)

    def effective_columns(self) -> int:
        if self._columns != "auto":
            return max(1, int(self._columns))
        count = len(self._tile_widgets)
        if count >= 4 and self.width() >= 1100:
            return 4
        return min(max(count, 1), 3)

    # ---- instruments & layout management ---------------------------------------------------------
    def set_instruments(self, configs: list[InstrumentConfig]) -> None:
        meters = [c for c in configs if c.model in MODELS and _is_meter_model(c.model)]
        self._configs_list = list(meters)
        self._configs = {c.id: c for c in meters}

        if self._preset == "custom":
            self._tiles = [t for t in self._tiles if t.instrument in self._configs]
        else:
            self._tiles = default_tiles_for(self._configs_list, self._preset)

        self._rebuild_add_tile_menu()
        self._rebuild_tiles()

    def set_preset(self, preset_key: str) -> None:
        key = preset_key if preset_key in _PRESET_KEYS else "overview"
        self._preset = key
        if key != "custom":
            self._tiles = default_tiles_for(self._configs_list, key)
        self._sync_toolbar_controls()
        self._rebuild_tiles()
        self.layout_changed.emit(self.export_state())

    def set_columns(self, cols: str | int) -> None:
        normalized: str | int
        if isinstance(cols, str) and cols.strip().lower() == "auto":
            normalized = "auto"
        else:
            try:
                num = int(cols)
            except (TypeError, ValueError):
                normalized = "auto"
            else:
                normalized = num if num in (1, 2, 3, 4) else "auto"
        self._columns = normalized
        self._sync_toolbar_controls()
        self._relayout_grid()
        self.layout_changed.emit(self.export_state())

    def add_tile(self, tile_cfg: MeterTileConfig) -> None:
        self._tiles.append(tile_cfg)
        self._preset = "custom"
        self._sync_toolbar_controls()
        self._rebuild_tiles()
        self.layout_changed.emit(self.export_state())

    def remove_tile(self, tile_cfg: MeterTileConfig) -> None:
        idx = self._find_tile_index(tile_cfg)
        if idx is None:
            return
        self._tiles.pop(idx)
        self._preset = "custom"
        self._sync_toolbar_controls()
        self._rebuild_tiles()
        self.layout_changed.emit(self.export_state())

    def move_tile(self, tile_cfg: MeterTileConfig, delta: int) -> None:
        idx = self._find_tile_index(tile_cfg)
        if idx is None or not delta:
            return
        new_idx = max(0, min(len(self._tiles) - 1, idx + delta))
        if new_idx == idx:
            return
        item = self._tiles.pop(idx)
        self._tiles.insert(new_idx, item)
        self._preset = "custom"
        self._sync_toolbar_controls()
        self._rebuild_tiles()
        self.layout_changed.emit(self.export_state())

    def set_collapsed(self, collapsed: bool) -> None:
        want = bool(collapsed)
        self._collapsed = want
        self._grid_scroll.setVisible(not want)
        self._apply_collapse_constraints()
        self._sync_toolbar_controls()
        self.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()
        parent = self.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().activate()
        self.collapsed_changed.emit(want)
        self.layout_changed.emit(self.export_state())

    # ---- persistence -----------------------------------------------------------------------------
    def export_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {
            "preset": self._preset,
            "columns": self._columns,
            "collapsed": self._collapsed,
            "tiles": [tile.to_dict() for tile in self._tiles],
        }
        if self._saved_height is not None:
            state["height"] = self._saved_height
        if self._row_heights:
            state["row_heights"] = {str(r): int(h) for r, h in sorted(self._row_heights.items())}
        return state

    def load_state(self, state: Mapping[str, Any] | None) -> None:
        data = state if isinstance(state, Mapping) else {}
        preset = data.get("preset", "overview")
        self._preset = preset if preset in _PRESET_KEYS else "overview"

        cols = data.get("columns", "auto")
        if isinstance(cols, str) and cols.strip().lower() == "auto":
            self._columns = "auto"
        else:
            try:
                num = int(cols)
                self._columns = num if num in (1, 2, 3, 4) else "auto"
            except (TypeError, ValueError):
                self._columns = "auto"

        self._collapsed = bool(data.get("collapsed", False))
        raw_height = data.get("height")
        try:
            parsed_h = int(raw_height) if raw_height is not None else None
        except (TypeError, ValueError):
            parsed_h = None
        self._saved_height = parsed_h if parsed_h is not None and parsed_h >= 60 else None

        parsed_rows: dict[int, int] = {}
        raw_rows = data.get("row_heights")
        if isinstance(raw_rows, Mapping):
            for k, v in raw_rows.items():
                try:
                    r_idx, h_val = int(k), int(v)
                except (TypeError, ValueError):
                    continue
                if r_idx >= 0 and MIN_ROW_HEIGHT <= h_val <= MAX_ROW_HEIGHT:
                    parsed_rows[r_idx] = h_val
        self._row_heights = parsed_rows

        raw_tiles = data.get("tiles")
        if self._preset == "custom" and isinstance(raw_tiles, list):
            parsed: list[MeterTileConfig] = []
            for entry in raw_tiles:
                if isinstance(entry, Mapping):
                    try:
                        parsed.append(MeterTileConfig.from_dict(entry))
                    except ValueError:
                        continue
            self._tiles = parsed
        else:
            self._tiles = default_tiles_for(self._configs_list, self._preset)

        self._grid_scroll.setVisible(not self._collapsed)
        self._apply_collapse_constraints()
        self._sync_toolbar_controls()
        self._rebuild_tiles()

    # ---- live readings & status ------------------------------------------------------------------
    def update_fluke_readings(
        self,
        instrument_id: str,
        values: Mapping[str, float | None],
        info: Mapping[str, object] | None = None,
        *,
        held: bool = False,
    ) -> None:
        cfg = self._configs.get(instrument_id)
        profile = PROFILES.get(cfg.model) if cfg is not None else None
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument != instrument_id:
                continue
            key = tile_cfg.reading
            val = values.get(key)
            unit: str | None = None
            source: str | None = None
            if info and key in info:
                entry = info[key]
                if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                    source = None if entry[0] is None else str(entry[0])
                    unit = None if entry[1] is None else str(entry[1])
            if unit is None and profile is not None:
                unit = profile.reading_units.get(key)

            if held:
                badge = f"{source} · HELD" if source else "HELD"
            elif source:
                badge = source
            else:
                badge = "Scope"
            widget.update_reading(val, unit=unit, badge=badge)

    def update_openlcr_reading(self, instrument_id: str, reading: object) -> None:
        if reading is None:
            return
        freq_hz = getattr(reading, "freq_hz", 0)
        state = str(getattr(reading, "state", "") or "").upper()
        freq_text = _format_freq_badge(freq_hz)
        badge = f"{freq_text} · {state}".strip(" ·") if (freq_text or state) else ""

        param = str(getattr(reading, "param", "") or "")
        value = getattr(reading, "value", None)
        unit = getattr(reading, "unit", "")
        sec_param = str(getattr(reading, "sec_param", "") or "")
        sec_value = getattr(reading, "sec_value", None)
        sec_unit = getattr(reading, "sec_unit", "")
        z_ohm = getattr(reading, "z_ohm", None)
        theta_deg = getattr(reading, "theta_deg", None)

        sec_formatted = format_reading_value(sec_value, sec_unit)
        sec_summary = f"{sec_param} {sec_formatted}".strip() if sec_param else sec_formatted

        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument != instrument_id:
                continue
            key = tile_cfg.reading
            if key == "primary":
                secondary = f"{param} · {sec_summary}".strip(" ·") if param else sec_summary
                widget.update_reading(value, unit=unit, badge=badge, secondary=secondary)
            elif key == "secondary":
                widget.update_reading(sec_value, unit=sec_unit, badge=badge, secondary=sec_param or "Secondary")
            elif key == "z":
                widget.update_reading(z_ohm, unit="Ohm", badge=badge, secondary="|Z|")
            elif key == "theta":
                widget.update_reading(theta_deg, unit="°", badge=badge, secondary="Phase θ")

    def set_active_instrument(self, instrument_id: str | None) -> None:
        self._active_instrument = instrument_id
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            widget.set_active(instrument_id is not None and tile_cfg.instrument == instrument_id)

    def set_status(self, status: dict | None, me_pid: int) -> None:
        self._status = status
        self._me_pid = me_pid
        instruments = (status or {}).get("instruments") or {}
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            public = instruments.get(tile_cfg.instrument)
            if public is None:
                widget.set_status_color("green" if status is None else "red", "" if status is None else "Not available")
            else:
                sv = instrument_view(public, me_pid)
                widget.set_status_color(sv.color, sv.text)

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        for widget in self._tile_widgets:
            widget.apply_theme(self._dark)
        self._empty_label.setStyleSheet(colours.style("muted", self._dark))

    # ---- internals -------------------------------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if self._columns == "auto" and self._tile_widgets:
            cols = self.effective_columns()
            if cols != self._last_auto_cols:
                self._relayout_grid()

    def _find_tile_index(self, tile_cfg: MeterTileConfig) -> int | None:
        for i, existing in enumerate(self._tiles):
            if existing == tile_cfg:
                return i
        for i, existing in enumerate(self._tiles):
            if existing.instrument == tile_cfg.instrument and existing.reading == tile_cfg.reading:
                return i
        return None

    def _sync_toolbar_controls(self) -> None:
        self.preset_combo.blockSignals(True)
        idx = self.preset_combo.findData(self._preset)
        if idx >= 0:
            self.preset_combo.setCurrentIndex(idx)
        self.preset_combo.blockSignals(False)

        self.columns_combo.blockSignals(True)
        cidx = self.columns_combo.findData(self._columns)
        if cidx >= 0:
            self.columns_combo.setCurrentIndex(cidx)
        self.columns_combo.blockSignals(False)

        self.collapse_button.blockSignals(True)
        self.collapse_button.setChecked(self._collapsed)
        self.collapse_button.setText("Show deck" if self._collapsed else "Hide deck")
        self.collapse_button.blockSignals(False)

    def _rebuild_add_tile_menu(self) -> None:
        self._add_tile_menu.clear()
        if not self._configs_list:
            empty = self._add_tile_menu.addAction("No meters configured")
            empty.setEnabled(False)
            return
        for config in self._configs_list:
            desc = MODELS.get(config.model)
            name = desc.display_name if desc is not None else config.id
            title = f"{name} · {config.port}" if config.port else name
            sub = self._add_tile_menu.addMenu(title)
            for reading_key, label in available_readings_for(config):
                action = sub.addAction(label)
                action.triggered.connect(
                    lambda _=False, ident=config.id, rkey=reading_key: self.add_tile(
                        MeterTileConfig(instrument=ident, reading=rkey)
                    )
                )

    def _rebuild_tiles(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None and widget is not self._empty_label:
                widget.hide()
                widget.deleteLater()
        self._tile_widgets.clear()
        self._empty_label.setParent(None)

        compact = self._preset == "compact"
        for tile_cfg in self._tiles:
            title = _tile_title(tile_cfg, self._configs)
            tile = MeterReadoutTile(tile_cfg, title, dark=self._dark, compact=compact, parent=self._grid_container)
            tile.activated.connect(self.instrument_selected)
            tile.remove_requested.connect(self.remove_tile)
            tile.move_requested.connect(self.move_tile)
            tile.row_resize_delta.connect(self._on_tile_row_resize_delta)
            tile.row_resize_finished.connect(self._on_tile_row_resize_finished)
            tile.row_resize_reset.connect(self._on_tile_row_resize_reset)
            self._tile_widgets.append(tile)

        self._relayout_grid()
        self.set_active_instrument(self._active_instrument)
        if self._status is not None:
            self.set_status(self._status, self._me_pid)

    def _relayout_grid(self) -> None:
        while self._grid.count():
            self._grid.takeAt(0)

        for col in range(max(4, self._grid.columnCount())):
            self._grid.setColumnStretch(col, 0)

        if not self._tile_widgets:
            self._empty_label.setStyleSheet(colours.style("muted", self._dark))
            self._grid.addWidget(self._empty_label, 0, 0)
            self._empty_label.show()
            return

        self._empty_label.hide()
        ncols = self.effective_columns()
        self._last_auto_cols = ncols
        for col in range(ncols):
            self._grid.setColumnStretch(col, 1)
        for idx, tile in enumerate(self._tile_widgets):
            row = idx // ncols
            col = idx % ncols
            self._grid.addWidget(tile, row, col)
            tile.show()
        self._apply_row_heights()

    def _apply_row_heights(self) -> None:
        ncols = max(1, self.effective_columns())
        nrows = self.row_count()
        for row in range(max(nrows, self._grid.rowCount())):
            self._grid.setRowMinimumHeight(row, self.row_height(row) if row < nrows else 0)
        for idx, tile in enumerate(self._tile_widgets):
            row = idx // ncols
            tile.setFixedHeight(self.row_height(row))
        self._grid_container.updateGeometry()
        self.updateGeometry()

    def _row_of_tile(self, tile_cfg: MeterTileConfig) -> int | None:
        idx = self._find_tile_index(tile_cfg)
        if idx is None:
            return None
        return idx // max(1, self.effective_columns())

    def _on_tile_row_resize_delta(self, tile_cfg: MeterTileConfig, dy: int) -> None:
        row = self._row_of_tile(tile_cfg)
        if row is None:
            return
        self.set_row_height(row, self.row_height(row) + int(dy), emit=False)

    def _on_tile_row_resize_finished(self) -> None:
        self.layout_changed.emit(self.export_state())

    def _on_tile_row_resize_reset(self, tile_cfg: MeterTileConfig) -> None:
        row = self._row_of_tile(tile_cfg)
        if row is None:
            return
        self.set_row_height(row, None, emit=True)

    def _on_preset_combo(self, _index: int) -> None:
        key = self.preset_combo.currentData()
        if isinstance(key, str):
            self.set_preset(key)

    def _on_columns_combo(self, _index: int) -> None:
        cols = self.columns_combo.currentData()
        if cols is not None:
            self.set_columns(cols)
