"""Tests for MeterWatchDeck (`meter_deck.py`) and MetersPage (`meters_page.py`)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget  # noqa: E402

from metrideck.config import DeskConfig  # noqa: E402
from metrideck.records.library import Library  # noqa: E402
from metrideck.desk.meter_deck import (  # noqa: E402
    PRESETS,
    MeterTileConfig,
    MeterWatchDeck,
    SparklineWidget,
    available_readings_for,
    default_tiles_for,
    format_reading_value,
)
from metrideck.desk.meters_page import MetersPage  # noqa: E402
from metrideck.instruments.openlcr.protocol import LcrReading  # noqa: E402
from metrideck.instruments.registry import HANTEK, InstrumentConfig  # noqa: E402

from .test_fluke_panel import StubFlukeWorker  # noqa: E402

FLUKE_123 = InstrumentConfig("fluke123", "fluke123", "COM6")
FLUKE_124 = InstrumentConfig("fluke124", "fluke124", "COM8")
FLUKE_199C = InstrumentConfig("fluke199c", "fluke199c", "COM7")
OPENLCR = InstrumentConfig("openlcr", "openlcr", "COM9")
ME = os.getpid()


class _TestFlukeWorker(StubFlukeWorker):
    """StubFlukeWorker extended with slot-meter `reading_info` and `held` signals."""

    reading_info = Signal(dict)
    held = Signal(bool)
    readings_paused = Signal(str)


class StubOpenLcrWorker(QObject):
    """Minimal stub OpenLCR worker with lifecycle tracking."""

    def __init__(self, config: InstrumentConfig) -> None:
        super().__init__()
        self.config = config
        self.instrument_id = config.id
        self.calls: list[str] = []

    def shutdown(self, timeout_s: float = 10.0) -> bool:
        self.calls.append("shutdown")
        return True


class StubOpenLcrPanel(QWidget):
    """Lightweight stub OpenLcrPanel matching the MetersPage contract."""

    reading_updated = Signal(object)
    sweep_saved = Signal(object)
    batch_saved = Signal(object)
    message = Signal(str)

    def __init__(self, config: InstrumentConfig, library: Library, worker: StubOpenLcrWorker) -> None:
        super().__init__()
        self.config = config
        self.library = library
        self.worker = worker
        self.instrument_id = config.id
        self.calls: list[str] = []
        self.dark = True
        self.last_status: tuple[dict | None, int] | None = None
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"OpenLCR {config.id}"))

    def start_polling(self, interval_s: float) -> None:
        self.calls.append(f"start_polling {interval_s}")

    def stop_polling(self) -> None:
        self.calls.append("stop_polling")

    def set_status(self, public: dict | None, me_pid: int) -> None:
        self.last_status = (public, me_pid)

    def apply_theme(self, dark: bool) -> None:
        self.dark = bool(dark)

    def capture_in_progress(self) -> bool:
        return False

    def shutdown(self) -> bool:
        self.calls.append("shutdown")
        return True


def _make_lcr_reading(
    *,
    freq_hz: int = 1000,
    state: str = "stable",
    param: str = "C",
    value: float | None = 4.7e-6,
    unit: str = "F",
    sec_param: str = "ESR",
    sec_value: float | None = 0.12,
    sec_unit: str = "Ohm",
    z_ohm: float | None = 1200.0,
    theta_deg: float | None = -89.5,
) -> LcrReading:
    return LcrReading(
        t_s=1.0,
        freq_hz=freq_hz,
        state=state,
        param=param,
        value=value,
        unit=unit,
        sec_param=sec_param,
        sec_value=sec_value,
        sec_unit=sec_unit,
        z_ohm=z_ohm,
        theta_deg=theta_deg,
    )


def _service_slot(ident: str, model: str, port: str | None, **extra) -> dict:
    slot = {
        "id": ident,
        "model": model,
        "port": port,
        "state": "closed",
        "error": None,
        "identity": None,
        "holder": None,
        "since": None,
        "waiting": [],
        "retiring": False,
    }
    slot.update(extra)
    return slot


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "instruments.json"
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(path))

    def write(*configs: InstrumentConfig) -> None:
        payload = {
            "format": 1,
            "instruments": [
                {"id": c.id, "model": c.model, "port": c.port}
                for c in configs
                if c.id != HANTEK.id
            ],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")

    return write


@pytest.fixture
def make_meters_page(qtbot, registry, tmp_path):
    created: list[tuple[MetersPage, list[StubFlukeWorker], list[StubOpenLcrWorker], list[StubOpenLcrPanel]]] = []

    def make(
        *configs: InstrumentConfig,
        config: DeskConfig | None = None,
    ) -> tuple[MetersPage, list[StubFlukeWorker], list[StubOpenLcrWorker], list[StubOpenLcrPanel]]:
        registry(*configs)
        cfg = config or DeskConfig(
            captures_dir=tmp_path / "captures",
            reports_dir=tmp_path / "reports",
            logs_dir=tmp_path / "logs",
            path=tmp_path / "metrideck.json",
        )
        fluke_workers: list[StubFlukeWorker] = []
        lcr_workers: list[StubOpenLcrWorker] = []
        lcr_panels: list[StubOpenLcrPanel] = []

        def make_fluke_worker(inst_cfg: InstrumentConfig) -> _TestFlukeWorker:
            w = _TestFlukeWorker(inst_cfg)
            fluke_workers.append(w)
            return w

        def make_lcr_worker(inst_cfg: InstrumentConfig) -> StubOpenLcrWorker:
            w = StubOpenLcrWorker(inst_cfg)
            lcr_workers.append(w)
            return w

        def make_lcr_panel(inst_cfg: InstrumentConfig, lib: Library, w: StubOpenLcrWorker) -> StubOpenLcrPanel:
            p = StubOpenLcrPanel(inst_cfg, lib, w)
            lcr_panels.append(p)
            return p

        page = MetersPage(
            Library(tmp_path / "library"),
            cfg,
            make_fluke_worker,
            make_lcr_worker,
            make_openlcr_panel=make_lcr_panel,
            logs_dir=tmp_path / "logs",
        )
        qtbot.addWidget(page)
        created.append((page, fluke_workers, lcr_workers, lcr_panels))
        return page, fluke_workers, lcr_workers, lcr_panels

    try:
        yield make
    finally:
        for page, _fw, _lw, _lp in created:
            page.shutdown()


# ---- unit helpers & sparkline --------------------------------------------------------------------

def test_available_readings_and_default_presets():
    assert [k for k, _ in PRESETS] == ["overview", "all_channels", "compact", "custom"]
    hantek_keys = [k for k, _ in available_readings_for(HANTEK)]
    assert {"ch1.vrms", "ch1.vpp", "ch1.vavg", "ch1.duty", "ch1.freq", "ch2.vrms", "ch2.vpp"} <= set(hantek_keys)
    assert available_readings_for(FLUKE_123) == [
        ("A.main", "CH A (main)"),
        ("A.sub", "CH A (sub)"),
        ("B.main", "CH B (main)"),
        ("B.sub", "CH B (sub)"),
    ]
    assert available_readings_for(FLUKE_199C) == [("R1", "Display R1"), ("R2", "Display R2")]
    assert available_readings_for(OPENLCR) == [
        ("primary", "Primary (Z/C/L/R)"),
        ("secondary", "Secondary (ESR/D/Q/θ)"),
        ("z", "Impedance |Z|"),
        ("theta", "Phase θ"),
    ]

    configs = [HANTEK, FLUKE_123, FLUKE_199C, OPENLCR]
    assert default_tiles_for(configs, "overview") == [
        MeterTileConfig("fluke123", "A.main"),
        MeterTileConfig("fluke199c", "R1"),
        MeterTileConfig("openlcr", "primary"),
    ]
    assert default_tiles_for(configs, "all_channels") == [
        MeterTileConfig("fluke123", "A.main"),
        MeterTileConfig("fluke123", "B.main"),
        MeterTileConfig("fluke199c", "R1"),
        MeterTileConfig("fluke199c", "R2"),
        MeterTileConfig("openlcr", "primary"),
        MeterTileConfig("openlcr", "secondary"),
    ]
    assert default_tiles_for(configs, "compact") == default_tiles_for(configs, "overview")


def test_sparkline_tracks_min_avg_max_and_clear(qtbot):
    spark = SparklineWidget(max_samples=4)
    qtbot.addWidget(spark)
    spark.resize(160, 36)
    spark.show()

    assert spark.min_val is None
    spark.push(1.0)
    spark.push(3.0)
    spark.push(None)
    spark.push(2.0)
    assert spark.min_val == pytest.approx(1.0)
    assert spark.avg_val == pytest.approx(2.0)
    assert spark.max_val == pytest.approx(3.0)

    # The line holds four values, so the 1.0 is no longer drawn. The statistics still have it.
    spark.push(5.0)
    assert spark.samples() == [3.0, None, 2.0, 5.0]
    assert spark.scale_bounds() == pytest.approx((2.0, 5.0))
    assert spark.min_val == pytest.approx(1.0)
    assert spark.max_val == pytest.approx(5.0)
    assert spark.avg_val == pytest.approx((1.0 + 3.0 + 2.0 + 5.0) / 4.0)

    spark.apply_theme(False)
    spark.repaint()
    spark.clear()
    assert spark.min_val is None
    assert spark.avg_val is None
    assert spark.max_val is None
    assert spark.scale_bounds() is None


def test_the_statistics_of_a_tile_are_those_of_all_readings_since_reset(qtbot):
    """They were those of the last 60 readings, so a short peak was forgotten after a minute or so."""
    deck = MeterWatchDeck([InstrumentConfig("fluke123", "fluke123", "COM8"), InstrumentConfig("openlcr", "openlcr", "COM7")])
    qtbot.addWidget(deck)
    tile = deck.tile_widgets()[0]
    values = [12.0] + [5.0] * 199 + [1.0] + [5.0] * 99
    for value in values:
        tile.update_reading(value, unit="V")
    assert 12.0 not in tile.sparkline.samples() and 1.0 not in tile.sparkline.samples()
    assert (tile.sparkline.min_val, tile.sparkline.max_val) == (1.0, 12.0)
    assert tile.sparkline.avg_val == pytest.approx(sum(values) / len(values))

    deck.remove_tile(deck.tiles()[-1])  # a change of the layout: the other tiles are made anew
    again = deck.tile_widgets()[0]
    assert again is not tile
    assert again.sparkline.stats() == tile.sparkline.stats()
    again.update_reading(20.0, unit="V")
    assert again.sparkline.max_val == 20.0
    assert again.sparkline.avg_val == pytest.approx((sum(values) + 20.0) / (len(values) + 1))
    deck.reset_stats_button.click()
    assert again.sparkline.stats() == (0, None, None, None)

def test_format_reading_value_units():
    assert format_reading_value(None, "V") == "–"
    assert format_reading_value(float("nan"), "V") == "–"
    assert format_reading_value(5.0, "V") == "5 V"
    assert format_reading_value(1200.0, "Ohm") == "1.2 kΩ"
    assert format_reading_value(4.7e-6, "F") == "4.7 µF"
    assert format_reading_value(-89.5, "°") == "-89.5 °"
    assert format_reading_value(1.5, None) == "1.5"


# ---- deck presets, custom tiles, columns, collapse, persistence ----------------------------------

def test_deck_presets_and_compact_mode(qtbot):
    deck = MeterWatchDeck([FLUKE_123, FLUKE_199C, OPENLCR])
    qtbot.addWidget(deck)
    deck.show()

    assert deck.preset() == "overview"
    assert len(deck.tiles()) == 3
    assert all(not tile.sparkline.isHidden() for tile in deck.tile_widgets())

    deck.set_preset("all_channels")
    assert deck.preset() == "all_channels"
    assert len(deck.tiles()) == 6

    deck.set_preset("compact")
    assert deck.preset() == "compact"
    assert len(deck.tiles()) == 3
    assert all(tile.sparkline.isHidden() for tile in deck.tile_widgets())


def test_custom_deck_add_remove_reorder_and_desk_config_persistence(qtbot, tmp_path):
    cfg_path = tmp_path / "metrideck.json"
    cfg = DeskConfig(path=cfg_path)
    deck = MeterWatchDeck([FLUKE_123, FLUKE_199C, OPENLCR])
    qtbot.addWidget(deck)

    # Build exact 4 custom tiles: Fluke 123 A.main + B.main + Fluke 199C R2 + OpenLCR primary
    deck.set_preset("custom")
    for tile in list(deck.tiles()):
        deck.remove_tile(tile)
    assert deck.tiles() == []

    # Add via the + Add tile menu and direct add_tile API (3 meters + built-in Hantek oscilloscope)
    menu = deck.add_tile_button.menu()
    menu.aboutToShow.emit()
    submenus = [act.menu() for act in menu.actions() if act.menu() is not None]
    assert len(submenus) == 4

    t1 = MeterTileConfig("fluke123", "A.main")
    t2 = MeterTileConfig("fluke123", "B.main")
    t3 = MeterTileConfig("fluke199c", "R2")
    t4 = MeterTileConfig("openlcr", "primary")
    for t in (t1, t2, t3, t4):
        deck.add_tile(t)

    assert deck.preset() == "custom"
    assert deck.tiles() == [t1, t2, t3, t4]

    # Reorder and remove
    deck.move_tile(t3, -1)
    assert deck.tiles() == [t1, t3, t2, t4]
    deck.move_tile(t3, +1)
    assert deck.tiles() == [t1, t2, t3, t4]

    deck.remove_tile(t2)
    assert deck.tiles() == [t1, t3, t4]
    deck.add_tile(t2)
    deck.move_tile(t2, -2)
    assert deck.tiles() == [t1, t2, t3, t4]

    # Persist through DeskConfig.save() / DeskConfig.load()
    deck.set_columns(2)
    deck.set_collapsed(True)
    cfg.meter_deck = deck.export_state()
    cfg.save()

    reloaded_cfg = DeskConfig.load(cfg_path)
    restored = MeterWatchDeck([FLUKE_123, FLUKE_199C, OPENLCR])
    qtbot.addWidget(restored)
    restored.load_state(reloaded_cfg.meter_deck)
    assert restored.preset() == "custom"
    assert restored.columns() == 2
    assert restored.is_collapsed() is True
    assert restored.tiles() == [t1, t2, t3, t4]


def test_custom_tiles_for_an_instrument_not_listed_yet_are_kept_saved_and_come_back(qtbot):
    """Review finding 11: a service-only instrument's status can arrive after the deck has its list. Its
    custom tiles are not dropped (and the loss saved); they wait out of sight in their place and come back."""
    deck = MeterWatchDeck([FLUKE_123, OPENLCR])
    qtbot.addWidget(deck)
    deck.set_preset("custom")
    for tile in list(deck.tiles()):
        deck.remove_tile(tile)
    t1, t2, t3 = (MeterTileConfig("fluke123", "A.main"), MeterTileConfig("openlcr", "primary"),
                  MeterTileConfig("fluke123", "B.main"))
    for t in (t1, t2, t3):
        deck.add_tile(t)

    deck.set_instruments([FLUKE_123])                  # the OpenLCR is not listed (yet)
    assert deck.tiles() == [t1, t3]
    assert len(deck.tile_widgets()) == 2
    state = deck.export_state()
    assert [MeterTileConfig.from_dict(d) for d in state["tiles"]] == [t1, t2, t3]
    deck.save_layout("bench")                           # a layout saved meanwhile keeps it too
    assert [MeterTileConfig.from_dict(d) for d in deck._saved_layouts["bench"]["tiles"]] == [t1, t2, t3]

    deck.set_instruments([FLUKE_123, OPENLCR])         # it arrives: back in its place
    assert deck.tiles() == [t1, t2, t3]

    # Recalling a layout and loading a saved state park the same way; neither drops it
    deck.set_instruments([FLUKE_123])
    assert deck.recall_layout("bench")
    assert deck.tiles() == [t1, t3]
    restored = MeterWatchDeck([FLUKE_123])
    qtbot.addWidget(restored)
    restored.load_state(state)
    assert restored.tiles() == [t1, t3]
    restored.set_instruments([FLUKE_123, OPENLCR])
    assert restored.tiles() == [t1, t2, t3]

    # A preset is the deck's own choice of tiles: nothing stays parked behind it
    deck.set_preset("overview")
    deck.set_instruments([FLUKE_123, OPENLCR])
    assert all(t.instrument in ("fluke123", "openlcr", HANTEK.id) for t in deck.tiles())
    assert deck._parked_tiles == []


def test_deck_adjustable_columns_rearrange_grid_positions(qtbot):
    deck = MeterWatchDeck([FLUKE_123, FLUKE_199C, OPENLCR])
    qtbot.addWidget(deck)
    deck.resize(1200, 400)
    deck.set_preset("all_channels")  # 6 tiles
    assert len(deck.tile_widgets()) == 6

    def positions() -> list[tuple[int, int]]:
        return [deck._grid.getItemPosition(i)[:2] for i in range(deck._grid.count())]

    deck.set_columns("auto")
    assert deck.effective_columns() == 4  # >= 4 tiles and width >= 1100
    assert positions() == [(0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1)]

    deck.set_columns(2)
    assert deck.effective_columns() == 2
    assert positions() == [(0, 0), (0, 1), (1, 0), (1, 1), (2, 0), (2, 1)]

    deck.set_columns(3)
    assert deck.effective_columns() == 3
    assert positions() == [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1), (1, 2)]

    deck.set_columns(4)
    assert deck.effective_columns() == 4
    assert positions() == [(0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1)]


def test_deck_collapse_and_expand(qtbot):
    deck = MeterWatchDeck([FLUKE_123])
    qtbot.addWidget(deck)
    deck.show()

    assert not deck.is_collapsed()
    assert not deck._grid_scroll.isHidden()
    assert deck.collapse_button.text() == "Hide Tiles"

    deck.collapse_button.click()
    assert deck.is_collapsed()
    assert deck._grid_scroll.isHidden()
    assert deck.collapse_button.text() == "Show Tiles"

    deck.collapse_button.click()
    assert not deck.is_collapsed()
    assert not deck._grid_scroll.isHidden()
    assert deck.collapse_button.text() == "Hide Tiles"


# ---- MetersPage integration, live readings, selection, Live All, zero Hantek duplication ---------

def test_meters_page_excludes_hantek_and_handles_empty_state(make_meters_page):
    page, fluke_workers, lcr_workers, _lcr_panels = make_meters_page()
    assert page.panels == {}
    assert page.current() is None
    assert page.stack.currentWidget() is page.empty_widget
    assert page.visible_plot() is None

    # Passing HANTEK alongside real meters must NEVER create a Hantek panel
    page.set_instruments([HANTEK, FLUKE_123, FLUKE_199C, OPENLCR])
    assert HANTEK.id not in page.panels
    assert set(page.panels) == {"fluke123", "fluke199c", "openlcr"}
    assert page.ordered_ids() == ["fluke123", "fluke199c", "openlcr"]
    assert len(fluke_workers) == 2
    assert len(lcr_workers) == 1
    assert page.current() == "fluke123"
    assert page.visible_plot() is page.panel_for("fluke123").view

    # Service status mentioning Hantek must never trigger refresh or add Hantek
    status = {
        "usb": "ok",
        "instruments": {
            HANTEK.id: _service_slot(HANTEK.id, "dso2d15", None),
            "fluke123": _service_slot("fluke123", "fluke123", "COM6"),
            "fluke199c": _service_slot("fluke199c", "fluke199c", "COM7"),
            "openlcr": _service_slot("openlcr", "openlcr", "COM9"),
        },
    }
    assert page._needs_service_refresh(status) is False
    page.set_status(status, ME)
    assert [c.id for c in page._service_instruments()] == ["fluke123", "fluke199c", "openlcr"]


def test_meters_page_live_readings_update_fluke_and_openlcr_tiles(make_meters_page):
    page, fluke_workers, _lcr_workers, lcr_panels = make_meters_page(FLUKE_123, FLUKE_199C, OPENLCR)
    page.deck.set_preset("all_channels")
    # Also add OpenLCR z and theta tiles to inspect all 4 OpenLCR reading types
    page.deck.add_tile(MeterTileConfig("openlcr", "z"))
    page.deck.add_tile(MeterTileConfig("openlcr", "theta"))

    tiles = {(t.config.instrument, t.config.reading): t for t in page.deck.tile_widgets()}

    # Fluke 123 A.main + B.main readings
    w123 = next(w for w in fluke_workers if w.instrument_id == "fluke123")
    w123.readings.emit({"A.main": 3.3, "B.main": 5.0})
    assert tiles[("fluke123", "A.main")].value_label.text() == "3.3"
    assert tiles[("fluke123", "B.main")].value_label.text() == "5"

    # Fluke 199C reading_info + held + readings
    w199 = next(w for w in fluke_workers if w.instrument_id == "fluke199c")
    w199.reading_info.emit({"R1": ("A", "V"), "R2": ("B", "Ohm")})
    w199.held.emit(True)
    w199.readings.emit({"R1": 12.5, "R2": 1200.0})
    w199.readings.emit({"R1": 13.5, "R2": 800.0})

    r1_tile = tiles[("fluke199c", "R1")]
    r2_tile = tiles[("fluke199c", "R2")]
    assert r1_tile.value_label.text() == "13.5 V"
    assert "HELD" in r1_tile.badge_label.text()
    assert r1_tile.sparkline.min_val == pytest.approx(12.5)
    assert r1_tile.sparkline.avg_val == pytest.approx(13.0)
    assert r1_tile.sparkline.max_val == pytest.approx(13.5)
    assert "12.5 V" in r1_tile.stats_label.text()
    assert r2_tile.value_label.text() == "800 Ω"

    # OpenLCR reading updates
    lcr_panel = lcr_panels[0]
    lcr_panel.reading_updated.emit(
        _make_lcr_reading(
            freq_hz=1000,
            state="stable",
            param="C",
            value=4.7e-6,
            unit="F",
            sec_param="ESR",
            sec_value=0.12,
            sec_unit="Ohm",
            z_ohm=1200.0,
            theta_deg=-89.5,
        )
    )

    p_tile = tiles[("openlcr", "primary")]
    s_tile = tiles[("openlcr", "secondary")]
    z_tile = tiles[("openlcr", "z")]
    th_tile = tiles[("openlcr", "theta")]

    assert p_tile.value_label.text() == "4.7 µF"
    assert "1 kHz" in p_tile.badge_label.text()
    assert "STABLE" in p_tile.badge_label.text()
    assert "ESR" in p_tile.secondary_label.text()
    assert "120 mΩ" in p_tile.secondary_label.text()
    assert s_tile.value_label.text() == "120 mΩ"
    assert z_tile.value_label.text() == "1.2 kΩ"
    assert th_tile.value_label.text() == "-89.5 °"

    # Open leads -> None renders as "–" and badge shows OPEN
    lcr_panel.reading_updated.emit(
        _make_lcr_reading(state="open", value=None, sec_value=None, z_ohm=None, theta_deg=None)
    )
    assert p_tile.value_label.text() == "–"
    assert "OPEN" in p_tile.badge_label.text()


def test_tile_click_and_meter_bar_selection_even_when_collapsed(qtbot, make_meters_page):
    page, _fw, _lw, lcr_panels = make_meters_page(FLUKE_123, FLUKE_124, OPENLCR)
    page.show()

    # Protocol-compatible sibling gets explicit tooltip on meter bar button
    assert "protocol-compatible" in page._meter_buttons["fluke124"].toolTip()
    assert "protocol-compatible" not in page._meter_buttons["fluke123"].toolTip()

    # Clicking OpenLCR tile activates OpenLCR workbench panel below
    tiles = {t.config.instrument: t for t in page.deck.tile_widgets()}
    qtbot.mouseClick(tiles["openlcr"], Qt.LeftButton)
    assert page.current() == "openlcr"
    assert page.stack.currentWidget() is lcr_panels[0]
    assert tiles["openlcr"]._active is True
    assert tiles["fluke123"]._active is False

    # Collapse deck and switch meters via the slim active meter bar
    page.deck.set_collapsed(True)
    assert page.deck._grid_scroll.isHidden()
    page._meter_buttons["fluke124"].click()
    assert page.current() == "fluke124"
    assert page.stack.currentWidget() is page.panel_for("fluke124")
    assert page.display_name("fluke124") == "Fluke 124"


def test_live_all_toggle_starts_and_stops_polling_and_persists_layout(make_meters_page):
    page, fluke_workers, _lw, lcr_panels = make_meters_page(FLUKE_123, FLUKE_199C, OPENLCR)
    # Remove Fluke 199C tile from deck -> Live All should only poll Fluke meters with deck tiles + OpenLCR
    page.deck.set_preset("custom")
    for tile in list(page.deck.tiles()):
        if tile.instrument == "fluke199c":
            page.deck.remove_tile(tile)

    w123 = next(w for w in fluke_workers if w.instrument_id == "fluke123")
    w199 = next(w for w in fluke_workers if w.instrument_id == "fluke199c")
    lcr_panel = lcr_panels[0]

    page.deck.live_all_button.click()
    assert page.is_live_all() is True
    assert "poll_readings 1.0" in w123.calls
    assert "poll_readings 1.0" not in w199.calls
    assert "start_polling 0.5" in lcr_panel.calls

    page.deck.live_all_button.click()
    assert page.is_live_all() is False
    assert "stop_polling" in w123.calls
    assert "stop_polling" in lcr_panel.calls

    # Theme switching, status updates, and clean shutdown
    page.set_status(
        {
            "usb": "ok",
            "instruments": {
                "fluke123": _service_slot("fluke123", "fluke123", "COM6", state="error", error="Port missing"),
                "fluke199c": _service_slot("fluke199c", "fluke199c", "COM7"),
                "openlcr": _service_slot("openlcr", "openlcr", "COM9"),
            },
        },
        ME,
    )
    assert lcr_panel.last_status is not None
    page.apply_theme(False)
    assert lcr_panel.dark is False
    page.apply_theme(True)
    assert lcr_panel.dark is True

    # Layout changes saved to DeskConfig file
    assert Path(page.config.path).exists()
    assert page.shutdown() is True
    assert "shutdown" in w123.calls
    assert "shutdown" in w199.calls
    assert "shutdown" in lcr_panel.calls


@pytest.mark.parametrize("signal, args", [
    ("readings_failed", ()), ("readings_stale", ("the display changed",)), ("failed", ("no answer",)),
    ("settings_write_failed", ("the service is gone", 1, None)), ("readings_paused", ("recording",)),
])
def test_fluke_tiles_are_marked_old_when_no_new_numbers_come(make_meters_page, signal, args):
    page, workers, _lw, _lp = make_meters_page(FLUKE_123)
    worker = workers[0]
    worker.readings.emit({"A.main": 3.3})
    tile = next(t for t in page.deck.tile_widgets() if t.config.reading == "A.main")
    getattr(worker, signal).emit(*args)
    assert tile.badge_label.text() == "LAST VALUE" and tile.value_label.text() == "3.3"
    worker.readings.emit({"A.main": 3.4})
    assert tile.badge_label.text() == "Scope"


@pytest.mark.parametrize("extra", [
    {"state": "error", "error": "unplugged"}, {"retiring": True},
    {"holder": {"pid": ME + 1, "kind": "cli", "name": "script"}},
])
def test_tiles_are_marked_old_when_the_service_says_the_meter_is_not_readable(make_meters_page, extra):
    page, workers, _lw, lcr_panels = make_meters_page(FLUKE_123, OPENLCR)
    workers[0].readings.emit({"A.main": 3.3})
    lcr_panels[0].reading_updated.emit(_make_lcr_reading(state="open", value=None, sec_value=None))
    tiles = {(t.config.instrument, t.config.reading): t for t in page.deck.tile_widgets()}
    page._service = {"instruments": {
        "fluke123": _service_slot("fluke123", "fluke123", "COM6", **extra),
        "openlcr": _service_slot("openlcr", "openlcr", "COM9", **extra),
    }}
    page._me_pid = ME
    page._apply_current_status()
    assert tiles[("fluke123", "A.main")].badge_label.text() == "LAST VALUE"
    assert tiles[("openlcr", "primary")].badge_label.text() == "LAST VALUE"      # "OPEN" is not claimed either


class _SignallingOpenLcrWorker(StubOpenLcrWorker):
    """The signals the real OpenLcrPanel listens to; its requests do nothing."""

    reading_ready = Signal(object)
    config_ready = Signal(object)
    identity_ready = Signal(object)
    sweep_point = Signal(object)
    sweep_finished = Signal(object)
    batch_finished = Signal(object, int)
    screen_ready = Signal(bytes)
    contact_lost = Signal()
    busy = Signal(bool)
    failed = Signal(str)
    message = Signal(str)

    def poll_readings(self, interval_s: float) -> None: pass
    def stop_polling(self) -> None: pass
    def start_auto_batch(self, params: dict) -> None: pass
    def stop_auto_batch(self) -> None: pass
    def start_sweep(self, params: dict) -> None: pass


def test_openlcr_tiles_are_marked_old_when_its_panel_says_no_reading_comes(qtbot, tmp_path, registry):
    """With the real panel and the signals of its worker: lost contact, a failed read, a sweep, Auto-Stab."""
    from metrideck.desk.openlcr_panel import OpenLcrPanel

    registry(OPENLCR)
    workers = []

    def make_worker(cfg):
        workers.append(_SignallingOpenLcrWorker(cfg))
        return workers[-1]

    page = MetersPage(Library(tmp_path / "library"), DeskConfig(path=tmp_path / "d.json"), _TestFlukeWorker,
                      make_worker, make_openlcr_panel=OpenLcrPanel, logs_dir=tmp_path / "logs")
    qtbot.addWidget(page)
    panel, worker = page.panels["openlcr"], workers[0]
    tile = next(t for t in page.deck.tile_widgets() if t.config.reading == "primary")

    def auto_batch():
        panel.auto_batch_button.click()
        worker.busy.emit(True)
        worker.busy.emit(False)
        panel.auto_batch_button.click()

    def sweep():
        panel.run_sweep_button.click()
        worker.busy.emit(True)
        worker.busy.emit(False)

    for lose in (worker.contact_lost.emit, lambda: worker.failed.emit("garbled"), auto_batch, sweep):
        worker.reading_ready.emit(_make_lcr_reading())
        assert "STABLE" in tile.badge_label.text()
        lose()
        assert tile.badge_label.text() == "LAST VALUE"
    worker.reading_ready.emit(_make_lcr_reading())
    worker.busy.emit(True)                          # an ordinary short job is no reason
    assert "STABLE" in tile.badge_label.text()
    assert page.shutdown()
