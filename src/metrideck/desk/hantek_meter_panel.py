"""HantekMeterPanel: the Hantek DSO2D15's measurement view in the Meters tab's workbench.

A Hantek watch tile selected in Meters shows this panel below the deck, the way a ScopeMeter tile shows its
FlukePanel: a Meter view (default) with every scalar measurement of each channel, and a Waveform view of the
same live frame, toggled by one button whose text names the view it switches to.

It is a monitor, not a second set of scope controls (ADR-001: the oscilloscope's capture, settings and Live
controls stay in Waveforms). It owns no worker and sends the scope nothing: it shows the frames the Meters
tab's Live All already streams for the Hantek tiles (`MetersPage.update_hantek_capture`), and "Open in
Waveforms" takes the person to the scope's own page for anything more.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..instruments.models import MODELS
from ..instruments.registry import HANTEK
from .. import colours
from .meter_deck import _HANTEK_METRICS, _MISSING, _trace_metric, format_reading_value
from .plot import WaveformView

CHANNELS: tuple[int, ...] = (1, 2)
DEFAULT_FOCUS = "vrms"
_METRIC_UNITS: dict[str, str] = {key: unit for key, _label, _short, unit in _HANTEK_METRICS}
_METRIC_SHORT: dict[str, str] = {key: short for key, _label, short, _unit in _HANTEK_METRICS}
_METRIC_KEYS: tuple[str, ...] = tuple(key for key, _label, _short, _unit in _HANTEK_METRICS)

WAITING_TEXT = ("Waiting for a live frame: Live All streams the Hantek's channels while Hantek tiles are on the "
                "deck.")
PAUSED_TEXT = "Live paused: showing the last frame. Press Live in the deck to resume."
PAUSED_EMPTY_TEXT = "Live paused: no Hantek frame yet. Press Live in the deck to resume."


def _timebase_label(settings: Mapping[str, object] | None) -> str:
    raw = settings.get(":TIMebase:SCALe") if isinstance(settings, Mapping) else None
    if raw is None:
        return ""
    try:
        return f"{format_reading_value(float(raw), 's', digits=3)}/div"
    except (TypeError, ValueError):
        return ""


class _ChannelCard(QFrame):
    """One channel: its focused measurement large, every other measurement in a grid below."""

    def __init__(self, channel: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.channel = channel
        self.focus = DEFAULT_FOCUS
        self.values: dict[str, float | None] = {}
        self.setObjectName("hantekChannelCard")       # the card's style must not cascade to its QLabels
        self.setFrameShape(QFrame.StyledPanel)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.header = QLabel()
        self.header.setTextFormat(Qt.PlainText)
        hdr_font = QFont(self.header.font())
        hdr_font.setBold(True)
        hdr_font.setPointSize(11)
        self.header.setFont(hdr_font)
        self.badge = QLabel("")
        self.badge.setTextFormat(Qt.PlainText)
        top.addWidget(self.header)
        top.addStretch(1)
        top.addWidget(self.badge)
        layout.addLayout(top)

        mono = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        mono.setBold(True)
        mono.setPointSize(24)
        self.value = QLabel(_MISSING)
        self.value.setTextFormat(Qt.PlainText)
        self.value.setFont(mono)
        layout.addWidget(self.value)

        grid = QGridLayout()
        grid.setContentsMargins(0, 4, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(3)
        cell_font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        cell_font.setPointSize(10)
        self.names: dict[str, QLabel] = {}
        self.cells: dict[str, QLabel] = {}
        half = (len(_METRIC_KEYS) + 1) // 2
        for idx, key in enumerate(_METRIC_KEYS):
            row, col = idx % half, (idx // half) * 2
            name = QLabel(_METRIC_SHORT[key])
            name.setTextFormat(Qt.PlainText)
            cell = QLabel(_MISSING)
            cell.setTextFormat(Qt.PlainText)
            cell.setFont(cell_font)
            cell.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(name, row, col)
            grid.addWidget(cell, row, col + 1)
            self.names[key] = name
            self.cells[key] = cell
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addLayout(grid)
        layout.addStretch(1)
        self._paint_texts()

    def set_focus(self, metric: str) -> None:
        if metric in _METRIC_UNITS:
            self.focus = metric
            self._paint_texts()

    def show_trace(self, trace: object | None) -> None:
        if trace is None:
            self.values = {}
            self.badge.setText("OFF")
        else:
            self.values = {key: _trace_metric(trace, key) for key in _METRIC_KEYS}
            vdiv = getattr(trace, "vdiv", 0) or 0
            if bool(getattr(trace, "clipped", False)):
                self.badge.setText("CLIPPED")
            elif vdiv > 0:
                self.badge.setText(f"{format_reading_value(float(vdiv), 'V', digits=3)}/div")
            else:
                self.badge.setText("")
        self._paint_texts()

    def _paint_texts(self) -> None:
        self.header.setText(f"CH{self.channel} · {_METRIC_SHORT[self.focus]}")
        self.value.setText(format_reading_value(self.values.get(self.focus), _METRIC_UNITS[self.focus]))
        for key, cell in self.cells.items():
            cell.setText(format_reading_value(self.values.get(key), _METRIC_UNITS[key]))

    def apply_theme(self, dark: bool) -> None:
        bg = "#252529" if dark else "#ffffff"
        border = "#3d3d45" if dark else "#d2d4dc"
        fg = "#f2f2f4" if dark else "#18181b"
        muted = colours.muted(dark)
        accent = colours.trace(self.channel, dark)
        self.setStyleSheet(
            f"QFrame#hantekChannelCard {{ background: {bg}; border: 1px solid {border}; border-radius: 8px; }}"
        )
        self.header.setStyleSheet(f"color: {accent}; background: transparent; border: none;")
        self.value.setStyleSheet(f"color: {fg}; background: transparent; border: none;")
        badge_key = "amber" if self.badge.text() == "CLIPPED" else None
        badge_fg = colours.text(badge_key, dark) if badge_key else muted
        self.badge.setStyleSheet(f"color: {badge_fg}; background: transparent; border: none;")
        for key in _METRIC_KEYS:
            self.names[key].setStyleSheet(f"color: {muted}; background: transparent; border: none;")
            self.cells[key].setStyleSheet(f"color: {fg}; background: transparent; border: none;")


class HantekMeterPanel(QWidget):
    """The Hantek's Meter / Waveform view in the Meters tab (see the module docstring)."""

    open_waveforms_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.instrument_id = HANTEK.id
        self._dark = True
        self._live = False
        self._last: tuple[object, dict | None] | None = None
        self._last_at: datetime | None = None
        self._dirty = False                   # a frame arrived while hidden: paint it when shown

        self.title_label = QLabel(MODELS[HANTEK.model].display_name)
        self.title_label.setTextFormat(Qt.PlainText)
        title_font = QFont(self.title_label.font())
        title_font.setBold(True)
        self.title_label.setFont(title_font)

        self.open_button = QPushButton("Open in Waveforms")
        self.open_button.setToolTip("Capture, save, Live and scope settings are on the Hantek's page in Waveforms")
        self.open_button.clicked.connect(self.open_waveforms_requested)

        self._waveform_visible = False
        self.waveform_view_button = QPushButton("Waveform view")
        self.waveform_view_button.setCheckable(True)
        self.waveform_view_button.setToolTip("Switch to the Hantek waveform plot view")
        self.waveform_view_button.toggled.connect(self.set_waveform_visible)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        header.addWidget(self.title_label)
        header.addStretch(1)
        header.addWidget(self.open_button)
        header.addWidget(self.waveform_view_button)

        self.info_label = QLabel(WAITING_TEXT)
        self.info_label.setTextFormat(Qt.PlainText)
        self.info_label.setWordWrap(True)
        self.info_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        # Meter view: the two channel cards side by side, scrolling rather than squashing when the
        # workbench is dragged short.
        cards_box = QWidget()
        cards_layout = QGridLayout(cards_box)
        cards_layout.setContentsMargins(0, 6, 0, 0)
        cards_layout.setSpacing(10)
        self.cards: dict[int, _ChannelCard] = {}
        for col, ch in enumerate(CHANNELS):
            card = _ChannelCard(ch)
            self.cards[ch] = card
            cards_layout.addWidget(card, 0, col)
        cards_layout.setRowStretch(1, 1)
        self.meter_view = QScrollArea()
        self.meter_view.setFrameShape(QFrame.NoFrame)
        self.meter_view.setWidgetResizable(True)
        self.meter_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.meter_view.setWidget(cards_box)

        self.view = WaveformView()
        self.view.set_math_editable(False)
        self.view.set_empty_text("No Hantek frame yet: Live All streams it while Hantek tiles are on the deck.")
        self.view.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addLayout(header)
        layout.addWidget(self.info_label)
        layout.addWidget(self.meter_view, 1)
        layout.addWidget(self.view, 1)
        self.apply_theme(True)

    # ---- views --------------------------------------------------------------------------------------------
    def is_waveform_visible(self) -> bool:
        return self._waveform_visible

    def set_waveform_visible(self, visible: bool) -> None:
        """Toggle between the Meter view (default) and the Waveform view; the button names the other one."""
        want = bool(visible)
        self._waveform_visible = want
        with QSignalBlocker(self.waveform_view_button):
            self.waveform_view_button.setChecked(want)
        self.waveform_view_button.setText("Meter view" if want else "Waveform view")
        self.waveform_view_button.setToolTip(
            "Switch back to the Hantek measurement readout view" if want
            else "Switch to the Hantek waveform plot view"
        )
        self.view.setVisible(want)
        self.meter_view.setVisible(not want)
        if self._last is not None:
            self._paint_frame()

    def set_focus(self, reading: str) -> None:
        """Make a tile's measurement ('ch1.duty') the large value of its channel's card."""
        ch_part, dot, metric = str(reading).partition(".")
        if not dot or not ch_part.startswith("ch") or not ch_part[2:].isdigit():
            return
        card = self.cards.get(int(ch_part[2:]))
        if card is not None:
            card.set_focus(metric)

    def focus_of(self, channel: int) -> str | None:
        card = self.cards.get(channel)
        return None if card is None else card.focus

    # ---- frames --------------------------------------------------------------------------------------------
    def set_live(self, live: bool) -> None:
        self._live = bool(live)
        self._paint_info()

    def update_capture(self, capture: object, settings: Mapping[str, object] | None = None) -> None:
        """A new frame from the Hantek. Painted now when this panel is showing, otherwise when it is shown."""
        if capture is None:
            return
        self._last = (capture, dict(settings) if isinstance(settings, Mapping) else None)
        self._last_at = datetime.now()
        if self.isVisible():
            self._paint_frame()
        else:
            self._dirty = True

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if self._dirty and self._last is not None:
            self._paint_frame()

    def _paint_frame(self) -> None:
        self._dirty = False
        if self._last is None:
            return
        cap, settings = self._last
        traces = getattr(cap, "traces", None) or {}
        if self._waveform_visible:
            self.view.set_capture_info(None, cap, settings, live=True)
            self.view.show_capture(cap)
        else:
            for ch, card in self.cards.items():
                card.show_trace(traces.get(ch))
                card.apply_theme(self._dark)
        self._paint_info()

    def _paint_info(self) -> None:
        if self._last is None:
            self.info_label.setText(WAITING_TEXT if self._live else PAUSED_EMPTY_TEXT)
            return
        cap, settings = self._last
        parts: list[str] = []
        if self._last_at is not None:
            parts.append(f"Last frame {self._last_at:%H:%M:%S}")
        tb = _timebase_label(settings)
        if tb:
            parts.append(tb)
        traces = getattr(cap, "traces", None) or {}
        first = next(iter(traces.values()), None)
        if first is not None:
            parts.append(f"{len(getattr(first, 'volts', ()))} pts")
        if getattr(cap, "triggered", True) is False:
            parts.append("not triggered")
        text = " · ".join(parts)
        if not self._live:
            text = f"{PAUSED_TEXT}  {text}"
        self.info_label.setText(text)

    # ---- theme ---------------------------------------------------------------------------------------------
    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        muted = colours.muted(self._dark)
        self.info_label.setStyleSheet(f"color: {muted};")
        self.view.apply_theme(self._dark)
        for card in self.cards.values():
            card.apply_theme(self._dark)
