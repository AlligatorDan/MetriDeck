"""Meters: a value on screen belongs to the quantity, the unit and the instrument it stands under, or says that it is old."""
import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from metrideck.desk.fluke_worker import _jumped  # noqa: E402
from metrideck.desk.meter_deck import MeterTileConfig, MeterWatchDeck  # noqa: E402
from metrideck.desk.scpi_panel import ScpiInstrumentPanel  # noqa: E402
from metrideck.errors import ScopeTimeout  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402

SDM = InstrumentConfig("sdm", "siglent-sdm3045x", address="tcp://192.0.2.77:5025")


@pytest.fixture
def meter(qtbot):
    deck = MeterWatchDeck()
    qtbot.addWidget(deck)
    deck.set_instruments([SDM])
    panel = ScpiInstrumentPanel(SDM, fake=True)
    qtbot.addWidget(panel)
    panel.readings_updated.connect(lambda vals: deck.update_scpi_readings(SDM.id, vals))

    def read() -> str:
        panel.read_button.click()
        qtbot.waitUntil(lambda: not panel._busy and not panel._op_queue, timeout=5000)
        return panel._meter_value_label.text()

    yield panel, deck.tile_widgets()[0], read
    panel.shutdown()


def test_a_value_goes_with_the_quantity_it_was_read_for(meter):
    panel, tile, read = meter
    first = read()
    assert first.startswith("3.301") and tile.badge_label.text() == "SCPI"
    panel._field_buttons["vac"].click()
    assert panel._meter_field_label.text() == "VAC" and panel._meter_value_label.text() == "–"
    assert tile.badge_label.text() == "LAST VALUE"
    assert read().startswith("1.167") and tile.badge_label.text() == "LAST VALUE"
    panel._field_buttons["primary"].click()
    assert read() == first and tile.badge_label.text() == "SCPI"


def test_a_value_goes_when_the_function_of_the_meter_changes(qtbot, meter):
    panel, tile, read = meter
    read()
    panel._func_combo.setCurrentIndex(1)
    panel.request_set_function()
    qtbot.waitUntil(lambda: not panel._busy, timeout=5000)
    assert panel._meter_value_label.text() == "–" and tile.badge_label.text() == "LAST VALUE"


def test_the_last_value_does_not_look_current_once_the_meter_is_gone(meter):
    panel, tile, read = meter
    first = read()
    panel._on_meter_read_done(None, str(ScopeTimeout("no answer")))
    panel._on_meter_read_done(None, "no answer")
    assert panel._meter_value_label.text() == f"Last: {first}" and panel._meter_badge_label.text() == "No reading"
    assert tile.badge_label.text() == "LAST VALUE"
    assert read() == first and panel._meter_badge_label.text() == "OK"


def test_a_reading_that_comes_after_another_quantity_was_chosen_is_not_shown(meter):
    panel, _tile, read = meter
    read()
    late = []
    panel.readings_updated.connect(late.append)
    from metrideck.drivers.protocols import Measurement
    panel._field_buttons["freq"].click()
    panel._on_meter_read_done(("primary", Measurement(5.0, unit="V", mode="")), "")
    assert panel._meter_value_label.text() == "–" and late == [{}]


# ---- the Watch tab

def test_two_instruments_of_one_model_can_be_told_apart(qtbot):
    deck = MeterWatchDeck()
    qtbot.addWidget(deck)
    one, two = InstrumentConfig("bench", "fluke123", "COM8"), InstrumentConfig("van", "fluke123", "COM9")
    deck.set_instruments([one])
    assert "bench" not in deck.tile_widgets()[0].title_label.text()
    deck.set_instruments([one, two, InstrumentConfig("lcr", "openlcr", "COM12")])
    titles = [w.title_label.text() for w in deck.tile_widgets()]
    assert "(bench)" in titles[0] and "(van)" in titles[1] and "(lcr)" not in titles[2]


def test_a_tile_does_not_come_back_for_another_model_with_the_same_name(qtbot):
    deck = MeterWatchDeck()
    qtbot.addWidget(deck)
    old = InstrumentConfig("bench", "fluke123", "COM8")
    deck.set_instruments([old])
    deck.set_preset("custom")
    deck.add_tile(MeterTileConfig("bench", "B.main"))
    deck.set_instruments([])
    deck.set_instruments([old])
    assert any(t.reading == "B.main" for t in deck.tiles())         # the same one: its tile is back
    deck.set_instruments([])
    deck.set_instruments([InstrumentConfig("bench", "openlcr", "COM12")])
    assert not any(t.reading.endswith(".main") for t in deck.tiles())


# ---- the Fluke 123: numbers without a unit

@pytest.mark.parametrize("before, now, jumped", [(1.0, 1.9, False), (1.0, 2.1, True), (1.0, 0.6, False), (1.0, 0.4, True),
                                                 (1.0, -1.0, True), (0.0, 0.0, False), (0.0, 0.1, True), (None, 1.0, True),
                                                 (1.0, None, True), (None, None, False)])
def test_what_counts_as_a_jump(before, now, jumped):
    assert _jumped(before, now) is jumped


def test_a_jump_of_a_fluke_123_reads_its_unit_again_before_the_value_is_shown(qtbot, monkeypatch):
    from metrideck.desk import fluke_worker as fw
    from metrideck.instruments.fluke.codec import edit_setup
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
    from metrideck.instruments.fluke.sim123 import fake_link

    monkeypatch.setattr(fw, "POLL_JUMP_REFRESH_S", 0.0)
    link = fake_link()
    meter = FlukeScopeMeter(link)
    worker = fw.FlukeWorker(InstrumentConfig("f", "fluke123", "COM8"), connect=lambda *_a, **_kw: meter)
    events = []
    worker.settings.connect(lambda s: events.append(("unit", s["A function"] if "A function" in s else str(s))))
    worker.readings.connect(lambda r: events.append(("value", r["A.main"])))
    worker._polling = True
    worker._poll_settings_next = 0.0
    worker._poll_tick()
    worker._poll_tick()
    assert [e[0] for e in events] == ["unit", "value", "value"]     # the setup is not read at every look
    read = meter.readings
    monkeypatch.setattr(meter, "readings", lambda *a: {**read(*a), "A.main": 50.0})
    link._port.setup = edit_setup(link._port.setup, {12: bytes.fromhex("0b0a01020101")})        # V AC -> Hz, at the meter
    worker._poll_tick()
    assert [e[0] for e in events[3:]] == ["unit", "value"] and "Hz" in events[3][1]
    worker._cleanup()
