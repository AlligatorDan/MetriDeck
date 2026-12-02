"""WaveformView: a pyqtgraph plot of a Capture, one voltage axis per channel, two time cursors and trigger marks.

Like the scope's screen, each channel is drawn on 8 vertical divisions of its own V/div around its own
offset (CH1 against the left axis, CH2 against the right one), so one grid serves both channels and each
trace sits where the scope draws it. "Fit signals" scales each channel to its own signal instead. The axis
labels carry the channel colour and its V/div and coupling, and say what the trace measures and how the
capture names it ("A (A)" for a Fluke input in amperes). A title says what is shown (a Live frame or a
saved capture) and a horizontal dashed line marks the edge-trigger level on its channel. A min/max
trace (a Fluke envelope) draws its band as well as the midpoint line, and Fit scales to the band.
"""
from __future__ import annotations

import math

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics
from PySide6.QtWidgets import QButtonGroup, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ..units import eng_scale
from ..waveform import Capture, Trace
from . import colours
from .colours import trace_colours
from .quantities import NO_PREFIX_UNITS, eng, is_fluke_settings, points, short_channel_label

CH_COLOURS = trace_colours(True)                       # on the dark plot background
CH_COLOURS_LIGHT = trace_colours(False)                # darker: readable on white
DIM = 0.3                                              # strength of a channel that is not the one analysed
DIM_LIGHT = 0.55                                       # on white: 0.3 left a pale ghost (about 1.5:1)
DIVS = 4                                               # divisions above and below the centre line
EMPTY_TEXT = "No capture yet. Press Capture (Space) or Live (L)."
MAX_PAIRS = 20_000                                     # (min, max) pairs per channel on the screen
NO_LIMIT = 1e307                                       # pyqtgraph's own "no limit" (None breaks log axes)


