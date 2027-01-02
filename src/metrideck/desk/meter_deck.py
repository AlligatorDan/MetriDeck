"""Configurable live watch deck for the Meters workspace.

Provides `SparklineWidget`, `MeterTileConfig`, `MeterReadoutTile`, and `MeterWatchDeck`
along with preset layouts (`overview`, `all_channels`, `compact`, `custom`) and
per-model reading definitions for Fluke ScopeMeters and OpenLCR bridges.
"""
from __future__ import annotations

import itertools
import json
import math
from collections import Counter, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QMouseEvent, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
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
from ..instruments.fluke.setup_map_123 import READING_FUNCTIONS_123, READING_UNITS_123
from ..instruments.fluke.setup_map_190 import (
    DMM_FUNCTIONS_190,
    READING_KINDS_190,
    READING_SOURCES_190,
    parse_dmm_function_190,
    parse_reading_spec_190,
)
from ..instruments.fluke.setup_map_199c import (
    READING_KINDS_199C,
    READING_SOURCES_199C,
    parse_reading_spec_199c,
)
from ..instruments.models import MODELS, get_model
from ..instruments.registry import HANTEK, InstrumentConfig
from ..units import format_eng
from .. import colours
from .status import instrument_view, view as scope_status_view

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
    "s": "s",
}

_HANTEK_METRICS: list[tuple[str, str, str, str]] = [
    ("vrms", "RMS (Vrms)", "Vrms", "V"),
    ("vpp", "Peak-to-Peak (Vpp)", "Vpp", "V"),
    ("vavg", "Average (Vavg)", "Vavg", "V"),
    ("vmax", "Maximum (Vmax)", "Vmax", "V"),
    ("vmin", "Minimum (Vmin)", "Vmin", "V"),
    ("freq", "Frequency", "Freq", "Hz"),
    ("period", "Period", "Period", "s"),
    ("duty", "Duty Cycle", "Duty", "%"),
    ("rise", "Rise Time", "Rise", "s"),
    ("fall", "Fall Time", "Fall", "s"),
]

_HANTEK_READINGS: list[tuple[str, str]] = [
    (f"ch{ch}.{key}", f"CH{ch} {label}")
    for ch in (1, 2)
    for key, label, _short, _unit in _HANTEK_METRICS
]

_HANTEK_UNITS: dict[str, str] = {
    f"ch{ch}.{key}": unit
    for ch in (1, 2)
    for key, _label, _short, unit in _HANTEK_METRICS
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
    "DMM": "DMM",
    "DMM.rel": "DMM (Rel)",
    "primary": "Primary",
    "secondary": "Secondary",
    "z": "|Z|",
    "theta": "θ",
    **{
        f"ch{ch}.{key}": f"CH{ch} {short}"
        for ch in (1, 2)
        for key, _label, short, _unit in _HANTEK_METRICS
    },
}

_LAYOUT_DATA_PREFIX = "layout:"
TREND_MODES: tuple[str, ...] = ("relative", "absolute")
DECK_MAX_HEIGHT = 270
_MISSING = "–"


def _is_meter_model(model: str) -> bool:
    if model in PROFILES or model == "openlcr":
        return True
    desc = get_model(model)
    if desc is None or "waveform_source" in desc.capabilities and not desc.has_multimeter:
        return False
    return bool(desc.capabilities & {"scalar_meter", "power_stimulus", "electronic_load"})


def _is_tile_source_model(model: str) -> bool:
    return _is_meter_model(model) or model == HANTEK.model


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
    measurement: str | None = None
    trend_mode: str | None = None

    def to_dict(self) -> dict[str, str]:
        data: dict[str, str] = {"instrument": self.instrument, "reading": self.reading}
        if self.label is not None:
            data["label"] = self.label
        if self.measurement is not None:
            data["measurement"] = self.measurement
        if self.trend_mode in TREND_MODES:
            data["trend_mode"] = self.trend_mode
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MeterTileConfig:
        instrument = str(data.get("instrument") or "").strip()
        reading = str(data.get("reading") or "").strip()
        if not instrument or not reading:
            raise ValueError(f"invalid MeterTileConfig payload: {data!r}")
        raw_label = data.get("label")
        label = str(raw_label) if raw_label is not None and str(raw_label) != "" else None
        raw_meas = data.get("measurement")
        measurement = str(raw_meas).strip() if raw_meas is not None and str(raw_meas).strip() != "" else None
        raw_trend = data.get("trend_mode")
        trend_s = str(raw_trend).strip().lower() if raw_trend is not None else ""
        trend_mode = trend_s if trend_s in TREND_MODES else None
        return cls(
            instrument=instrument,
            reading=reading,
            label=label,
            measurement=measurement,
            trend_mode=trend_mode,
        )


def validate_deck_tiles(
    tiles: list[MeterTileConfig],
    configs: Mapping[str, InstrumentConfig],
) -> tuple[list[str], set[int]]:
    """Validate simultaneous measurement requests across ScopeMeter watch tiles.

    Returns `(messages, conflicting_tile_indices)` explaining any hardware limit or slot conflict:
    - Fluke 120 family: 1 primary reading function per input channel (`A`, `B`); `A.sub`/`B.sub` are read-only.
    - Fluke 190C family: at most 2 simultaneous reading display slots (`R1`, `R2`), 1 measurement per slot.
    - Fluke 190 Series II: remote measurement function setup is unmapped (must be chosen on front panel).
    """
    messages: list[str] = []
    conflicts: set[int] = set()
    by_instrument: dict[str, list[tuple[int, MeterTileConfig]]] = {}
    for idx, tile in enumerate(tiles):
        by_instrument.setdefault(tile.instrument, []).append((idx, tile))

    for ident, items in by_instrument.items():
        cfg = configs.get(ident)
        if cfg is None or cfg.model not in PROFILES:
            continue
        profile = PROFILES[cfg.model]
        desc = get_model(cfg.model)
        meter_name = desc.display_name if desc is not None else ident

        if profile.setup_map == "123":
            by_channel: dict[str, list[tuple[int, str]]] = {}
            for idx, tile in items:
                if not tile.measurement:
                    continue
                if tile.reading in ("A.sub", "B.sub"):
                    conflicts.add(idx)
                    messages.append(
                        f"{meter_name}: {tile.reading} is managed by the meter; "
                        "select CH A (main) or CH B (main) to configure the measurement function."
                    )
                    continue
                ch = "A" if tile.reading.startswith("A") else "B"
                by_channel.setdefault(ch, []).append((idx, tile.measurement))
            for ch, entries in by_channel.items():
                distinct = list(dict.fromkeys(meas for _i, meas in entries))
                if len(distinct) > 1:
                    other = "B" if ch == "A" else "A"
                    for i, _m in entries:
                        conflicts.add(i)
                    messages.append(
                        f"{meter_name}: Channel {ch} can only measure one function at a time "
                        f"(requested: {', '.join(distinct)}). Match both tiles or move one to Channel {other}."
                    )
        elif profile.setup_map in ("199c", "190-2ch"):
            slots_tuple = SLOTS_199C if profile.setup_map == "199c" else SLOTS_190_2CH
            parser = parse_reading_spec_199c if profile.setup_map == "199c" else parse_reading_spec_190
            by_slot: dict[str, list[tuple[int, str]]] = {}
            all_requested: list[tuple[int, str]] = []
            dmm_tiles: list[tuple[int, str | None]] = []
            for idx, tile in items:
                dmm_fn = _parse_dmm_tile_spec(tile.measurement) if profile.setup_map == "190-2ch" else None
                if tile.reading == "DMM" or dmm_fn is not None:
                    dmm_tiles.append((idx, dmm_fn))
                    continue
                if not tile.measurement:
                    continue
                try:
                    src, kind = parser(tile.measurement)
                    spec = "off" if kind == "off" else f"{src} · {kind}"
                except ValueError:
                    spec = tile.measurement
                by_slot.setdefault(tile.reading, []).append((idx, spec))
                all_requested.append((idx, spec))
            if dmm_tiles:
                if all_requested:
                    for i, _fn in dmm_tiles:
                        conflicts.add(i)
                    for i, _s in all_requested:
                        conflicts.add(i)
                    messages.append(
                        f"{meter_name}: dedicated 4 mm DMM mode and Scope readings (R1–R4) are mutually "
                        "exclusive on the meter. Use either DMM or Scope tiles for this meter."
                    )
                    continue
                distinct_dmm = list(dict.fromkeys(fn for _i, fn in dmm_tiles if fn is not None))
                if len(distinct_dmm) > 1:
                    for i, _fn in dmm_tiles:
                        conflicts.add(i)
                    messages.append(
                        f"{meter_name}: dedicated 4 mm DMM can only measure one function at a time "
                        f"(requested: {', '.join(distinct_dmm)})."
                    )
                    continue
            all_distinct = list(dict.fromkeys(spec for _i, spec in all_requested))
            if len(all_distinct) > len(slots_tuple):
                for i, _s in all_requested:
                    conflicts.add(i)
                slot_list = " and ".join(slots_tuple) if len(slots_tuple) == 2 else ", ".join(slots_tuple)
                messages.append(
                    f"{meter_name} can show at most {len(slots_tuple)} different readings at once (Display {slot_list}), "
                    f"but its tiles ask for {len(all_distinct)}: {', '.join(all_distinct)}. "
                    "Remove a tile or switch it to a reading another tile already shows; "
                    "the meter is left as it is until then."
                )
                continue
            for slot, entries in by_slot.items():
                distinct = list(dict.fromkeys(spec for _i, spec in entries))
                if len(distinct) > 1:
                    other = next((s for s in slots_tuple if s != slot), slots_tuple[0])
                    for i, _s in entries:
                        conflicts.add(i)
                    messages.append(
                        f"{meter_name}: Display {slot} can only show one measurement at a time "
                        f"(requested: {', '.join(distinct)}). Assign one tile to Display {other} or match them."
                    )
        else:
            flagged = [idx for idx, tile in items if tile.measurement]
            if flagged:
                conflicts.update(flagged)
                messages.append(
                    f"{meter_name}: remote measurement configuration is not mapped for this model; "
                    "select the measurement on the meter front panel."
                )

    return messages, conflicts


