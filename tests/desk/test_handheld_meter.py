"""The multimeter of a handheld scope in the desktop: it shows readings, and never stops the scope by itself."""
import threading
import time

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from metrideck.datalog import ScpiScopeSource  # noqa: E402
from metrideck.desk.handheld_meter_panel import HandheldMeterPanel  # noqa: E402
from metrideck.desk.log_tab import LogTab  # noqa: E402
from metrideck.desk.meter_deck import MeterWatchDeck, available_readings_for  # noqa: E402
from metrideck.desk.scpi_scope_panel import ScpiScopePanel  # noqa: E402
from metrideck.instruments.models import get_model  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig, add_instrument  # noqa: E402
from metrideck.instruments.scpi_scopes.hantek_2xx2 import FakeHantek2xx2, Hantek2xx2  # noqa: E402
from metrideck.service.server import ScopeService  # noqa: E402
from metrideck.transport import FakeScpiTransport  # noqa: E402

from .test_window import made  # noqa: E402, F401 - the fixture

HANDHELD = InstrumentConfig("handheld", "hantek-2xx2", port="COM7")
CHANGES = ("SYST:MODE ", "CONF:", "RUN", "STOP", "SING", "AUT")


def changes(link) -> list[str]:
    return [part for line in link.commands for part in line.split(";") if part.startswith(CHANGES)]


@pytest.fixture
def rig(qtbot):
    sim = FakeHantek2xx2()
    link = FakeScpiTransport(sim.handle)
    deck = MeterWatchDeck()
    qtbot.addWidget(deck)
    deck.set_instruments([HANDHELD])
    panel = HandheldMeterPanel(HANDHELD, driver=Hantek2xx2(link))
    qtbot.addWidget(panel)
    panel.readings_updated.connect(lambda values: deck.update_scpi_readings(HANDHELD.id, values))
    panel.said = []
    panel.message.connect(panel.said.append)

    def idle():
        qtbot.waitUntil(lambda: not panel._busy and not panel._op_queue, timeout=5000)

    yield panel, sim, link, deck, idle
    panel.shutdown()
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=5000)


def test_reading_leaves_a_scope_that_is_in_use_alone(rig):
    panel, sim, link, deck, idle = rig
    for _ in range(3):
        panel._on_poll_tick()
        idle()
    panel.read_button.click()
    idle()
    assert sim.mode == "SCOP" and sim.running and changes(link) == [] and panel.said == []
    assert "oscilloscope is selected" in panel._mode_note.text() and panel._meter_value_label.text() == "–"
    assert not panel._set_mode_button.isEnabled() and panel.switch_button.text() == "Switch to multimeter"


def test_to_the_multimeter_and_back(rig, qtbot):
    panel, sim, _link, deck, idle = rig
    panel._on_poll_tick()
    idle()
    panel._func_combo.setCurrentText("RES")
    sim.reading = 4700.0
    with qtbot.waitSignal(panel.scope_stops):
        panel.switch_button.click()
    qtbot.waitUntil(lambda: panel._meter_value_label.text() != "–", timeout=5000)
    assert (sim.mode, sim.function) == ("DMM", "RES")
    assert panel._meter_value_label.text().startswith("4.7") and "Ω" in panel._meter_value_label.text()
    assert panel._meter_badge_label.text() == "RES" and panel._mode_note.isHidden()
    assert deck.tile_widgets()[0].badge_label.text() == "SCPI"
    panel.switch_button.click()                             # "Back to oscilloscope"
    qtbot.waitUntil(lambda: panel._mode == "SCOP", timeout=5000)
    idle()
    assert sim.mode == "SCOP" and sim.running and panel._meter_value_label.text() == "–"
    assert deck.tile_widgets()[0].badge_label.text() == "LAST VALUE" and panel.said == [] and sim.unknown == []


def test_a_key_pressed_at_the_instrument_is_followed(rig):
    panel, sim, _link, _deck, idle = rig
    sim.mode, sim.function, sim.reading = "DMM", "CAP", 1e-6
    panel._on_poll_tick()
    idle()
    assert panel._func_combo.currentText() == "CAP" and "uF" in panel._meter_value_label.text()
    panel._func_combo.setCurrentText("VAC")
    panel._func_combo.activated.emit(panel._func_combo.currentIndex())
    panel._on_poll_tick()                                   # what somebody is choosing stays
    idle()
    assert panel._func_combo.currentText() == "VAC"
    panel._set_mode_button.click()
    idle()
    assert sim.function == "VOLT:AC"
    sim.mode, sim.running = "SCOP", True                    # Scope was pressed, and this panel has not seen it yet
    panel._set_mode_button.click()
    idle()
    assert sim.mode == "SCOP" and sim.running and "Switch to multimeter" in panel.said[-1]
    sim.mode, sim.reading = "DMM", None
    panel._on_poll_tick()
    idle()
    assert panel._meter_value_label.text() == "OL"


def test_the_deck_and_the_log_offer_the_multimeter(rig, qtbot):
    _panel, _sim, _link, deck, _idle = rig
    assert available_readings_for(HANDHELD) == [("primary", "Multimeter")]
    assert [(tile.instrument, tile.reading) for tile in deck.tiles()] == [("handheld", "primary")]
    assert deck.tile_widgets()[0].reading_button.text() == "DMM"
    assert not any(get_model(m).has_multimeter for m in ("dso2d15", "fluke123", "siglent-sds800x-hd", "owon-xdm1041"))