def _display_data(tr: Trace) -> tuple[np.ndarray, np.ndarray]:
    """The trace for the screen: at most `MAX_PAIRS` (min, max) pairs, in time order within each block,
    and the time vector for those samples only.

    The raw record is never copied: `Trace.time_from_trigger` builds a new array on every access, and at
    the 8 M depth that is 64 MB per channel (twice per capture) on the GUI thread. The pairs keep the
    true min/max envelope of the whole record, so no peak is lost."""
    n = len(tr.volts)
    if n <= 2 * MAX_PAIRS:
        return (np.arange(n) - tr.trigger_index) / tr.srate, tr.volts
    k = -(-n // MAX_PAIRS)                       # the block size (ceil)
    m = n // k
    blocks = tr.volts[: m * k].reshape(m, k)     # a view: the record itself is not copied
    lo_i, hi_i = blocks.argmin(axis=1), blocks.argmax(axis=1)
    first = np.minimum(lo_i, hi_i)
    second = np.maximum(lo_i, hi_i)
    base = np.arange(m) * k
    idx = np.empty(2 * m, dtype=np.int64)
    idx[0::2], idx[1::2] = base + first, base + second
    return (idx - tr.trigger_index) / tr.srate, tr.volts[idx]


def _time_span(tr: Trace) -> tuple[float, float]:
    """The first and the last time of the record, relative to the trigger (no array is built)."""
    n = len(tr.volts)
    return (-tr.trigger_index / tr.srate, (n - 1 - tr.trigger_index) / tr.srate)


def _band_data(tr: Trace) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """A min/max trace's band for the screen: at most `MAX_PAIRS` low and high points, and their times.

    Each block keeps its own lowest low and highest high, so no peak is lost and the screen is never
    handed the whole record (the same rule as `_display_data`)."""
    lo, hi = (np.asarray(a) for a in tr.envelope)
    n = len(lo)
    if n <= MAX_PAIRS:
        return (np.arange(n) - tr.trigger_index) / tr.srate, lo, hi
    k = -(-n // MAX_PAIRS)                            # the block size (ceil)
    m = n // k
    t = (np.arange(m) * k + k // 2 - tr.trigger_index) / tr.srate
    return t, lo[: m * k].reshape(m, k).min(axis=1), hi[: m * k].reshape(m, k).max(axis=1)


def trace_colours(dark: bool) -> dict[int, str]:
    return CH_COLOURS if dark else CH_COLOURS_LIGHT


def _capture_span(traces: dict[int, Trace]) -> tuple[float, float]:
    """The time the record covers, over every channel."""
    spans = [_time_span(tr) for tr in traces.values() if len(tr.volts)]
    return (min(a for a, _ in spans), max(b for _, b in spans)) if spans else (0.0, 0.0)


def toggle_style(dark: bool, side: str) -> str:
    """One side ('left' or 'right') of a two-way toggle: the checked side filled (inverted), the other plain."""
    on_fill, on_text = colours.TOGGLE_ON[dark]
    off_fill, off_text, border = colours.TOGGLE_OFF[dark]
    hover = colours.TOGGLE_HOVER[dark]
    corners = ("border-top-left-radius: 3px; border-bottom-left-radius: 3px; border-right: none;"
               if side == "left" else "border-top-right-radius: 3px; border-bottom-right-radius: 3px;")
    return (f"QPushButton {{ background-color: {off_fill}; color: {off_text}; border: 1px solid {border}; "
            f"padding: 4px 12px; {corners} }}"
            f"QPushButton:hover {{ background-color: {hover}; }}"
            f"QPushButton:checked {{ background-color: {on_fill}; color: {on_text}; border-color: {on_fill}; "
            f"font-weight: 600; }}"
            f"QPushButton:focus {{ border: 1px solid {colours.CAPTURE_FILL}; }}"
            f"QPushButton:disabled {{ color: {colours.muted(dark)}; }}"
            f"QPushButton:checked:disabled {{ background-color: {border}; border-color: {border}; }}")


_THEMES = {True: ("#1e1e1e", "#c8c8c8"), False: ("#ffffff", "#202020")}
_AXIS = {1: "left", 2: "right"}
# A and B differ in lightness (told apart without colour vision), and both stand out from the background
CURSOR_COLOURS = {True: ("#f0f0f0", "#9a9a9a"), False: ("#202020", "#808080")}
_SI_PREFIXES = ("p", "n", "µ", "m", "", "k", "M", "G")


def _tabular_font(base: QFont) -> QFont:
    """Value-cell font with equal-width digits: OpenType tabular figures, or fixed font as fallback."""
    font = QFont(base)
    if hasattr(font, "setFeature") and hasattr(QFont, "Tag"):
        font.setFeature(QFont.Tag("tnum"), 1)
        return font
    return QFontDatabase.systemFont(QFontDatabase.FixedFont)


def _fmt_cursor(value: float | None, unit: str = "", digits: int = 4) -> str:
    """Format `value` with `digits` significant digits, keeping trailing zeros (e.g. '4.510 V', '0.000 V')."""
    if value is None or not math.isfinite(value):
        return "–"
    if value == 0:
        return f"{0.0:.{digits - 1}f} {unit}".rstrip()
    if unit in NO_PREFIX_UNITS:
        if abs(value) < 1e-3 or abs(value) >= 1e4:
            return f"{value:.{digits - 1}e} {unit}".rstrip()
        mag = abs(float(f"{value:.{digits}g}"))
        decimals = max(0, digits - 1 - math.floor(math.log10(mag))) if mag else digits - 1
        return f"{value:.{decimals}f} {unit}".rstrip()
    scale, prefix = eng_scale(value, digits)
    p = "µ" if prefix == "u" else prefix
    scaled = value / scale
    mag = abs(float(f"{scaled:.{digits}g}"))
    if (scale == 1.0 and abs(value) < 1e-12) or (prefix == "G" and mag >= 1000):
        return f"{value:.{digits - 1}e} {unit}".rstrip()
    decimals = max(0, digits - 1 - math.floor(math.log10(mag))) if mag else digits - 1
    return f"{scaled:.{decimals}f} {p}{unit}".rstrip()


def _column_width(units: tuple[str, ...], header_text: str, value_font: QFont, header_font: QFont) -> int:
    """Fixed minimum width for one readout column: wide enough for its header and the widest value."""
    fm_val = QFontMetrics(value_font)
    fm_hdr = QFontMetrics(header_font)
    widths = [fm_hdr.horizontalAdvance(header_text), fm_val.horizontalAdvance("–")]
    for u in units:
        sci = (f"-8.888e-88 {u}", f"-8.888e+88 {u}", f"-8.888e-888 {u}", f"-8.888e+888 {u}")
        if u in NO_PREFIX_UNITS:
            samples = (f"-888.8 {u}", f"-88.88 {u}", f"-8.888 {u}", f"-8888 {u}",
                       f"-88888 {u}", f"-0.008888 {u}", *sci)
        else:
            samples = tuple(f"{pat} {p}{u}"
                            for p in _SI_PREFIXES
                            for pat in ("-888.8", "-88.88", "-8.888")) + sci
        for s in samples:
            widths.append(fm_val.horizontalAdvance(s.rstrip()))
    return max(widths) + 4


def _channel_header(name: str, unit: str) -> str:
    return f"{name} ({unit})" if unit else name


def _setting(settings: dict, key: str):
    try:
        return float(settings[key])
    except (KeyError, TypeError, ValueError):
        return None


def channel_label(ch: int, settings: dict | None, *, unit: str = "V") -> str:
    """'CH1 (V) · 2 V/div · DC' (just 'CH1 (V)' when the settings are unknown).

    A capture that names its inputs, and a trace that is not in volts, say so: 'A (A) · DC'."""
    s = settings or {}
    parts = [_channel_header(short_channel_label(ch, s, unit=unit), unit)]
    vdiv = _setting(s, f":CHANnel{ch}:SCALe")
    if vdiv is not None:
        parts.append(f"{eng(vdiv, 'V')}/div")
    coupling = s.get(f":CHANnel{ch}:COUPling")
    if coupling:
        parts.append(str(coupling).strip().upper())
    return " · ".join(parts)


def _local_timestamp(cap: Capture) -> str:
    ts = cap.timestamp.astimezone() if cap.timestamp.tzinfo is not None else cap.timestamp
    return f"{ts:%Y-%m-%d %H:%M:%S}"


def capture_title(name: str | None, cap: Capture, settings: dict | None = None) -> str:
    """'Cal square 400K · 400 k points · 50 MSa/s' (a saved capture) or 'Live (not saved)' style titles."""
    first = next(iter(cap.traces.values()), None)
    bits = [name] if name else []
    bits.append(f"{points(cap.points)} points")
    if first is not None:
        bits.append(f"{eng(first.srate, 'Sa/s')}")
    if is_fluke_settings(settings):
        bits.append(_local_timestamp(cap))
    elif cap.fresh is not True:
        bits.append(cap.freshness_label)
    return " · ".join(bits)


def division_range(tr: Trace, settings: dict | None = None) -> tuple[float, float] | None:
    """The voltages at the bottom and top of the instrument's screen for this trace (None: scale unknown)."""
    if tr.vdiv and tr.vdiv > 0:
        centre = -tr.offset                                 # volts = counts * vdiv / 25 - offset
        return centre - DIVS * tr.vdiv, centre + DIVS * tr.vdiv
    scale = _setting(settings or {}, f":CHANnel{tr.channel}:SCALe")
    if scale is not None and scale > 0 and tr.unit == "V":
        return -DIVS * scale, DIVS * scale                  # Fluke 123: 8 divisions centred on 0 V
    return None


def _blend(colour: str, bg: str, strength: float) -> QColor:
    c, b = QColor(colour), QColor(bg)
    return QColor.fromRgbF(*(strength * x + (1 - strength) * y for x, y in zip(c.getRgbF()[:3], b.getRgbF()[:3])))


class WaveformView(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.plot = pg.PlotWidget()
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.plot.setLabel("bottom", "Time, 0 = trigger", units="s")
        item = self.plot.getPlotItem()
        item.showAxis("right")
        for name in ("left", "right"):
            item.getAxis(name).enableAutoSIPrefix(False)
        self.vb2 = pg.ViewBox()                         # CH2's own vertical scale, same time axis
        item.scene().addItem(self.vb2)
        item.getAxis("right").linkToView(self.vb2)
        self.vb2.setXLink(item)
        item.vb.sigResized.connect(self._sync_views)
        self._views = {1: item.vb, 2: self.vb2}
        self.curves: dict[int, pg.PlotDataItem] = {}
        self.bands: dict[int, pg.PlotCurveItem] = {}      # min/max traces: the filled band behind the line
        self.colours = CH_COLOURS
        self._dark = True
        self._bg, self._fg = _THEMES[True]
        self._traces: dict[int, Trace] = {}
        self._envelope: dict[int, tuple[float, float]] = {}    # the whole record's min and max per channel
        self._settings: dict = {}
        self._emphasis: int | None = None
        self.fitted = False                             # False: the scope's divisions; True: fitted to signals
        self.trigger_marker = pg.InfiniteLine(pos=0, angle=90, movable=False,
                                              pen=pg.mkPen("#888888", style=Qt.DashLine))
        self.plot.addItem(self.trigger_marker)
        self.level_marker = pg.InfiniteLine(pos=0, angle=0, movable=False)
        self.level_marker.hide()
        self._level_view = None
        self._level_ch: int | None = None
        self.cursors = [pg.InfiniteLine(pos=0.0, angle=90, movable=True, label=n,
                                        labelOpts={"position": 0.95}) for n in ("A", "B")]
        for c in self.cursors:
            c.sigPositionChanged.connect(self._update_readout)
            self.plot.addItem(c)
        self.empty_label = QLabel(EMPTY_TEXT, self.plot)
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.readout = QWidget()
        self.readout.setToolTip("Drag the A and B cursors on the plot")
        self._readout_grid = QGridLayout(self.readout)
        self._readout_grid.setContentsMargins(0, 0, 0, 0)
        self._readout_grid.setHorizontalSpacing(14)
        self._readout_grid.setVerticalSpacing(2)
        self._readout_value_font = _tabular_font(self.readout.font())
        self._readout_cols: tuple[tuple[int, str, str], ...] = ()
        self._readout_headers: dict[int, QLabel] = {}
        self._readout_cells: dict[tuple[int, int], QLabel] = {}
        self._readout_rows: list[list[QLabel | None]] = []
        # one two-way toggle: the filled side is the vertical scaling in use (clicking it again shows the
        # whole capture once more)
        self.reset_button = QPushButton("Scope view")
        self.reset_button.setToolTip("The scope's 8 divisions per channel and the whole capture (Shift+F)")
        self.reset_button.clicked.connect(self.reset_view)
        self.fit_button = QPushButton("Fit signals")
        self.fit_button.setToolTip("Scale each channel to its own signal and show the whole capture (F)")
        self.fit_button.clicked.connect(self.fit)
        self._mode = QButtonGroup(self)
        for b in (self.reset_button, self.fit_button):
            b.setCheckable(True)
            self._mode.addButton(b)
        self.reset_button.setChecked(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.plot, 1)
        bottom = QHBoxLayout()
        bottom.addWidget(self.readout)
        bottom.addStretch(1)
        toggle = QHBoxLayout()
        toggle.setSpacing(0)
        toggle.addWidget(self.reset_button)
        toggle.addWidget(self.fit_button)
        bottom.addLayout(toggle)
        lay.addLayout(bottom)
        self.apply_theme(True)
        self._label_axes()
        self._show_empty()

    def _sync_views(self) -> None:
        item = self.plot.getPlotItem()
        self.vb2.setGeometry(item.vb.sceneBoundingRect())
        self.vb2.linkedViewChanged(item.vb, self.vb2.XAxis)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.empty_label.setGeometry(0, 0, self.plot.width(), self.plot.height())

    def set_empty_text(self, text: str) -> None:
        self.empty_label.setText(text)

    def _show_empty(self) -> None:
        empty = not self._traces
        self.empty_label.setVisible(empty)
        self.empty_label.setGeometry(0, 0, self.plot.width(), self.plot.height())
        for c in self.cursors:
            c.setVisible(not empty)
        self.trigger_marker.setVisible(not empty)
        for name in ("bottom",):
            self.plot.getAxis(name).setStyle(showValues=not empty)
        self.fit_button.setEnabled(not empty)
        self.reset_button.setEnabled(not empty)
        if empty:
            self._clear_readout()

    # ---- appearance ---------------------------------------------------------------------------
    def apply_theme(self, dark: bool) -> None:
        bg, fg = _THEMES[bool(dark)]
        self._dark, self._bg, self._fg = bool(dark), bg, fg
        self.plot.setBackground(bg)
        for name in ("left", "bottom", "right"):
            ax = self.plot.getAxis(name)
            ax.setPen(fg)
            ax.setTextPen(fg)
        item = self.plot.getPlotItem()
        item.setTitle(item.titleLabel.text or None, color=fg, size="10pt")      # re-rendered in the new colour
        self.empty_label.setStyleSheet(f"color: {fg}; font-size: 13pt; background: transparent;")
        for c, colour in zip(self.cursors, CURSOR_COLOURS[self._dark]):
            c.setPen(pg.mkPen(colour, width=1))
            c.label.setColor(colour)
        self.colours = trace_colours(dark)
        self.reset_button.setStyleSheet(toggle_style(self._dark, "left"))
        self.fit_button.setStyleSheet(toggle_style(self._dark, "right"))
        self.set_emphasis(self._emphasis)
        self._label_axes()
        self._place_level_marker()
        self._style_readout_headers()

    def _label_axes(self) -> None:
        for ch, side in _AXIS.items():
            ax = self.plot.getAxis(side)
            shown = ch in self._traces
            unit = self._traces[ch].unit if shown else "V"
            ax.setStyle(showValues=shown)
            ax.setLabel(channel_label(ch, self._settings, unit=unit) if shown else "",
                        color=self.colours.get(ch, self._fg) if shown else self._fg)
            ax.setPen(pg.mkPen(self._fg))                          # the grid follows the axis pen: keep it neutral
            ax.setTextPen(pg.mkPen(self.colours.get(ch, self._fg) if shown else self._fg))
            if ch in self.curves:                                  # the trace's name follows the capture too
                self.curves[ch].opts["name"] = short_channel_label(ch, self._settings, unit=unit)
        # one horizontal grid: CH1's, or CH2's when it is alone (both sit on the same divisions)
        grid_ch = 1 if 1 in self._traces or 2 not in self._traces else 2
        self.plot.getAxis("left").setGrid(int(0.25 * 255) if grid_ch == 1 else False)
        self.plot.getAxis("right").setGrid(int(0.25 * 255) if grid_ch == 2 else False)

    def set_title(self, title: str | None) -> None:
        self.plot.setTitle(title or None, color=self._fg, size="10pt")

    def set_info(self, title: str | None = None, settings: dict | None = None) -> None:
        """Set the plot title and the reference settings used to draw it."""
        self.set_title(title)
        self.plot.getPlotItem().titleLabel.setToolTip("")
        self._settings = dict(settings or {})
        self._label_axes()
        self._place_level_marker()
        if self._traces:
            self._scale_vertical()
            self._update_readout()

    def set_capture_info(self, name: str | None, cap: Capture, panel_settings: dict | None = None,
                         *, live: bool = False) -> None:
        fluke = is_fluke_settings(panel_settings)
        title = capture_title(name, cap, panel_settings)
        if live:
            title = "Live (not saved) · " + title
        if fluke:
            settings = dict(panel_settings or {})
            for ch, trace in cap.traces.items():
                if trace.vdiv > 0:
                    settings[f":CHANnel{ch}:SCALe"] = trace.vdiv
            self.set_info(title, settings)
            self.plot.getPlotItem().titleLabel.setToolTip(f"Meter capture taken {_local_timestamp(cap)}.")
            return
        reference = panel_settings if cap.fresh is True else None
        settings = dict(reference or {})
        for ch, trace in cap.traces.items():
            if trace.vdiv > 0:
                settings[f":CHANnel{ch}:SCALe"] = trace.vdiv
        if reference:
            title += " · Panel reference"
        self.set_info(title, settings)
        if reference:
            tip = ("Coupling and trigger level are panel readings and may differ from acquisition settings. "
                   "Sample rate and V/div come from the waveform.")
        elif cap.fresh is False:
            tip = "The frame may predate the current settings. Voltage conversion uses the current channel offsets."
        elif cap.fresh is None:
            tip = "This capture file has no acquisition freshness metadata."
        else:
            return
        self.plot.getPlotItem().titleLabel.setToolTip(tip)

    def title(self) -> str:
        return self.plot.getPlotItem().titleLabel.text

    def set_emphasis(self, channel: int | None) -> None:
        """Dim every channel but `channel` (None: all at full strength), its trigger-level line included."""
        self._emphasis = channel
        for ch, curve in self.curves.items():
            colour = QColor(self.colours.get(ch, "#888888"))
            if channel is not None and ch != channel:
                colour = _blend(colour.name(), self._bg, self._dim())  # an opaque pen: overlapping strokes don't add up
            curve.setPen(pg.mkPen(colour, width=1))
        for ch, band in self.bands.items():
            fill = QColor(self.colours.get(ch, "#888888"))
            if channel is not None and ch != channel:
                fill = _blend(fill.name(), self._bg, self._dim())
            fill.setAlpha(70)                     # a pale band: the line and the other channel stay readable
            band.setBrush(pg.mkBrush(fill))
        self._colour_level()

    def _dim(self) -> float:
        return DIM if getattr(self, "_dark", True) else DIM_LIGHT

    def _colour_level(self) -> None:
        ch = self._level_ch
        if ch is None:
            return
        colour = QColor(self.colours.get(ch, "#888888"))
        if self._emphasis is not None and ch != self._emphasis:
            colour = _blend(colour.name(), self._bg, self._dim())
        self.level_marker.setPen(pg.mkPen(colour, style=Qt.DashLine, width=1))

    def _place_level_marker(self) -> None:
        level = _setting(self._settings, ":TRIGger:EDGe:LEVel")
        src = str(self._settings.get(":TRIGger:EDGe:SOURce", "")).strip()[-1:]
        mode = str(self._settings.get(":TRIGger:MODE", "EDGE")).strip().upper()
        ch = int(src) if src in ("1", "2") else None
        if self._level_view is not None:
            self._level_view.removeItem(self.level_marker)
            self._level_view = None
        self._level_ch = None
        if level is None or ch is None or ch not in self.curves or not mode.startswith("EDGE"):
            self.level_marker.hide()                    # another trigger mode: the edge level is not in use
            return
        self._level_view = self._views[ch]
        self._level_view.addItem(self.level_marker, ignoreBounds=True)
        self._level_ch = ch
        self._colour_level()
        self.level_marker.setValue(level)
        self.level_marker.show()

    # ---- data ---------------------------------------------------------------------------------
    def clear(self) -> None:
        for ch in list(self.curves):
            self._views.get(ch, self._views[1]).removeItem(self.curves.pop(ch))
        for ch in list(self.bands):
            self._views.get(ch, self._views[1]).removeItem(self.bands.pop(ch))
        self._traces = {}
        self._envelope = {}
        self._limit_time(None)
        self.plot.setTitle(None)
        self._label_axes()
        self._place_level_marker()
        self._show_empty()

    def show_capture(self, cap: Capture) -> None:
        for ch in [c for c in self.curves if c not in cap.traces]:
            curve = self.curves.pop(ch)
            self._views.get(ch, self._views[1]).removeItem(curve)
        for ch in [c for c in self.bands if c not in cap.traces]:
            band = self.bands.pop(ch)
            self._views.get(ch, self._views[1]).removeItem(band)
        new = set(cap.traces) != set(self._traces)
        self._traces = dict(cap.traces)
        self._envelope = {}
        for ch, tr in cap.traces.items():
            view = self._views.get(ch, self._views[1])
            curve = self.curves.get(ch)
            if curve is None:
                curve = pg.PlotDataItem(pen=pg.mkPen(self.colours.get(ch, "#888888"), width=1), name=f"CH{ch}")
                curve.setDownsampling(auto=True, method="peak")
                curve.setClipToView(True)
                view.addItem(curve)
                self.curves[ch] = curve
            t, v = _display_data(tr)          # decimated: the raw record is never copied here
            curve.setData(t, v, skipFiniteCheck=True)
            if tr.envelope is None:
                finite = v[np.isfinite(v)]
                if len(finite):
                    self._envelope[ch] = (float(finite.min()), float(finite.max()))
                if ch in self.bands:
                    view.removeItem(self.bands.pop(ch))
            else:
                # a min/max record: `volts` is the midpoint, so the line is the midpoint and the band around
                # it is what the instrument really saw; Fit and the axes follow the band, not the midpoint
                lo, hi = (np.asarray(a) for a in tr.envelope)
                finite_lo, finite_hi = lo[np.isfinite(lo)], hi[np.isfinite(hi)]
                if len(finite_lo) and len(finite_hi):
                    self._envelope[ch] = (float(finite_lo.min()), float(finite_hi.max()))
                band = self.bands.get(ch)
                if band is None:
                    band = pg.PlotCurveItem(pen=pg.mkPen(width=0), fillLevel="enclosed")
                    band.setZValue(-1)                  # the band behind the line, never over it
                    view.addItem(band)
                    self.bands[ch] = band
                bt, blo, bhi = _band_data(tr)
                band.setData(np.concatenate([bt, bt[::-1]]), np.concatenate([bhi, blo[::-1]]),
                             skipFiniteCheck=True)
        self.set_emphasis(self._emphasis)
        self._scale_vertical()
        if cap.traces:
            t0, t1 = _capture_span(cap.traces)
            self._limit_time(None)                      # the last capture's limits must not clip this one
            if t1 > t0:
                self.plot.setXRange(t0, t1, padding=0)
                span = t1 - t0
                if new or all(c.value() == 0.0 for c in self.cursors) or not all(
                        t0 <= c.value() <= t1 for c in self.cursors):
                    for c, f in zip(self.cursors, (-0.1, 0.1)):
                        c.setValue(f * span)
                self._limit_time((t0, t1))
        else:
            self._limit_time(None)
        self._label_axes()
        self._place_level_marker()
        self._show_empty()
        self._update_readout()

    def _scale_vertical(self) -> None:
        """Each channel on the scope's divisions (or fitted to its signal), with ticks on the divisions."""
        for ch, side in _AXIS.items():
            ax, vb, tr = self.plot.getAxis(side), self._views[ch], self._traces.get(ch)
            rng = division_range(tr, self._settings) if tr is not None and not self.fitted else None
            if tr is None:
                ax.setTicks(None)
                continue
            if rng is None:                             # fitted, or the scale is unknown
                ax.setTicks(None)
                env = self._envelope.get(ch)
                if env is None and len(tr.volts):
                    finite = tr.volts[np.isfinite(tr.volts)]
                    if len(finite):
                        env = (float(finite.min()), float(finite.max()))
                if env is not None:
                    lo, hi = env
                    pad = max((hi - lo) * 0.08, 1e-3)
                    vb.setYRange(lo - pad, hi + pad, padding=0)
                continue
            lo, hi = rng
            vdiv = (hi - lo) / (2 * DIVS)
            vb.setYRange(lo, hi, padding=0.02)
            ticks = [(lo + k * vdiv, f"{lo + k * vdiv:.4g}") for k in range(2 * DIVS + 1)]
            ax.setTicks([ticks, []])

    def _limit_time(self, span: tuple[float, float] | None) -> None:
        """Keep zoom, pan and the cursors within the captured record (None: no limits, nothing shown)."""
        if span is None or not span[1] > span[0]:
            for vb in self._views.values():
                vb.setLimits(xMin=-NO_LIMIT, xMax=NO_LIMIT, maxXRange=None)
            bounds = (None, None)
        else:
            t0, t1 = span
            for vb in self._views.values():
                vb.setLimits(xMin=t0, xMax=t1, maxXRange=t1 - t0)
            bounds = (t0, t1)
        for c in self.cursors:
            c.setBounds(bounds)

    def zoom_to(self, t0: float, t1: float) -> None:
        self.plot.setXRange(t0, t1, padding=0)

    def _full_time(self) -> None:
        if self._traces:
            t0, t1 = _capture_span(self._traces)
            self.plot.setXRange(t0, t1, padding=0)

    def _set_mode(self, fitted: bool) -> None:
        self.fitted = fitted
        (self.fit_button if fitted else self.reset_button).setChecked(True)

    def fit(self) -> None:
        """Whole capture, each channel scaled to its own signal."""
        self._set_mode(True)
        self._full_time()
        self._scale_vertical()

    def reset_view(self) -> None:
        """Whole capture on the scope's divisions."""
        self._set_mode(False)
        self._full_time()
        self._scale_vertical()

    def set_cursors(self, t1: float, t2: float) -> None:
        self.cursors[0].setValue(t1)
        self.cursors[1].setValue(t2)
        self._update_readout()

    def _value_at(self, tr: Trace, t: float) -> float | None:
        if len(tr.volts) == 0 or not math.isfinite(t) or tr.srate <= 0:
            return None
        i = int(round(t * tr.srate)) + tr.trigger_index
        if i < 0 or i >= len(tr.volts):
            return None
        val = float(tr.volts[i])
        return val if math.isfinite(val) else None

    def _make_readout_label(self, text: str, align: Qt.AlignmentFlag, *,
                            font: QFont | None = None, min_width: int = 0) -> QLabel:
        lbl = QLabel(text)
        lbl.setWordWrap(False)
        lbl.setAlignment(align)
        lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        if font is not None:
            lbl.setFont(font)
        if min_width:
            lbl.setMinimumWidth(min_width)
        return lbl

    def _clear_readout(self) -> None:
        while self._readout_grid.count():
            item = self._readout_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._readout_cols = ()
        self._readout_headers = {}
        self._readout_cells = {}
        self._readout_rows = []
        self.readout.hide()

    def _style_readout_headers(self) -> None:
        for ch, lbl in self._readout_headers.items():
            lbl.setStyleSheet(f"color: {self.colours.get(ch, self._fg)};")

    def _rebuild_readout(self, cols: tuple[tuple[int, str, str], ...]) -> None:
        self._clear_readout()
        self._readout_cols = cols
        hdr_font = self.readout.font()
        time_w = _column_width(("s", "Hz"), "Time", self._readout_value_font, hdr_font)
        col_widths = [time_w] + [_column_width((u,), _channel_header(name, u), self._readout_value_font, hdr_font)
                                 for _ch, name, u in cols]
        total_cols = 2 + len(cols)
        rows: list[list[QLabel | None]] = [[None] * total_cols for _ in range(5)]

        # Header row: Time + one per shown channel
        time_hdr = self._make_readout_label("Time", Qt.AlignRight | Qt.AlignVCenter, min_width=time_w)
        self._readout_grid.addWidget(time_hdr, 0, 1)
        rows[0][1] = time_hdr
        for idx, (ch, name, u) in enumerate(cols):
            col = 2 + idx
            hdr = self._make_readout_label(_channel_header(name, u), Qt.AlignRight | Qt.AlignVCenter,
                                           min_width=col_widths[1 + idx])
            self._readout_grid.addWidget(hdr, 0, col)
            self._readout_headers[ch] = hdr
            rows[0][col] = hdr

        # Row labels + value cells
        for r, title in enumerate(("Cursor A", "Cursor B", "Δ (B − A)", "1/Δt"), start=1):
            rlbl = self._make_readout_label(title, Qt.AlignLeft | Qt.AlignVCenter)
            self._readout_grid.addWidget(rlbl, r, 0)
            rows[r][0] = rlbl
            max_col = 2 if r == 4 else total_cols
            for c in range(1, max_col):
                cell = self._make_readout_label("", Qt.AlignRight | Qt.AlignVCenter,
                                                font=self._readout_value_font, min_width=col_widths[c - 1])
                self._readout_grid.addWidget(cell, r, c)
                self._readout_cells[(r, c)] = cell
                rows[r][c] = cell

        self._readout_rows = rows
        self._style_readout_headers()
        self.readout.show()

    def readout_text(self) -> str:
        """Plain-text table of the cursor readout, one tab-separated line per row ('' when empty)."""
        if not self._readout_rows:
            return ""
        lines = []
        for row in self._readout_rows:
            cells = ["" if w is None else w.text() for w in row]
            while cells and cells[-1] == "":
                cells.pop()
            lines.append("\t".join(cells))
        return "\n".join(lines)

    def readout_value_cells(self) -> list[QLabel]:
        """The value QLabel cells in row-major order."""
        return [self._readout_cells[k] for k in sorted(self._readout_cells)]

    def _update_readout(self, *_a) -> None:
        if not self._traces:
            self._clear_readout()
            return
        cols = tuple((ch, short_channel_label(ch, self._settings, unit=tr.unit), tr.unit)
                     for ch, tr in sorted(self._traces.items()))
        if cols != self._readout_cols:
            self._rebuild_readout(cols)
        t1, t2 = (c.value() for c in self.cursors)
        dt = t2 - t1
        self._readout_cells[(1, 1)].setText(_fmt_cursor(t1, "s"))
        self._readout_cells[(2, 1)].setText(_fmt_cursor(t2, "s"))
        self._readout_cells[(3, 1)].setText(_fmt_cursor(dt, "s"))
        self._readout_cells[(4, 1)].setText(_fmt_cursor(abs(1 / dt), "Hz") if dt else "–")
        for idx, (ch, _name, u) in enumerate(cols):
            tr = self._traces[ch]
            a, b = self._value_at(tr, t1), self._value_at(tr, t2)
            col = 2 + idx
            self._readout_cells[(1, col)].setText(_fmt_cursor(a, u))
            self._readout_cells[(2, col)].setText(_fmt_cursor(b, u))
            self._readout_cells[(3, col)].setText(_fmt_cursor(b - a, u) if a is not None and b is not None else "–")