def _clear_menu(menu: QMenu) -> None:
    """Empty a menu that is rebuilt on every open. `QMenu.clear()` drops a submenu's entry but not the submenu,
    which `addMenu(title)` made a child of the menu, so without this every open would leave its submenus
    behind for the life of the deck."""
    for sub in menu.findChildren(QMenu, options=Qt.FindDirectChildrenOnly):
        sub.deleteLater()
    menu.clear()


SLOTS_199C: tuple[str, str] = ("R1", "R2")
SLOTS_190_2CH: tuple[str, str, str, str] = ("R1", "R2", "R3", "R4")


def _parse_dmm_tile_spec(measurement: str | None) -> str | None:
    """Parse a 190-2ch tile DMM spec (`"DMM · Ohms"`, `"DMM:Diode"`, etc.) into canonical function name, or None."""
    if not measurement:
        return None
    text = str(measurement).strip()
    for prefix in ("DMM · ", "DMM·", "DMM:", "DMM "):
        if text.upper().startswith(prefix.upper()):
            tail = text[len(prefix):].strip()
            if tail:
                return parse_dmm_function_190(tail)
    return None


def spec_199c(measurement: str) -> str:
    """Normalise a 199C reading request to its `"A · V rms"` form; raises ValueError if it names no known reading."""
    src, kind = parse_reading_spec_199c(measurement)
    return f"{src} · {kind}"


def _spec_for_setup_map(setup_map: str | None, measurement: str) -> str:
    if setup_map == "190-2ch":
        src, kind = parse_reading_spec_190(measurement)
        return "off" if kind == "off" else f"{src} · {kind}"
    return spec_199c(measurement)


def plan_slots_199c(
    tiles: Sequence[MeterTileConfig],
    instrument_id: str,
    live_slots: Mapping[str, tuple[str, str] | None] | None = None,
    *,
    slots: tuple[str, ...] = SLOTS_199C,
    setup_map: str = "199c",
) -> dict[str, str] | None:
    """Choose the display slot (`R1`/`R2` on 199C, `R1`..`R4` on 190-2ch) for each reading `instrument_id`'s
    tiles ask for.

    Tiles asking for the same reading share its slot. Of the possible plans the cheapest wins: a slot that
    already shows a reading keeps it (no meter write), a slot watched by an "as configured" tile is left
    alone where it can be, and a tile keeps its slot where it can.

    Returns `{spec: slot}` (`{}` when no tile asks for a reading), or None when the tiles ask for more
    different readings than the meter has displays.
    """
    requested: list[tuple[str, str]] = []
    watchers: Counter[str] = Counter()
    for tile in tiles:
        if tile.instrument != instrument_id:
            continue
        if tile.reading == "DMM" or (setup_map == "190-2ch" and _parse_dmm_tile_spec(tile.measurement) is not None):
            continue
        if tile.measurement:
            try:
                requested.append((_spec_for_setup_map(setup_map, tile.measurement), tile.reading))
            except ValueError:
                continue  # validate_deck_tiles reports it; it takes no slot
        elif tile.reading in slots:
            watchers[tile.reading] += 1
    specs = list(dict.fromkeys(spec for spec, _slot in requested))
    if len(specs) > len(slots):
        return None
    live = {slot: f"{pair[0]} · {pair[1]}" for slot, pair in (live_slots or {}).items() if pair}

    def cost(plan: dict[str, str]) -> int:
        total = 0
        for spec, slot in plan.items():
            if live.get(slot) != spec:
                total += 10 + 3 * watchers[slot]  # a meter write, which also changes what watchers show
        return total + sum(1 for spec, slot in requested if plan[spec] != slot)

    plans = (dict(zip(specs, order)) for order in itertools.permutations(slots, len(specs)))
    return min(plans, key=cost)


def _short_title(reading: str, config: InstrumentConfig | None) -> str:
    desc = get_model(config.model) if config is not None else None
    if desc is not None and desc.has_multimeter:
        return "DMM"                        # (as the one of a Fluke 190)
    return _SHORT_TITLES.get(reading, reading)


def _selector_label(
    tile_cfg: MeterTileConfig,
    configs: Mapping[str, InstrumentConfig],
    live_measurement: str | None = None,
) -> str:
    cfg = configs.get(tile_cfg.instrument)
    if cfg is None and tile_cfg.instrument == HANTEK.id:
        cfg = HANTEK
    base = _short_title(tile_cfg.reading, cfg)
    if cfg is not None and cfg.model in PROFILES:
        meas = tile_cfg.measurement or live_measurement
        if meas:
            if tile_cfg.reading == "DMM" and meas.upper().startswith("DMM"):
                return meas
            return f"{base} · {meas}"
    return base


def available_readings_for(config: InstrumentConfig) -> list[tuple[str, str]]:
    """Return `(reading_key, human_label)` choices for a meter or Hantek oscilloscope tile source."""
    desc = get_model(config.model)
    if desc is None or not _is_tile_source_model(config.model):
        return []
    if config.model == HANTEK.model:
        return list(_HANTEK_READINGS)
    if config.model == "openlcr":
        return list(_OPENLCR_READINGS)
    if "A.main" in desc.readings:
        return list(_FLUKE_120_READINGS)
    if "R1" in desc.readings:
        choices = [(slot, f"Display {slot}") for slot in desc.readings]
        profile = PROFILES.get(config.model)
        if profile is not None and profile.setup_map == "190-2ch":
            choices.append(("DMM", "Multimeter (4 mm DMM)"))
        return choices
    if desc.has_multimeter:
        return [("primary", "Multimeter")]
    return [(reading, reading) for reading in desc.readings]


def default_tiles_for(configs: list[InstrumentConfig], preset: str) -> list[MeterTileConfig]:
    """Build default tile configurations for `configs` under `preset`."""
    tiles: list[MeterTileConfig] = []
    expanded = preset == "all_channels"
    for config in configs:
        desc = get_model(config.model)
        if desc is None or not _is_meter_model(config.model):
            continue
        if config.model == "openlcr":
            keys = ("primary", "secondary") if expanded else ("primary",)
        elif "A.main" in desc.readings:
            keys = ("A.main", "B.main") if expanded else ("A.main",)
        elif "R1" in desc.readings:
            keys = desc.readings if expanded else ("R1",)
        elif desc.has_multimeter:
            keys = ("primary",)
        else:
            keys = desc.readings[:2] if expanded else desc.readings[:1]
        for key in keys:
            tiles.append(MeterTileConfig(instrument=config.id, reading=key))
    return tiles


def _tile_title(tile_cfg: MeterTileConfig, configs: Mapping[str, InstrumentConfig]) -> str:
    if tile_cfg.label:
        return tile_cfg.label
    config = configs.get(tile_cfg.instrument)
    if config is None and tile_cfg.instrument == HANTEK.id:
        config = HANTEK
    desc = get_model(config.model) if config is not None else None
    if desc is not None:
        meter_name = desc.display_name
    else:
        meter_name = tile_cfg.instrument
    if config is not None and any(c.model == config.model and c.id != config.id for c in configs.values()):
        meter_name = f"{meter_name} ({config.id})"          # there are two of them
    short = _short_title(tile_cfg.reading, config)
    return f"{meter_name} · {short}"


def _trace_metric(trace: object, metric: str) -> float | None:
    if trace is None:
        return None
    fn_name = {
        "vrms": "rms",
        "vpp": "vpp",
        "vavg": "mean",
        "vmax": "vmax",
        "vmin": "vmin",
        "freq": "freq",
        "period": "period",
        "duty": "duty",
        "rise": "rise_time",
        "fall": "fall_time",
    }.get(metric)
    if fn_name is None:
        return None
    fn = getattr(trace, fn_name, None)
    if fn is None:
        return None
    try:
        val = fn()
    except Exception:  # noqa: BLE001 - unusable/flat trace returns None cleanly
        return None
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