def test_a_log_never_switches_the_instrument():
    sim = FakeHantek2xx2()
    link = FakeScpiTransport(sim.handle)
    source = ScpiScopeSource(Hantek2xx2(link), "handheld")
    names = ["primary", "ch1.vpp"]
    assert source.units(names) == {"primary": None, "ch1.vpp": "V"}
    row = source.read(names)
    assert row["primary"] == (None, "the oscilloscope is selected, not the multimeter")
    assert row["ch1.vpp"][0] == pytest.approx(2, abs=0.1) and source.slot_sources() == {}
    sim.mode, sim.function, sim.reading = "DMM", "RES", 4700.0
    row = source.read(names)
    assert row == {"primary": (4700.0, None), "ch1.vpp": (None, "the multimeter is selected, not the oscilloscope")}
    assert source.slot_sources() == {"primary": ("RES", "Ω")}
    sim.reading = None
    assert source.read(["primary"]) == {"primary": (None, "overload")} and source.slot_sources() == {}
    sim.mode = "GEN"
    assert "signal generator" in source.read(["primary"])["primary"][1]
    assert changes(link) == []


def test_both_pages_share_one_instrument(made, qtbot):  # noqa: F811
    from metrideck.service.launch import service_dir

    win, _worker, _cfg = made
    sim = FakeHantek2xx2()
    add_instrument("hantek-2xx2", port="COM7", id="handheld")
    opened = []

    def open_link(cfg):
        opened.append(cfg.id)
        return FakeScpiTransport(sim.handle, resource_name=cfg.endpoint)

    service = ScopeService(lambda _sn, _t: FakeScpiTransport(lambda _c: "Hantek,DSO2D15,0,3.0"),
                           endpoint_dir=service_dir(), idle_s=60.0, instruments=[HANDHELD], open_fluke_link=open_link)
    service.start()
    win.instruments_page._on_instruments_changed("")
    try:
        scope, meter = win.instruments_page.panels["handheld"], win.meters_page.panels["handheld"]
        assert isinstance(scope, ScpiScopePanel) and isinstance(meter, HandheldMeterPanel)
        assert "handheld" in win.instruments_page.ordered_ids() and "handheld" in win.meters_page.ordered_ids()
        assert win.instruments_page.bench_page._all_panels()["handheld"] is scope
        said = []
        scope.message.connect(said.append)
        meter.message.connect(said.append)
        scope.live_button.setChecked(True)
        qtbot.waitUntil(lambda: scope.last_capture is not None, timeout=5000)
        meter.request_read()
        qtbot.waitUntil(lambda: meter._mode == "SCOP", timeout=5000)
        meter.switch_button.click()
        qtbot.waitUntil(lambda: meter._meter_value_label.text() != "–", timeout=5000)
        qtbot.waitUntil(lambda: not scope.saves_pending(), timeout=5000)
        assert not scope.live_button.isChecked() and said == []         # Live ended first, without an error
        scope.run_button.click()
        qtbot.waitUntil(lambda: sim.mode == "SCOP", timeout=5000)
        meter.request_read()
        qtbot.waitUntil(lambda: meter._mode == "SCOP", timeout=5000)
        assert opened == ["handheld"] and said == []
    finally:
        for page in (win.instruments_page, win.meters_page):
            page.panels["handheld"].shutdown()
        qtbot.waitUntil(lambda: not scope.saves_pending() and not meter.saves_pending(), timeout=5000)
        service.stop()


def test_removing_it_takes_both_pages_away(made, qtbot):  # noqa: F811
    from metrideck.instruments.registry import remove_instrument

    win, _worker, _cfg = made
    add_instrument("hantek-2xx2", port="COM7", id="handheld")
    win.instruments_page._on_instruments_changed("")
    assert "handheld" in win.instruments_page.panels and "handheld" in win.meters_page.panels
    remove_instrument("handheld")
    win.instruments_page._on_instruments_changed("")
    assert "handheld" not in win.instruments_page.panels and "handheld" not in win.meters_page.panels


def test_the_log_tab_says_when_the_multimeter_can_be_read(made):  # noqa: F811
    win, _worker, _cfg = made
    tab: LogTab = win.log_tab
    tab.set_instruments([("handheld", "hantek-2xx2")])
    box = tab.reading_checks["handheld:primary"]
    assert box.text() == "Multimeter" and "while" in box.toolTip() and "handheld:ch2.freq" in tab.reading_checks


def test_a_slow_reading_does_not_cost_the_next_turn(rig, qtbot, monkeypatch):
    panel, _sim, _link, _deck, idle = rig
    done, go = [], threading.Event()
    monkeypatch.setattr(panel, "request_read", lambda *, kind="read": panel._enqueue(
        kind, lambda _drv: go.wait(5), lambda _res, _err: done.append(time.monotonic())))
    panel.start_polling(30)
    panel._on_poll_tick()
    panel._on_poll_tick()                                   # the timer, while that reading still runs
    go.set()
    qtbot.waitUntil(lambda: len(done) == 2, timeout=5000)   # not only after another 30 s
    assert done[1] - done[0] >= 0.2                         # other programs get their turn
    qtbot.wait(400)
    assert len(done) == 2
    go.clear()
    panel._on_poll_tick()
    panel._on_poll_tick()
    panel.stop_polling()
    go.set()
    idle()
    qtbot.wait(400)
    assert len(done) == 3