class SparklineWidget(QWidget):
    """Lightweight QPainter strip of the last values. The minimum, average and maximum are those of all values since
    `clear`, not only of the ones that are drawn."""

    def __init__(
        self,
        max_samples: int = 60,
        *,
        accent_key: str = "ch2",
        trend_mode: str = "relative",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._max_samples = max(2, int(max_samples))
        self._accent_key = accent_key
        self._dark = True
        self._trend_mode = trend_mode if trend_mode in TREND_MODES else "relative"
        self._unit: str | None = None
        self._samples: deque[float | None] = deque(maxlen=self._max_samples)
        self.min_val: float | None = None
        self.avg_val: float | None = None
        self.max_val: float | None = None
        self._count = 0                         # so many values are in these three
        self.setMinimumHeight(34)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def sizeHint(self) -> QSize:
        return QSize(140, 38)

    def samples(self) -> list[float | None]:
        return list(self._samples)

    def trend_mode(self) -> str:
        return self._trend_mode

    def set_trend_mode(self, mode: str) -> None:
        norm = str(mode or "").strip().lower()
        target = norm if norm in TREND_MODES else "relative"
        if target != self._trend_mode:
            self._trend_mode = target
            self.update()

    def set_unit(self, unit: str | None) -> None:
        clean = None if unit is None else str(unit).strip()
        if clean != self._unit:
            self._unit = clean
            if self._trend_mode == "absolute":
                self.update()

    def scale_bounds(self) -> tuple[float, float] | None:
        """`(y_min, y_max)` of what is drawn, under the active trend mode (`relative` or `absolute`)."""
        drawn = [v for v in self._samples if v is not None]
        if not drawn:
            return None
        lo, hi = min(drawn), max(drawn)
        if self._trend_mode == "absolute":
            return min(0.0, lo), max(100.0 if self._unit == "%" else 0.0, hi)
        return lo, hi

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
        if val is not None:
            self._count += 1
            self.min_val = val if self.min_val is None else min(self.min_val, val)
            self.max_val = val if self.max_val is None else max(self.max_val, val)
            self.avg_val = val if self.avg_val is None else self.avg_val + (val - self.avg_val) / self._count
        self.update()

    def stats(self) -> tuple[int, float | None, float | None, float | None]:
        return self._count, self.min_val, self.avg_val, self.max_val

    def restore(self, samples: Iterable[float | None], stats: tuple) -> None:
        """`samples` and `stats` of another strip for the same reading."""
        self._samples.clear()
        self._samples.extend(samples)
        self._count, self.min_val, self.avg_val, self.max_val = stats
        self.update()

    def clear(self) -> None:
        self.restore((), (0, None, None, None))

    def apply_theme(self, dark: bool) -> None:
        self._dark = bool(dark)
        self.update()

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

        bounds = self.scale_bounds()
        if bounds is None or not self._samples:
            painter.end()
            return

        lo, hi = bounds
        span = hi - lo

        def y_for(val: float) -> float:
            if span <= 0.0:
                return plot.bottom() if self._trend_mode == "absolute" else plot.center().y()
            frac = (val - lo) / span
            return plot.bottom() - frac * plot.height()

        if self._trend_mode == "absolute" and lo < 0.0 < hi:
            zero_color = QColor(colours.muted(self._dark))
            zero_color.setAlpha(170)
            painter.setPen(QPen(zero_color, 1.0, Qt.PenStyle.DotLine))
            zy = y_for(0.0)
            painter.drawLine(QPointF(plot.left(), zy), QPointF(plot.right(), zy))

        n = len(self._samples)
        accent = QColor(colours.trace(self._accent_key, self._dark))
        pen = QPen(accent, 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)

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
    tile_activated = Signal(object)   # this tile's MeterTileConfig, on the same click as `activated`
    remove_requested = Signal(object)
    move_requested = Signal(object, int)
    trend_mode_toggled = Signal(object, str)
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
        trend_mode: str = "relative",
        selector_text: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._title = title
        self._dark = bool(dark)
        self._compact = bool(compact)
        self._active = False
        self._status_color = "green"
        self._trend_mode = trend_mode if trend_mode in TREND_MODES else "relative"
        self._conflict_text = ""
        self._last_value: float | None = None
        self._last_unit: str | None = None
        self._stats_unit: str | None = None     # of what the minimum, average and maximum are
        self._badge = ""
        self._secondary = ""
        self._reading_menu_builder: Any = None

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

        self.trend_mode_button = QToolButton()
        self.trend_mode_button.setCursor(Qt.PointingHandCursor)
        self.trend_mode_button.setFixedHeight(20)
        self.trend_mode_button.clicked.connect(self._toggle_trend_mode)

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

        self._reading_menu = QMenu(self)
        self._reading_menu.aboutToShow.connect(self._populate_reading_menu)
        self.reading_button = QToolButton()
        self.reading_button.setText(selector_text or _SHORT_TITLES.get(config.reading, config.reading))
        self.reading_button.setToolTip("Change what measurement this tile reads")
        self.reading_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.reading_button.setMenu(self._reading_menu)
        self.reading_button.setCursor(Qt.PointingHandCursor)
        self.reading_button.setFixedHeight(22)

        self.secondary_label = QLabel()
        self.secondary_label.setTextFormat(Qt.PlainText)
        self.secondary_label.hide()

        self.stats_label = QLabel(f"min {_MISSING} · avg {_MISSING} · max {_MISSING}")
        self.stats_label.setTextFormat(Qt.PlainText)

        self.sparkline = SparklineWidget(trend_mode=self._trend_mode, parent=self)
        self.resize_grip = _RowResizeGrip(self)
        self.resize_grip.delta_moved.connect(lambda dy: self.row_resize_delta.emit(self.config, dy))
        self.resize_grip.drag_finished.connect(self.row_resize_finished)
        self.resize_grip.reset_requested.connect(lambda: self.row_resize_reset.emit(self.config))

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(4)
        header.addWidget(self.status_dot)
        header.addWidget(self.title_label, 1)
        header.addWidget(self.trend_mode_button)
        header.addWidget(self.reset_button)
        header.addWidget(self.move_left_button)
        header.addWidget(self.move_right_button)
        header.addWidget(self.remove_button)

        value_row = QHBoxLayout()
        value_row.setContentsMargins(0, 0, 0, 0)
        value_row.setSpacing(6)
        value_row.addWidget(self.value_label, 1)
        value_row.addWidget(self.reading_button, 0, Qt.AlignRight | Qt.AlignVCenter)

        stats_row = QHBoxLayout()
        stats_row.setContentsMargins(0, 0, 0, 0)
        stats_row.setSpacing(6)
        stats_row.addWidget(self.stats_label, 1)
        stats_row.addWidget(self.badge_label, 0, Qt.AlignRight | Qt.AlignVCenter)

        body = QVBoxLayout(self)
        body.setSpacing(3)
        self._body_layout = body
        body.addLayout(header)
        body.addLayout(value_row)
        body.addWidget(self.secondary_label)
        body.addLayout(stats_row)
        body.addWidget(self.sparkline, 1)
        body.addWidget(self.resize_grip)

        self._sync_trend_button()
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

    def set_selector_text(self, text: str) -> None:
        self.reading_button.setText(text)

    def set_reading_menu_builder(self, builder: Any) -> None:
        self._reading_menu_builder = builder

    def _populate_reading_menu(self) -> None:
        _clear_menu(self._reading_menu)
        if callable(self._reading_menu_builder):
            self._reading_menu_builder(self.config, self._reading_menu)

    def trend_mode(self) -> str:
        return self._trend_mode

    def set_trend_mode(self, mode: str) -> None:
        norm = str(mode or "").strip().lower()
        target = norm if norm in TREND_MODES else "relative"
        self._trend_mode = target
        self.sparkline.set_trend_mode(target)
        self._sync_trend_button()
        self._paint_styles()

    def _toggle_trend_mode(self) -> None:
        next_mode = "absolute" if self._trend_mode == "relative" else "relative"
        self.set_trend_mode(next_mode)
        self.trend_mode_toggled.emit(self.config, next_mode)

    def _sync_trend_button(self) -> None:
        is_abs = self._trend_mode == "absolute"
        self.trend_mode_button.setText("Zero" if is_abs else "Fit")
        self.trend_mode_button.setToolTip(
            "The trend line is drawn from zero. Click to fit it to its lowest and highest value"
            if is_abs
            else "The trend line is fitted to its lowest and highest value. Click to draw it from zero"
        )

    def set_conflict(self, reason: str) -> None:
        clean = str(reason or "").strip()
        if clean != self._conflict_text:
            self._conflict_text = clean
            self.setToolTip(clean)
            self.reading_button.setToolTip(clean or "Change what measurement this tile reads")
            self._paint_styles()

    def snapshot_live_state(self) -> dict[str, Any]:
        return {
            "samples": self.sparkline.samples(),
            "stats": self.sparkline.stats(),
            "last_value": self._last_value,
            "last_unit": self._last_unit,
            "badge": self._badge,
            "secondary": self._secondary,
        }

    def restore_live_state(self, state: Mapping[str, Any]) -> None:
        unit = state.get("last_unit")
        self._last_unit = self._stats_unit = unit
        self._last_value = state.get("last_value")
        self.sparkline.set_unit(unit)
        self.sparkline.restore(state["samples"], state["stats"])
        self.value_label.setText(format_reading_value(self._last_value, unit))
        self._refresh_stats_text(unit)
        self._badge = str(state.get("badge") or "")
        self.badge_label.setText(self._badge)
        self.badge_label.setVisible(bool(self._badge))
        self._secondary = str(state.get("secondary") or "")
        self.secondary_label.setText(self._secondary)
        self.secondary_label.setVisible(bool(self._secondary))

    def update_reading(
        self,
        value: float | None,
        *,
        unit: str | None = None,
        badge: str | None = None,
        secondary: str | None = None,
    ) -> None:
        if unit is not None and self._stats_unit not in (None, unit):
            self.sparkline.clear()                      # volts and ohms have no common minimum
        self._stats_unit = unit if unit is not None else self._stats_unit
        self._last_value = value
        self._last_unit = unit
        self.value_label.setText(format_reading_value(value, unit))
        self.sparkline.set_unit(unit)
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

    def mark_old(self, why: str = "") -> None:
        """The value is the last one that was read, and nobody reads it any more: say so until the next one.
        `why` is a short reason; a tile that never had a value shows it alone."""
        # "OPEN" and the like are claims about now, too; a reason shown before is not
        old = self._last_value is not None or (self._badge and not why)
        badge = " · ".join(filter(None, ("LAST VALUE" if old else "", why)))
        if badge:
            self._badge = badge
            self.badge_label.setText(badge)
            self.badge_label.setVisible(True)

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
        self.trend_mode_button.setVisible(not self._compact)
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
        amber = colours.trace("amber", self._dark)
        if self._conflict_text:
            border_col = amber
            border_px = 2
        elif self._active:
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

        is_abs = self._trend_mode == "absolute"
        if is_abs:
            chip_bg = colours.blend(colours.CAPTURE_FILL, bg, 0.25)
            chip_border = colours.CAPTURE_FILL
            chip_fg = "#ffffff" if self._dark else "#0c2d5c"
        else:
            chip_bg = "#323238" if self._dark else "#eceef2"
            chip_border = "#4a4a54" if self._dark else "#c8cbd4"
            chip_fg = "#cfd3dc" if self._dark else "#333842"
        self.trend_mode_button.setStyleSheet(
            f"QToolButton {{ background: {chip_bg}; color: {chip_fg}; border: 1px solid {chip_border}; "
            f"border-radius: 4px; padding: 0px 5px; font-size: 10px; font-weight: bold; }}"
        )

        sel_bg = colours.blend(amber, bg, 0.18) if self._conflict_text else ("#303038" if self._dark else "#eef0f5")
        sel_border = amber if self._conflict_text else ("#4a4a54" if self._dark else "#c4c8d4")
        sel_fg = fg
        self.reading_button.setStyleSheet(
            f"QToolButton {{ background: {sel_bg}; color: {sel_fg}; border: 1px solid {sel_border}; "
            f"border-radius: 4px; padding: 1px 16px 1px 7px; font-size: 11px; }}"
            f"QToolButton::menu-indicator {{ subcontrol-position: right center; right: 4px; }}"
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self.activated.emit(self.config.instrument)
            self.tile_activated.emit(self.config)
        super().mousePressEvent(event)


class MeterWatchDeck(QWidget):
    """Top watch deck of configurable readout tiles with presets, column selector, and persistence."""

    instrument_selected = Signal(str)
    tile_selected = Signal(object)          # the clicked tile's MeterTileConfig (after instrument_selected)
    live_all_toggled = Signal(bool)
    add_meter_requested = Signal()
    capture_all_requested = Signal()
    collapsed_changed = Signal(bool)
    layout_recalled = Signal()
    layout_changed = Signal(dict)
    tile_measurement_selected = Signal(object)
    conflicts_changed = Signal(list)

    def __init__(
        self,
        configs: list[InstrumentConfig] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._configs_list: list[InstrumentConfig] = []
        self._models_seen: dict[str, str] = {}
        self._configs: dict[str, InstrumentConfig] = {}
        self._tiles: list[MeterTileConfig] = []
        # Custom-layout tiles for an instrument not in the list (yet): kept out of sight with their place in
        # the layout, saved with it, and shown again when the instrument appears (review finding 11)
        self._parked_tiles: list[tuple[int, MeterTileConfig]] = []
        self._tile_widgets: list[MeterReadoutTile] = []
        self._preset = "overview"
        self._columns: str | int = "auto"
        self._trend_mode = "relative"
        self._live_state = "idle"
        self._collapsed = False
        self._saved_height: int | None = None
        self._row_heights: dict[int, int] = {}
        self._saved_layouts: dict[str, dict[str, Any]] = {}
        self._active_layout: str | None = None
        self._dark = True
        self._active_instrument: str | None = None
        self._status: dict | None = None
        self._me_pid = 0
        self._last_auto_cols = 0
        self._fluke_settings: dict[str, dict[str, str]] = {}
        self._fluke_slots: dict[str, dict[str, tuple[str, str] | None]] = {}
        self._conflict_messages: list[str] = []
        self._conflict_indices: set[int] = set()
        self._runtime_notices: dict[str, str] = {}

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

        self._layouts_menu = QMenu(self)
        self._layouts_menu.aboutToShow.connect(self._rebuild_layouts_menu)
        self.layouts_button = QPushButton("Layouts")
        self.layouts_button.setToolTip("Save, recall, delete, import, or export named watch-deck tile layouts")
        self.layouts_button.setMenu(self._layouts_menu)

        self.trend_mode_button = QPushButton("Trend: Fit")
        self.trend_mode_button.setCheckable(True)
        self.trend_mode_button.setToolTip(
            "How the trend lines of all tiles are drawn: fitted to their lowest and highest value, or from zero"
        )

        self.reset_stats_button = QPushButton("Reset stats")
        self.reset_stats_button.setToolTip("Reset min / avg / max and sparkline history for all watch-deck tiles")

        self.live_all_button = QPushButton("Live All")
        self.live_all_button.setCheckable(True)

        self.add_meter_button = QPushButton("+ Add meter")
        self.capture_all_button = QPushButton("Capture all")

        self.collapse_button = QPushButton("Hide Tiles")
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
        toolbar.addWidget(self.layouts_button)
        toolbar.addStretch(1)
        toolbar.addWidget(self.trend_mode_button)
        toolbar.addWidget(self.reset_stats_button)
        toolbar.addWidget(self.live_all_button)
        toolbar.addWidget(self.add_meter_button)
        toolbar.addWidget(self.capture_all_button)
        toolbar.addWidget(self.collapse_button)

        self.notice_frame = QFrame(self)
        self.notice_frame.setFrameShape(QFrame.StyledPanel)
        self.notice_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        notice_layout = QHBoxLayout(self.notice_frame)
        notice_layout.setContentsMargins(8, 4, 6, 4)
        notice_layout.setSpacing(6)
        self.notice_label = QLabel()
        self.notice_label.setTextFormat(Qt.PlainText)
        self.notice_label.setWordWrap(True)
        self.notice_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.notice_dismiss_button = QToolButton()
        self.notice_dismiss_button.setText("×")
        self.notice_dismiss_button.setToolTip("Dismiss meter notice")
        self.notice_dismiss_button.setAutoRaise(True)
        self.notice_dismiss_button.setFixedSize(20, 20)
        self.notice_dismiss_button.clicked.connect(self.clear_runtime_notices)
        notice_layout.addWidget(self.notice_label, 1)
        notice_layout.addWidget(self.notice_dismiss_button, 0, Qt.AlignTop)
        self.notice_frame.hide()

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
        root.addWidget(self.notice_frame)
        root.addWidget(self._grid_scroll, 1)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self._grid_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self.preset_combo.currentIndexChanged.connect(self._on_preset_combo)
        self.columns_combo.currentIndexChanged.connect(self._on_columns_combo)
        self.trend_mode_button.clicked.connect(self._on_trend_mode_clicked)
        self.reset_stats_button.clicked.connect(self.reset_all_stats)
        self.live_all_button.toggled.connect(self.live_all_toggled)
        self.add_meter_button.clicked.connect(self.add_meter_requested)
        self.capture_all_button.clicked.connect(self.capture_all_requested)
        self.collapse_button.toggled.connect(self.set_collapsed)

        self._paint_live_all_button()
        self._paint_notice_banner()

        if configs is not None:
            self.set_instruments(configs)
        else:
            self._rebuild_add_tile_menu()
            self._sync_toolbar_controls()
            self._rebuild_tiles()

    # ---- state queries ---------------------------------------------------------------------------
    def instruments(self) -> list[InstrumentConfig]:
        return list(self._configs_list)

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

    def trend_mode(self) -> str:
        return self._trend_mode

    def live_state(self) -> str:
        return self._live_state

    def conflict_messages(self) -> list[str]:
        return list(self._conflict_messages)

    def _setup_map_of(self, instrument_id: str) -> str | None:
        cfg = self._configs.get(instrument_id)
        return PROFILES[cfg.model].setup_map if (cfg is not None and cfg.model in PROFILES) else None

    def _is_199c(self, instrument_id: str) -> bool:
        return self._setup_map_of(instrument_id) in ("199c", "190-2ch")

    def has_conflict_for(self, instrument_id: str) -> bool:
        return any(
            idx in self._conflict_indices and self._tiles[idx].instrument == instrument_id
            for idx in range(len(self._tiles))
        )

    def set_live_state(self, state: str) -> None:
        """Update Live All button state: `"idle"` (`Live All`), `"live"` (`Live · Pause`), `"paused"` (`Paused · Resume`)."""
        norm = state if state in ("idle", "live", "paused") else "idle"
        self._live_state = norm
        self.live_all_button.blockSignals(True)
        self.live_all_button.setChecked(norm == "live")
        if norm == "live":
            self.live_all_button.setText("Live · Pause")
            self.live_all_button.setToolTip("Live polling active — click to pause")
        elif norm == "paused":
            self.live_all_button.setText("Paused · Resume")
            self.live_all_button.setToolTip("Live polling paused — click to resume")
        else:
            self.live_all_button.setText("Live All")
            self.live_all_button.setToolTip("Start live reading polling for all tiles in the watch deck")
        self.live_all_button.blockSignals(False)
        self._paint_live_all_button()

    def set_trend_mode(self, mode: str, *, emit: bool = True) -> None:
        """Switch deck trend scaling between `"relative"` (min–max) and `"absolute"` (zero-anchored)."""
        norm = str(mode or "").strip().lower()
        target = norm if norm in TREND_MODES else "relative"
        self._trend_mode = target
        self._tiles = [replace(t, trend_mode=None) for t in self._tiles]
        self._parked_tiles = [(i, replace(t, trend_mode=None)) for i, t in self._parked_tiles]
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            widget.config = tile_cfg
            widget.set_trend_mode(target)
        self._sync_toolbar_controls()
        if emit:
            self.layout_changed.emit(self.export_state())

    def set_runtime_notice(self, key: str, message: str | None) -> None:
        """Show or clear a hardware/configuration notice (e.g. 199C AUTO mode refusal) in the deck banner."""
        clean = str(message or "").strip()
        key = str(key)
        if self._runtime_notices.get(key) == (clean or None):
            return                          # unchanged (every Hantek frame clears its notice): no repaint
        if clean:
            self._runtime_notices[key] = clean
        else:
            self._runtime_notices.pop(key, None)
        self._paint_notice_banner()

    def runtime_notice(self, key: str) -> str | None:
        return self._runtime_notices.get(str(key))

    def clear_runtime_notices(self) -> None:
        if self._runtime_notices:
            self._runtime_notices.clear()
            self._paint_notice_banner()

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
        notice_h = (self.notice_frame.sizeHint().height() + 6) if not self.notice_frame.isHidden() else 0
        if not self._tile_widgets:
            return bar_h + notice_h + 44
        rows = self.row_count()
        total_rows_h = sum(self.row_height(r) for r in range(rows))
        grid_h = total_rows_h + max(0, rows - 1) * self._grid.verticalSpacing()
        return bar_h + notice_h + 6 + min(grid_h, 420) + 8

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
    def _known_tile_sources(self) -> dict[str, InstrumentConfig]:
        sources = {HANTEK.id: HANTEK}
        sources.update(self._configs)
        return sources

    def _all_tiles(self) -> list[MeterTileConfig]:
        """Every tile of the layout in its order, the parked ones for absent instruments among them."""
        out = list(self._tiles)
        for pos, tile in sorted(self._parked_tiles, key=lambda p: p[0]):
            out.insert(min(pos, len(out)), tile)
        return out

    def _take_tiles(self, tiles: list[MeterTileConfig]) -> None:
        """Make `tiles` the layout: those for instruments in the list are shown, the rest parked. With no
        instruments listed yet nothing is parked, as the list has not been given."""
        if not self._configs:
            self._tiles, self._parked_tiles = list(tiles), []
            return
        known = self._known_tile_sources()
        self._tiles = [t for t in tiles if t.instrument in known]
        self._parked_tiles = [(i, t) for i, t in enumerate(tiles) if t.instrument not in known]

    def set_instruments(self, configs: list[InstrumentConfig]) -> None:
        meters = [c for c in configs if get_model(c.model) is not None and _is_meter_model(c.model)]
        # a tile belongs to one instrument: not to another model that got its name later
        others = {c.id for c in meters if self._models_seen.get(c.id, c.model) != c.model}
        self._models_seen.update((c.id, c.model) for c in meters)
        everything = [t for t in self._all_tiles() if t.instrument not in others]
        self._configs_list = list(meters)
        self._configs = {c.id: c for c in meters}

        if self._preset == "custom":
            known = self._known_tile_sources()
            self._tiles = [t for t in everything if t.instrument in known]
            self._parked_tiles = [(i, t) for i, t in enumerate(everything) if t.instrument not in known]
        else:
            self._tiles = default_tiles_for(self._configs_list, self._preset)
            self._parked_tiles = []

        self._rebuild_add_tile_menu()
        self._rebuild_tiles()

    def set_preset(self, preset_key: str) -> None:
        key = preset_key if preset_key in _PRESET_KEYS else "overview"
        self._preset = key
        self._active_layout = None
        if key != "custom":
            self._tiles = default_tiles_for(self._configs_list, key)
            self._parked_tiles = []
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
        snapshots = {i: w.snapshot_live_state() for i, w in enumerate(self._tile_widgets)}
        self._tiles.append(tile_cfg)
        self._preset = "custom"
        self._active_layout = None
        self._sync_toolbar_controls()
        self._rebuild_tiles(preserve=snapshots)
        self.layout_changed.emit(self.export_state())
        if tile_cfg.measurement:
            self.tile_measurement_selected.emit(tile_cfg)

    def update_tile(
        self,
        old_cfg: MeterTileConfig,
        *,
        reading: str,
        measurement: str | None = None,
    ) -> MeterTileConfig | None:
        """Change a tile's reading slot and/or ScopeMeter measurement in place without moving it."""
        idx = self._find_tile_index(old_cfg)
        if idx is None:
            return None
        current = self._tiles[idx]
        updated = replace(
            current,
            reading=str(reading).strip(),
            measurement=None if measurement is None else (str(measurement).strip() or None),
            label=None,
        )
        if updated == current:
            if current.measurement:
                self._retry_measurement(current)
            return current
        # Preserve live sparkline history on all *other* tiles while resetting the edited tile.
        snapshots = {
            i: widget.snapshot_live_state()
            for i, widget in enumerate(self._tile_widgets)
            if i != idx
        }
        self._tiles[idx] = updated
        self._preset = "custom"
        self._active_layout = None
        self._runtime_notices.pop(updated.instrument, None)
        self._sync_toolbar_controls()
        self._rebuild_tiles(preserve=snapshots)
        self.layout_changed.emit(self.export_state())
        self.tile_measurement_selected.emit(updated)
        return updated

    def revert_reading(self, instrument_id: str, slot: str) -> None:
        """A reading change the meter did not take (review finding 9): the tiles on that slot go back to the
        reading the meter last said it shows there - or to none, following whatever the slot shows - so no
        tile is labelled with a reading it is not getting. Nothing is asked of the meter."""
        shown = None
        for tile in self._tiles:
            if tile.instrument == instrument_id and tile.reading == slot:
                shown = self._live_measurement_for(replace(tile, measurement=None))
                break
        changed = [i for i, tile in enumerate(self._tiles)
                   if tile.instrument == instrument_id and tile.reading == slot and tile.measurement
                   and tile.measurement != shown]
        if not changed:
            return
        snapshots = {i: w.snapshot_live_state() for i, w in enumerate(self._tile_widgets) if i not in changed}
        for i in changed:
            self._tiles[i] = replace(self._tiles[i], measurement=shown, label=None)
        self._preset = "custom"
        self._active_layout = None
        self._sync_toolbar_controls()
        self._rebuild_tiles(preserve=snapshots)
        self.layout_changed.emit(self.export_state())

    def choose_reading_199c(self, old_cfg: MeterTileConfig, spec: str) -> MeterTileConfig | None:
        """Point a Fluke 199C tile at reading `spec` (`"A · V rms"`), whatever the meter shows now.

        The tile's display slot is chosen for it (`plan_slots_199c`), moving other tiles of the meter between
        R1 and R2 when that saves a meter write; `tile_measurement_selected` then has the meter set up. When
        the meter's tiles would ask for more than two readings, the tile takes the reading anyway and the
        deck's conflict notice says why the meter cannot show it.
        """
        idx = self._find_tile_index(old_cfg)
        if idx is None:
            return None
        current = self._tiles[idx]
        smap = self._setup_map_of(current.instrument) or "199c"
        slots = SLOTS_190_2CH if smap == "190-2ch" else SLOTS_199C
        slot = current.reading if current.reading in slots else slots[0]
        proposed = list(self._tiles)
        proposed[idx] = replace(current, reading=slot, measurement=_spec_for_setup_map(smap, spec), label=None)
        snapshots = {i: w.snapshot_live_state() for i, w in enumerate(self._tile_widgets) if i != idx}
        return self._commit_199c(proposed, idx, snapshots)

    def add_reading_tile_199c(self, instrument_id: str, spec: str) -> MeterTileConfig:
        """Add a slot-based Fluke tile showing reading `spec`, with its display slot chosen automatically."""
        smap = self._setup_map_of(instrument_id) or "199c"
        slots = SLOTS_190_2CH if smap == "190-2ch" else SLOTS_199C
        proposed = [*self._tiles, MeterTileConfig(instrument_id, slots[0], measurement=_spec_for_setup_map(smap, spec))]
        snapshots = {i: w.snapshot_live_state() for i, w in enumerate(self._tile_widgets)}
        return self._commit_199c(proposed, len(proposed) - 1, snapshots)

    def _retry_measurement(self, tile_cfg: MeterTileConfig) -> None:
        """Picking the reading a tile already asks for sets the meter up again: the last try may have been
        refused (AUTO on, meter busy) and fixed on the meter since, and an unchanged tile would otherwise do
        nothing. The old refusal notice goes; a new refusal brings it back."""
        if self._runtime_notices.pop(tile_cfg.instrument, None) is not None:
            self._paint_notice_banner()
        self.tile_measurement_selected.emit(tile_cfg)

    def _plan_199c(self, tiles: list[MeterTileConfig], instrument_id: str) -> list[MeterTileConfig] | None:
        """`tiles` with `instrument_id`'s reading tiles moved to their planned slots, or None if over the limit."""
        smap = self._setup_map_of(instrument_id) or "199c"
        slots = SLOTS_190_2CH if smap == "190-2ch" else SLOTS_199C
        plan = plan_slots_199c(tiles, instrument_id, self._fluke_slots.get(instrument_id), slots=slots, setup_map=smap)
        if plan is None:
            return None
        placed = list(tiles)
        for i, tile in enumerate(placed):
            if tile.instrument != instrument_id or not tile.measurement:
                continue
            try:
                slot = plan[_spec_for_setup_map(smap, tile.measurement)]
            except (KeyError, ValueError):
                continue
            if slot != tile.reading:
                placed[i] = replace(tile, reading=slot, label=None)
        return placed

    def _commit_199c(
        self,
        proposed: list[MeterTileConfig],
        idx: int,
        snapshots: dict[int, dict[str, Any]],
    ) -> MeterTileConfig:
        ident = proposed[idx].instrument
        tiles = self._plan_199c(proposed, ident) or proposed
        edited = tiles[idx]
        if tiles == self._tiles:
            self._retry_measurement(edited)
            return edited
        self._tiles = tiles
        self._preset = "custom"
        self._active_layout = None
        self._runtime_notices.pop(ident, None)
        self._sync_toolbar_controls()
        self._rebuild_tiles(preserve=snapshots)
        self.layout_changed.emit(self.export_state())
        self.tile_measurement_selected.emit(edited)
        return edited

    def remove_tile(self, tile_cfg: MeterTileConfig) -> None:
        idx = self._find_tile_index(tile_cfg)
        if idx is None:
            return
        snapshots: dict[int, dict[str, Any]] = {}
        for i, w in enumerate(self._tile_widgets):
            if i < idx:
                snapshots[i] = w.snapshot_live_state()
            elif i > idx:
                snapshots[i - 1] = w.snapshot_live_state()
        ident = self._tiles[idx].instrument
        rebalance = self._is_199c(ident) and self.has_conflict_for(ident)
        self._tiles.pop(idx)
        if rebalance:
            # The removed tile may have been the reading too many; give the rest consistent slots so the
            # conflict clears and the meter page can set the meter up.
            self._tiles = self._plan_199c(self._tiles, ident) or self._tiles
        self._preset = "custom"
        self._active_layout = None
        self._sync_toolbar_controls()
        self._rebuild_tiles(preserve=snapshots)
        self.layout_changed.emit(self.export_state())

    def move_tile(self, tile_cfg: MeterTileConfig, delta: int) -> None:
        idx = self._find_tile_index(tile_cfg)
        if idx is None or not delta:
            return
        new_idx = max(0, min(len(self._tiles) - 1, idx + delta))
        if new_idx == idx:
            return
        old_snaps = [w.snapshot_live_state() for w in self._tile_widgets]
        item = self._tiles.pop(idx)
        self._tiles.insert(new_idx, item)
        if idx < len(old_snaps):
            moved_snap = old_snaps.pop(idx)
            old_snaps.insert(new_idx, moved_snap)
        snapshots = {i: snap for i, snap in enumerate(old_snaps)}
        self._preset = "custom"
        self._active_layout = None
        self._sync_toolbar_controls()
        self._rebuild_tiles(preserve=snapshots)
        self.layout_changed.emit(self.export_state())

    # ---- named saved layouts ---------------------------------------------------------------------
    def saved_layout_names(self) -> list[str]:
        return sorted(self._saved_layouts)

    def active_layout_name(self) -> str | None:
        return self._active_layout if self._active_layout in self._saved_layouts else None

    def _snapshot_layout_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "preset": "custom",
            "columns": self._columns,
            "trend_mode": self._trend_mode,
            "tiles": [tile.to_dict() for tile in self._all_tiles()],
        }
        if self._saved_height is not None:
            payload["height"] = int(self._saved_height)
        if self._row_heights:
            payload["row_heights"] = {str(r): int(h) for r, h in sorted(self._row_heights.items())}
        return payload

    @staticmethod
    def _sanitize_layout_payload(raw: Mapping[str, Any]) -> dict[str, Any] | None:
        raw_tiles = raw.get("tiles")
        if not isinstance(raw_tiles, list):
            return None
        tiles: list[dict[str, str]] = []
        for entry in raw_tiles:
            if isinstance(entry, Mapping):
                try:
                    tiles.append(MeterTileConfig.from_dict(entry).to_dict())
                except ValueError:
                    continue
        cols_raw = raw.get("columns", "auto")
        if isinstance(cols_raw, str) and cols_raw.strip().lower() == "auto":
            cols: str | int = "auto"
        else:
            try:
                num = int(cols_raw)
                cols = num if num in (1, 2, 3, 4) else "auto"
            except (TypeError, ValueError):
                cols = "auto"
        raw_trend = str(raw.get("trend_mode", "relative") or "relative").strip().lower()
        trend_mode = raw_trend if raw_trend in TREND_MODES else "relative"
        out: dict[str, Any] = {"preset": "custom", "columns": cols, "trend_mode": trend_mode, "tiles": tiles}
        raw_h = raw.get("height")
        try:
            parsed_h = int(raw_h) if raw_h is not None else None
        except (TypeError, ValueError):
            parsed_h = None
        if parsed_h is not None and parsed_h >= 60:
            out["height"] = parsed_h
        raw_rows = raw.get("row_heights")
        if isinstance(raw_rows, Mapping):
            rows_clean: dict[str, int] = {}
            for k, v in raw_rows.items():
                try:
                    r_idx, h_val = int(k), int(v)
                except (TypeError, ValueError):
                    continue
                if r_idx >= 0 and MIN_ROW_HEIGHT <= h_val <= MAX_ROW_HEIGHT:
                    rows_clean[str(r_idx)] = h_val
            if rows_clean:
                out["row_heights"] = rows_clean
        return out

    def save_layout(self, name: str) -> None:
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("layout name cannot be empty")
        self._saved_layouts[clean] = self._snapshot_layout_payload()
        self._active_layout = clean
        self._sync_toolbar_controls()
        self.layout_changed.emit(self.export_state())

    def recall_layout(self, name: str) -> bool:
        payload = self._saved_layouts.get(name)
        if payload is None:
            return False
        self._preset = "custom"
        self._active_layout = name
        self._columns = payload.get("columns", "auto")
        raw_trend = str(payload.get("trend_mode", self._trend_mode) or "relative").strip().lower()
        self._trend_mode = raw_trend if raw_trend in TREND_MODES else "relative"
        self._saved_height = payload.get("height")
        raw_rows = payload.get("row_heights") or {}
        self._row_heights = {int(k): int(v) for k, v in raw_rows.items()}
        parsed: list[MeterTileConfig] = []
        for entry in payload.get("tiles", []):
            try:
                parsed.append(MeterTileConfig.from_dict(entry))
            except ValueError:
                continue
        self._take_tiles(parsed)
        self._sync_toolbar_controls()
        self._rebuild_tiles()
        self.layout_recalled.emit()
        self.layout_changed.emit(self.export_state())
        return True

    def delete_layout(self, name: str) -> bool:
        if name not in self._saved_layouts:
            return False
        del self._saved_layouts[name]
        if self._active_layout == name:
            self._active_layout = None
        self._sync_toolbar_controls()
        self.layout_changed.emit(self.export_state())
        return True

    def export_layout_file(self, path: str | Path, *, name: str | None = None) -> Path:
        out = Path(path)
        payload = dict(self._snapshot_layout_payload())
        if name:
            payload["name"] = str(name).strip()
        elif self._active_layout:
            payload["name"] = self._active_layout
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return out

    def import_layout_file(self, path: str | Path, *, name: str | None = None) -> str:
        src = Path(path)
        raw = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("layout file must contain a JSON object")
        cleaned = self._sanitize_layout_payload(raw)
        if cleaned is None:
            raise ValueError("layout file does not contain a valid tile list")
        layout_name = str(name or raw.get("name") or src.stem).strip() or "Imported layout"
        self._saved_layouts[layout_name] = cleaned
        self.recall_layout(layout_name)
        return layout_name

    def set_collapsed(self, collapsed: bool) -> None:
        want = bool(collapsed)
        self._collapsed = want
        self._grid_scroll.setVisible(not want)
        self._paint_notice_banner()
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
            "trend_mode": self._trend_mode,
            "collapsed": self._collapsed,
            "tiles": [tile.to_dict() for tile in self._all_tiles()],
        }
        if self._saved_height is not None:
            state["height"] = self._saved_height
        if self._row_heights:
            state["row_heights"] = {str(r): int(h) for r, h in sorted(self._row_heights.items())}
        if self._saved_layouts:
            state["saved_layouts"] = {k: dict(v) for k, v in sorted(self._saved_layouts.items())}
        if self._active_layout in self._saved_layouts:
            state["active_layout"] = self._active_layout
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

        raw_trend = str(data.get("trend_mode", "relative") or "relative").strip().lower()
        self._trend_mode = raw_trend if raw_trend in TREND_MODES else "relative"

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

        parsed_layouts: dict[str, dict[str, Any]] = {}
        raw_layouts = data.get("saved_layouts")
        if isinstance(raw_layouts, Mapping):
            for lname, lpayload in raw_layouts.items():
                clean_name = str(lname or "").strip()
                if clean_name and isinstance(lpayload, Mapping):
                    cleaned = self._sanitize_layout_payload(lpayload)
                    if cleaned is not None:
                        parsed_layouts[clean_name] = cleaned
        self._saved_layouts = parsed_layouts
        active_name = data.get("active_layout")
        self._active_layout = str(active_name) if isinstance(active_name, str) and active_name in parsed_layouts else None

        raw_tiles = data.get("tiles")
        if self._preset == "custom" and isinstance(raw_tiles, list):
            parsed: list[MeterTileConfig] = []
            for entry in raw_tiles:
                if isinstance(entry, Mapping):
                    try:
                        parsed.append(MeterTileConfig.from_dict(entry))
                    except ValueError:
                        continue
            self._take_tiles(parsed)
        else:
            self._tiles = default_tiles_for(self._configs_list, self._preset)
            self._parked_tiles = []

        self._grid_scroll.setVisible(not self._collapsed)
        self._apply_collapse_constraints()
        self._sync_toolbar_controls()
        self._rebuild_tiles()

    # ---- live readings & status ------------------------------------------------------------------
    def _live_measurement_for(self, tile_cfg: MeterTileConfig) -> str | None:
        cfg = self._configs.get(tile_cfg.instrument)
        if cfg is None or cfg.model not in PROFILES:
            return None
        profile = PROFILES[cfg.model]
        if profile.setup_map == "123":
            settings = self._fluke_settings.get(tile_cfg.instrument) or {}
            if tile_cfg.reading == "A.main":
                return settings.get("A reading")
            if tile_cfg.reading == "B.main":
                return settings.get("B reading")
            return None
        if profile.setup_map in ("199c", "190-2ch"):
            if profile.setup_map == "190-2ch" and tile_cfg.reading == "DMM":
                settings = self._fluke_settings.get(tile_cfg.instrument) or {}
                if settings.get("View") == "DMM":
                    fn = settings.get("DMM function", "")
                    if fn and not fn.startswith("unknown"):
                        return f"DMM · {fn}"
                return None
            slots = self._fluke_slots.get(tile_cfg.instrument) or {}
            slot_pair = slots.get(tile_cfg.reading)
            if slot_pair is not None:
                return f"{slot_pair[0]} · {slot_pair[1]}"
            slot_labels = {"R1": "Reading 1", "R2": "Reading 2", "R3": "Reading 3", "R4": "Reading 4"}
            label = slot_labels.get(tile_cfg.reading)
            if label:
                val = (self._fluke_settings.get(tile_cfg.instrument) or {}).get(label)
                if val and val != "off" and not val.startswith("unknown"):
                    return val
        return None

    def update_fluke_settings(
        self,
        instrument_id: str,
        settings: Mapping[str, str] | None = None,
        *,
        reading_slots: Mapping[str, tuple[str, str] | None] | None = None,
    ) -> None:
        """Record decoded Fluke ScopeMeter settings / 199C slot bindings so tile selectors show active functions."""
        if settings is not None:
            merged = dict(self._fluke_settings.get(instrument_id, {}))
            merged.update({str(k): str(v) for k, v in settings.items()})
            self._fluke_settings[instrument_id] = merged
        if reading_slots is not None:
            merged_slots = dict(self._fluke_slots.get(instrument_id, {}))
            merged_slots.update(reading_slots)
            self._fluke_slots[instrument_id] = merged_slots
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument == instrument_id:
                widget.set_selector_text(
                    _selector_label(tile_cfg, self._configs, self._live_measurement_for(tile_cfg))
                )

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
        fsettings = self._fluke_settings.get(instrument_id) or {}
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument != instrument_id:
                continue
            key = tile_cfg.reading
            if key == "DMM":
                in_dmm_now = "DMM" in values
                val = values.get("DMM") if in_dmm_now else None
                unit = None
                if info and "DMM" in info:
                    entry = info["DMM"]
                    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
                        unit = None if entry[1] is None else str(entry[1])
                if unit is None:
                    fn = fsettings.get("DMM function", "")
                    if fn in DMM_FUNCTIONS_190:
                        unit = DMM_FUNCTIONS_190[fn][3]
                if not in_dmm_now and fsettings.get("View") != "DMM":
                    badge = "Scope mode"
                elif held:
                    badge = "4 mm DMM · HELD"
                else:
                    badge = "4 mm DMM"
                secondary = ""
                if in_dmm_now and "DMM.rel" in values:
                    rel_unit = unit
                    if info and "DMM.rel" in info:
                        rentry = info["DMM.rel"]
                        if isinstance(rentry, (tuple, list)) and len(rentry) >= 2 and rentry[1] is not None:
                            rel_unit = str(rentry[1])
                    secondary = f"Rel {format_reading_value(values.get('DMM.rel'), rel_unit)}"
                widget.update_reading(val, unit=unit, badge=badge, secondary=secondary)
                continue
            if key in SLOTS_190_2CH and "DMM" in values:
                widget.update_reading(None, unit=None, badge="DMM mode")
                continue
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
            if unit is None and profile is not None and profile.setup_map == "123":
                fn_name = fsettings.get("A reading") if key == "A.main" else (
                    fsettings.get("B reading") if key == "B.main" else None
                )
                if fn_name and fn_name in READING_UNITS_123:
                    unit = READING_UNITS_123[fn_name] or None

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

    def mark_old(self, instrument_id: str, why: str = "") -> None:
        """Nothing new comes from this instrument now: its tiles say that their values are old, and why."""
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument == instrument_id:
                widget.mark_old(why)

    def update_scpi_readings(
        self,
        instrument_id: str,
        values: Mapping[str, tuple[float | None, str | None]],
    ) -> None:
        """Push scalar readings from a generic SCPI driver panel into matching watch tiles."""
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument != instrument_id:
                continue
            entry = values.get(tile_cfg.reading)
            if entry is None:
                widget.mark_old()               # the panel reads something else now, or nothing
                continue
            val, unit = entry
            widget.update_reading(val, unit=unit, badge="SCPI")

    def update_hantek_capture(
        self,
        capture: object,
        settings: Mapping[str, object] | None = None,
        *,
        instrument_id: str = HANTEK.id,
    ) -> None:
        """Compute and push Hantek oscilloscope scalar metrics (Vrms, Vpp, Vavg, Duty, Freq, ...) to watch tiles."""
        if capture is None:
            return
        traces = getattr(capture, "traces", None) or {}
        tb_label = ""
        if isinstance(settings, Mapping):
            raw_tb = settings.get(":TIMebase:SCALe")
            if raw_tb is not None:
                try:
                    tb_label = f"{format_reading_value(float(raw_tb), 's', digits=3)}/div"
                except (TypeError, ValueError):
                    tb_label = ""

        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument != instrument_id:
                continue
            ch_part, dot, metric = tile_cfg.reading.partition(".")
            if not dot or not ch_part.startswith("ch") or not ch_part[2:].isdigit():
                continue
            ch_num = int(ch_part[2:])
            trace = traces.get(ch_num)
            unit = _HANTEK_UNITS.get(tile_cfg.reading, "V")
            if trace is None:
                widget.update_reading(None, unit=unit, badge=f"CH{ch_num} · OFF")
                continue
            val = _trace_metric(trace, metric)
            clipped = bool(getattr(trace, "clipped", False))
            if clipped:
                badge = f"CH{ch_num} · CLIPPED"
            elif tb_label:
                badge = f"CH{ch_num} · {tb_label}"
            else:
                badge = f"CH{ch_num}"
            widget.update_reading(val, unit=unit, badge=badge)

    def set_active_instrument(self, instrument_id: str | None) -> None:
        self._active_instrument = instrument_id
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            widget.set_active(instrument_id is not None and tile_cfg.instrument == instrument_id)

    def set_status(self, status: dict | None, me_pid: int) -> None:
        self._status = status
        self._me_pid = me_pid
        instruments = (status or {}).get("instruments") or {}
        for tile_cfg, widget in zip(self._tiles, self._tile_widgets):
            if tile_cfg.instrument == HANTEK.id:
                sv = scope_status_view(status, me_pid)
                widget.set_status_color(sv.color, sv.text)
                continue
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
        self._paint_live_all_button()
        self._paint_notice_banner()

    def _paint_live_all_button(self) -> None:
        win_bg = colours.WINDOW[self._dark]
        if self._live_state == "live":
            green = colours.trace("green", self._dark)
            bg = colours.blend(green, win_bg, 0.30 if self._dark else 0.22)
            fg = "#ffffff" if self._dark else "#0e3b1f"
            self.live_all_button.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {green}; "
                f"border-radius: 4px; padding: 3px 10px; font-weight: bold; }}"
            )
        elif self._live_state == "paused":
            amber = colours.trace("amber", self._dark)
            bg = colours.blend(amber, win_bg, 0.26 if self._dark else 0.20)
            fg = "#fff3d6" if self._dark else "#4d2f00"
            self.live_all_button.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {fg}; border: 1px solid {amber}; "
                f"border-radius: 4px; padding: 3px 10px; font-weight: bold; }}"
            )
        else:
            self.live_all_button.setStyleSheet("")

    def _paint_notice_banner(self) -> None:
        all_msgs = list(self._conflict_messages) + list(self._runtime_notices.values())
        if not all_msgs:
            self.notice_label.clear()       # nothing stale for the next show (or a reader) to find
        if not all_msgs or self._collapsed:
            self.notice_frame.hide()
            return
        amber = colours.trace("amber", self._dark)
        win_bg = colours.WINDOW[self._dark]
        bg = colours.blend(amber, win_bg, 0.20 if self._dark else 0.16)
        fg = "#ffe8b0" if self._dark else "#4a2e00"
        self.notice_frame.setStyleSheet(
            f"QFrame {{ background: {bg}; border: 1px solid {amber}; border-radius: 5px; }}"
        )
        self.notice_label.setStyleSheet(f"color: {fg}; background: transparent; border: none; font-size: 12px;")
        self.notice_label.setText("\n".join(all_msgs))
        self.notice_dismiss_button.setVisible(bool(self._runtime_notices))
        self.notice_frame.show()

    def _validate_conflicts(self) -> None:
        messages, indices = validate_deck_tiles(self._tiles, self._configs)
        self._conflict_messages = messages
        self._conflict_indices = indices
        for idx, widget in enumerate(self._tile_widgets):
            if idx in indices:
                relevant = [
                    m for m in messages
                    if (
                        self._tiles[idx].instrument in m.lower()
                        or (
                            self._tiles[idx].instrument in self._configs
                            and (get_model(self._configs[self._tiles[idx].instrument].model) is not None)
                            and get_model(self._configs[self._tiles[idx].instrument].model).display_name in m
                        )
                    )
                ]
                widget.set_conflict(" ".join(relevant) or "Simultaneous reading conflict on this ScopeMeter")
            else:
                widget.set_conflict("")
        self._paint_notice_banner()
        self.conflicts_changed.emit(list(messages))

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
        self.preset_combo.clear()
        for key, label in PRESETS:
            self.preset_combo.addItem(label, key)
        if self._saved_layouts:
            self.preset_combo.insertSeparator(self.preset_combo.count())
            for name in self.saved_layout_names():
                self.preset_combo.addItem(f"Layout: {name}", f"{_LAYOUT_DATA_PREFIX}{name}")
        target_data = (
            f"{_LAYOUT_DATA_PREFIX}{self._active_layout}"
            if self._active_layout in self._saved_layouts
            else self._preset
        )
        idx = self.preset_combo.findData(target_data)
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
        self.collapse_button.setText("Show Tiles" if self._collapsed else "Hide Tiles")
        self.collapse_button.blockSignals(False)

        self.trend_mode_button.blockSignals(True)
        self.trend_mode_button.setChecked(self._trend_mode == "absolute")
        self.trend_mode_button.setText("Trend: Zero" if self._trend_mode == "absolute" else "Trend: Fit")
        self.trend_mode_button.blockSignals(False)

    def _on_trend_mode_clicked(self) -> None:
        self.set_trend_mode("absolute" if self._trend_mode == "relative" else "relative")

    def _build_tile_reading_menu(self, tile_cfg: MeterTileConfig, menu: QMenu) -> None:
        cfg = self._configs.get(tile_cfg.instrument)
        if cfg is None and tile_cfg.instrument == HANTEK.id:
            cfg = HANTEK
        if cfg is None:
            return

        if cfg.model == HANTEK.model:
            for ch in (1, 2):
                ch_menu = menu.addMenu(f"CH{ch}")
                for metric_key, label, _short, _unit in _HANTEK_METRICS:
                    rkey = f"ch{ch}.{metric_key}"
                    act = ch_menu.addAction(label)
                    act.setCheckable(True)
                    act.setChecked(tile_cfg.reading == rkey)
                    act.triggered.connect(
                        lambda _=False, old=tile_cfg, rk=rkey: self.update_tile(old, reading=rk, measurement=None)
                    )
            return

        if cfg.model == "openlcr":
            for rkey, label in _OPENLCR_READINGS:
                act = menu.addAction(label)
                act.setCheckable(True)
                act.setChecked(tile_cfg.reading == rkey)
                act.triggered.connect(
                    lambda _=False, old=tile_cfg, rk=rkey: self.update_tile(old, reading=rk, measurement=None)
                )
            return

        profile = PROFILES.get(cfg.model)
        if profile is None:
            for rkey, label in available_readings_for(cfg):
                act = menu.addAction(label)
                act.setCheckable(True)
                act.setChecked(tile_cfg.reading == rkey)
                act.triggered.connect(
                    lambda _=False, old=tile_cfg, rk=rkey: self.update_tile(old, reading=rk, measurement=None)
                )
            return

        if profile.setup_map == "123":
            live_meas = self._live_measurement_for(tile_cfg)
            active_meas = tile_cfg.measurement or live_meas
            for rkey, ch_label in (("A.main", "CH A (main) — configure meter"), ("B.main", "CH B (main) — configure meter")):
                sub = menu.addMenu(ch_label)
                for fn in READING_FUNCTIONS_123:
                    act = sub.addAction(fn)
                    act.setCheckable(True)
                    act.setChecked(tile_cfg.reading == rkey and active_meas == fn)
                    act.triggered.connect(
                        lambda _=False, old=tile_cfg, rk=rkey, func=fn: self.update_tile(
                            old, reading=rk, measurement=func
                        )
                    )
            menu.addSeparator()
            for rkey, label in _FLUKE_120_READINGS:
                suffix = " (meter front panel)" if rkey.endswith(".main") else " (read-only)"
                act = menu.addAction(f"{label}{suffix}")
                act.setCheckable(True)
                act.setChecked(tile_cfg.reading == rkey and tile_cfg.measurement is None)
                act.triggered.connect(
                    lambda _=False, old=tile_cfg, rk=rkey: self.update_tile(old, reading=rk, measurement=None)
                )
            return

        if profile.setup_map in ("199c", "190-2ch"):
            self._fill_199c_menu(menu, tile_cfg.instrument, tile_cfg)
            return

        # Fluke 190 Series II (unmapped setup block): offer slots + clear explanation.
        for rkey, label in available_readings_for(cfg):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(tile_cfg.reading == rkey)
            act.triggered.connect(
                lambda _=False, old=tile_cfg, rk=rkey: self.update_tile(old, reading=rk, measurement=None)
            )
        menu.addSeparator()
        note = menu.addAction("Remote function setup not mapped for this model (set on meter)")
        note.setEnabled(False)

    def _fill_199c_menu(self, menu: QMenu, instrument_id: str, tile_cfg: MeterTileConfig | None = None) -> None:
        """Slot-based Fluke (199C / 190-2ch) reading choices: any verified reading on either input.

        With `tile_cfg` the choices retarget that tile; without it (the "+ Add tile" menu) each adds a tile.
        """
        smap = self._setup_map_of(instrument_id) or "199c"
        is_190 = smap == "190-2ch"
        slots = SLOTS_190_2CH if is_190 else SLOTS_199C
        sources = READING_SOURCES_190 if is_190 else READING_SOURCES_199C
        kinds = READING_KINDS_190 if is_190 else READING_KINDS_199C

        live = {
            slot: f"{pair[0]} · {pair[1]}"
            for slot, pair in (self._fluke_slots.get(instrument_id) or {}).items()
            if slot in slots and pair
        }
        idx = None if tile_cfg is None else self._find_tile_index(tile_cfg)
        claimed: list[str] = []
        for i, tile in enumerate(self._tiles):
            if i == idx or tile.instrument != instrument_id or not tile.measurement:
                continue
            try:
                claimed.append(_spec_for_setup_map(smap, tile.measurement))
            except ValueError:
                continue
        claimed = list(dict.fromkeys(claimed))

        if live:
            shown = "   ".join(f"{slot} {live[slot]}" for slot in slots if slot in live)
            menu.addAction(f"On the meter: {shown}").setEnabled(False)
        if len(claimed) >= len(slots):
            all_word = "Both" if len(slots) == 2 else f"All {len(slots)}"
            menu.addAction(
                f"{all_word} displays are in use ({', '.join(claimed)}): pick one of those, or remove a tile first"
            ).setEnabled(False)
        if live or len(claimed) >= len(slots):
            menu.addSeparator()

        active = None
        if tile_cfg is not None:
            active = tile_cfg.measurement or self._live_measurement_for(tile_cfg)
        for src in sources:
            sub = menu.addMenu(f"Input {src}")
            for kind in kinds:
                spec = f"{src} · {kind}"
                on = [slot for slot in slots if live.get(slot) == spec]
                act = sub.addAction(f"{kind}   (on {on[0]})" if on else kind)
                if tile_cfg is not None:
                    act.setCheckable(True)
                    act.setChecked(tile_cfg.measurement is not None and active == spec)
                    act.triggered.connect(
                        lambda _=False, old=tile_cfg, sp=spec: self.choose_reading_199c(old, sp)
                    )
                else:
                    act.triggered.connect(
                        lambda _=False, ident=instrument_id, sp=spec: self.add_reading_tile_199c(ident, sp)
                    )
        if is_190:
            cur_settings = self._fluke_settings.get(instrument_id) or {}
            live_dmm = cur_settings.get("DMM function") if cur_settings.get("View") == "DMM" else None
            dmm_sub = menu.addMenu("Multimeter (4 mm DMM)")
            for fn_name in DMM_FUNCTIONS_190:
                spec = f"DMM · {fn_name}"
                act = dmm_sub.addAction(f"{fn_name}   (active)" if live_dmm == fn_name else fn_name)
                if tile_cfg is not None:
                    act.setCheckable(True)
                    act.setChecked(tile_cfg.reading == "DMM" and active == spec)
                    act.triggered.connect(
                        lambda _=False, old=tile_cfg, sp=spec: self.update_tile(old, reading="DMM", measurement=sp)
                    )
                else:
                    act.triggered.connect(
                        lambda _=False, ident=instrument_id, sp=spec: self.add_tile(
                            MeterTileConfig(ident, "DMM", measurement=sp)
                        )
                    )
        menu.addSeparator()
        for slot in slots:
            act = menu.addAction(f"Display {slot} (as configured on meter)")
            if tile_cfg is not None:
                act.setCheckable(True)
                act.setChecked(tile_cfg.reading == slot and tile_cfg.measurement is None)
                act.triggered.connect(
                    lambda _=False, old=tile_cfg, sl=slot: self.update_tile(old, reading=sl, measurement=None)
                )
            else:
                act.triggered.connect(
                    lambda _=False, ident=instrument_id, sl=slot: self.add_tile(MeterTileConfig(ident, sl))
                )
        if is_190:
            act_dmm = menu.addAction("Multimeter (4 mm DMM, as configured on meter)")
            if tile_cfg is not None:
                act_dmm.setCheckable(True)
                act_dmm.setChecked(tile_cfg.reading == "DMM" and tile_cfg.measurement is None)
                act_dmm.triggered.connect(
                    lambda _=False, old=tile_cfg: self.update_tile(old, reading="DMM", measurement=None)
                )
            else:
                act_dmm.triggered.connect(
                    lambda _=False, ident=instrument_id: self.add_tile(MeterTileConfig(ident, "DMM"))
                )

    def _rebuild_add_tile_menu(self) -> None:
        _clear_menu(self._add_tile_menu)
        for config in self._configs_list:
            desc = get_model(config.model)
            name = desc.display_name if desc is not None else config.id
            ep = config.endpoint
            title = f"{name} · {ep}" if ep else name
            sub = self._add_tile_menu.addMenu(title)
            if self._is_199c(config.id):
                self._fill_199c_menu(sub, config.id)
                continue
            for reading_key, label in available_readings_for(config):
                action = sub.addAction(label)
                action.triggered.connect(
                    lambda _=False, ident=config.id, rkey=reading_key: self.add_tile(
                        MeterTileConfig(instrument=ident, reading=rkey)
                    )
                )

        # Always offer the built-in Hantek oscilloscope's scalar measurements (CH1 / CH2) as watch tiles.
        if self._configs_list:
            self._add_tile_menu.addSeparator()
        hantek_menu = self._add_tile_menu.addMenu(MODELS[HANTEK.model].display_name)
        for ch in (1, 2):
            ch_menu = hantek_menu.addMenu(f"CH{ch}")
            for metric_key, label, _short, _unit in _HANTEK_METRICS:
                rkey = f"ch{ch}.{metric_key}"
                action = ch_menu.addAction(label)
                action.triggered.connect(
                    lambda _=False, key=rkey: self.add_tile(
                        MeterTileConfig(instrument=HANTEK.id, reading=key)
                    )
                )

    def _rebuild_layouts_menu(self) -> None:
        _clear_menu(self._layouts_menu)
        save_act = self._layouts_menu.addAction("Save layout as…")
        save_act.triggered.connect(self._prompt_save_layout)

        names = self.saved_layout_names()
        recall_menu = self._layouts_menu.addMenu("Recall layout")
        delete_menu = self._layouts_menu.addMenu("Delete layout")
        if not names:
            for menu in (recall_menu, delete_menu):
                empty = menu.addAction("No saved layouts")
                empty.setEnabled(False)
        else:
            for name in names:
                act = recall_menu.addAction(name)
                act.setCheckable(True)
                act.setChecked(name == self._active_layout)
                act.triggered.connect(lambda _=False, n=name: self.recall_layout(n))
                del_act = delete_menu.addAction(name)
                del_act.triggered.connect(lambda _=False, n=name: self.delete_layout(n))

        self._layouts_menu.addSeparator()
        export_act = self._layouts_menu.addAction("Export layout to file…")
        export_act.triggered.connect(self._prompt_export_layout)
        import_act = self._layouts_menu.addAction("Import layout from file…")
        import_act.triggered.connect(self._prompt_import_layout)

    def _prompt_save_layout(self) -> None:
        default_name = self._active_layout or "Bench layout"
        name, ok = QInputDialog.getText(self, "Save tile layout", "Layout name:", text=default_name)
        if ok and name.strip():
            self.save_layout(name.strip())

    def _prompt_export_layout(self) -> None:
        suggested = f"{self._active_layout or 'metrideck-layout'}.json"
        path, _f = QFileDialog.getSaveFileName(self, "Export tile layout", suggested, "Layout JSON (*.json)")
        if path:
            self.export_layout_file(path)

    def _prompt_import_layout(self) -> None:
        path, _f = QFileDialog.getOpenFileName(self, "Import tile layout", "", "Layout JSON (*.json)")
        if path:
            try:
                self.import_layout_file(path)
            except (OSError, ValueError):
                pass

    def _rebuild_tiles(self, *, preserve: Mapping[int, dict[str, Any]] | None = None) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None and widget is not self._empty_label:
                widget.hide()
                widget.deleteLater()
        self._tile_widgets.clear()
        self._empty_label.setParent(None)

        compact = self._preset == "compact"
        for idx, tile_cfg in enumerate(self._tiles):
            title = _tile_title(tile_cfg, self._configs)
            eff_trend = tile_cfg.trend_mode or self._trend_mode
            sel_text = _selector_label(tile_cfg, self._configs, self._live_measurement_for(tile_cfg))
            tile = MeterReadoutTile(
                tile_cfg,
                title,
                dark=self._dark,
                compact=compact,
                trend_mode=eff_trend,
                selector_text=sel_text,
                parent=self._grid_container,
            )
            tile.set_reading_menu_builder(self._build_tile_reading_menu)
            tile.activated.connect(self.instrument_selected)
            tile.tile_activated.connect(self.tile_selected)
            tile.remove_requested.connect(self.remove_tile)
            tile.move_requested.connect(self.move_tile)
            tile.trend_mode_toggled.connect(self._on_tile_trend_mode_toggled)
            tile.row_resize_delta.connect(self._on_tile_row_resize_delta)
            tile.row_resize_finished.connect(self._on_tile_row_resize_finished)
            tile.row_resize_reset.connect(self._on_tile_row_resize_reset)
            if preserve and idx in preserve:
                tile.restore_live_state(preserve[idx])
            self._tile_widgets.append(tile)

        self._relayout_grid()
        self._validate_conflicts()
        self.set_active_instrument(self._active_instrument)
        if self._status is not None:
            self.set_status(self._status, self._me_pid)

    def _on_tile_trend_mode_toggled(self, tile_cfg: MeterTileConfig, new_mode: str) -> None:
        idx = self._find_tile_index(tile_cfg)
        if idx is None:
            return
        updated = replace(self._tiles[idx], trend_mode=new_mode)
        self._tiles[idx] = updated
        if idx < len(self._tile_widgets):
            self._tile_widgets[idx].config = updated
        self.layout_changed.emit(self.export_state())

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
        if not isinstance(key, str):
            return
        if key.startswith(_LAYOUT_DATA_PREFIX):
            self.recall_layout(key[len(_LAYOUT_DATA_PREFIX):])
        else:
            self.set_preset(key)

    def _on_columns_combo(self, _index: int) -> None:
        cols = self.columns_combo.currentData()
        if cols is not None:
            self.set_columns(cols)
