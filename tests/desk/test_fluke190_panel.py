r"""The Fluke 190 Series II through the Scope Desk GUI (slice 3b-iii).

The panel, the Capture tab's list and the Log tab follow the meter's model (`MODELS[...]` and the
meter's own profile), not the Fluke 123's shape: inputs A-D for a four-channel Series II, its four
display slots as readings, no Min/Max control, no decoded 123 settings, and the meter's own HOLD
said while its status reports one. A service-reported 190 - which the instrument registry cannot
hold - shows in the Capture tab, captures through the service, and enters the Library once.

Isolation, as the other desk tests: the autouse fixtures of `tests/desk/conftest.py` give a private
empty instrument list and desk config; every service here is an in-process `ScopeService` on the
simulated meters of `sim123`/`sim190`, publishing in a private `METRIDECK_SERVICE_DIR` and stopped
at teardown; `launch.start_service` is patched to refuse, so nothing can spawn the user's service.
Nothing opens a serial port, a real service, %APPDATA%\MetriDeck or Documents\MetriDeck."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from metrideck.records import report  # noqa: E402
from PySide6.QtCore import QPoint, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from metrideck.desk.fluke_panel import FlukePanel  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.instruments_page import InstrumentsPage  # noqa: E402
from metrideck.records.library import Library  # noqa: E402
from metrideck.desk.log_worker import LogWorker  # noqa: E402
from metrideck.instruments.fluke.scopemeter import HELD_MESSAGE  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402
from metrideck.waveform import Capture, Trace  # noqa: E402

from fluke.test_190_layers import (  # noqa: E402
    TREND_HEADER_123,
    csv_rows,
    no_meter_pauses,
    trend_header_190,
)

from .test_fluke_panel import StubFlukeWorker, menu_action, until  # noqa: E402
from .test_instruments_page import StubCaptureTab  # noqa: E402

FLUKE123 = InstrumentConfig("fluke123", "fluke123", "COM6")
FLUKE190 = InstrumentConfig("fluke190", "fluke190", "FAKE190")
FLUKE190_2CH = InstrumentConfig("fluke190-2ch", "fluke190-2ch", "FAKE190")
NOW = datetime(2026, 12, 4, 10, 0)


def _refuse_start(*args, **kwargs):
    raise AssertionError("a desk test tried to start a MetriDeck service of its own")


@pytest.fixture
def library(tmp_path) -> Library:
    return Library(tmp_path / "library")


@pytest.fixture
def fake_190_service(monkeypatch, tmp_path):
    """The fake service of the fluke tests, in this process: `service.app._instruments(fake=True)` with
    `METRIDECK_FAKE_FLUKE190=1`, so it serves the simulated scope, a simulated 123 and a simulated
    four-channel 190 slot (`fluke190` on port `FAKE190`). It publishes in a private service folder
    that is also what `METRIDECK_SERVICE_DIR` points at, and is stopped at teardown."""
    from metrideck.fake import FakeTransport
    from metrideck.service import app as service_app, launch
    from metrideck.service.server import ScopeService

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "service"))
    monkeypatch.setattr(launch, "start_service", _refuse_start)
    no_meter_pauses(monkeypatch)
    monkeypatch.setenv("METRIDECK_FAKE_FLUKE190", "1")
    service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=None,
                           endpoint_dir=tmp_path / "service", **service_app._instruments(fake=True))
    service.start()
    try:
        yield service
    finally:
        service.stop()


@pytest.fixture
def held_190_service(monkeypatch, tmp_path):
    """A service of this test's own with one simulated 190 slot left in HOLD (the meter on the bench
    was frozen), as `test_190_layers.py`'s `service_with_held_190` builds one."""
    from metrideck.fake import FakeTransport
    from metrideck.instruments.fluke.link import SerialLink
    from metrideck.instruments.fluke.profiles import PROFILE_190_II
    from metrideck.instruments.fluke.sim190 import FakeFluke190Port
    from metrideck.service import launch
    from metrideck.service.server import ScopeService

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "service"))
    monkeypatch.setattr(launch, "start_service", _refuse_start)
    no_meter_pauses(monkeypatch)

    port = FakeFluke190Port(channels=4)
    port.in_hold = True

    def open_link(config: InstrumentConfig) -> SerialLink:
        link = SerialLink(config.port, profile=PROFILE_190_II, open_port=lambda *a, **k: port)
        link.open()
        return link

    service = ScopeService(lambda resource, ms: FakeTransport(), instruments=[FLUKE190],
                           open_fluke_link=open_link, idle_s=None, endpoint_dir=tmp_path / "service")
    service.start()
    try:
        yield service, port
    finally:
        service.stop()


@pytest.fixture
def trend_190_service(monkeypatch, tmp_path):
    """`fake_190_service`'s instruments with both simulated Flukes in TrendPlot mode: the 190's TrendPlot
    traces hold a record to download (the `mode="trend"` knob `test_190_layers.py`'s trend-download test
    uses), and the 123's decoded settings say its TrendPlot is on - so one service answers both halves of
    the review I1 panel test."""
    from metrideck.fake import FakeTransport
    from metrideck.instruments.fluke import sim123, sim190
    from metrideck.service import app as service_app, launch
    from metrideck.service.server import ScopeService

    monkeypatch.setenv("METRIDECK_SERVICE_DIR", str(tmp_path / "service"))
    monkeypatch.setattr(launch, "start_service", _refuse_start)
    no_meter_pauses(monkeypatch)
    monkeypatch.setenv("METRIDECK_FAKE_FLUKE190", "1")
    arguments = service_app._instruments(fake=True)
    served = arguments["open_fluke_link"]

    def open_link(config: InstrumentConfig):
        if config.model == "fluke190":
            return sim190.fake_link(model="fluke190", mode="trend")
        if config.model == "fluke123":
            return sim123.fake_link(mode="trend")
        return served(config)

    arguments["open_fluke_link"] = open_link
    service = ScopeService(lambda resource, ms: FakeTransport(), idle_s=None,
                           endpoint_dir=tmp_path / "service", **arguments)
    service.start()
    try:
        yield service
    finally:
        service.stop()


def build_panel(qtbot, library: Library, config: InstrumentConfig) -> tuple[FlukePanel, StubFlukeWorker]:
    worker = StubFlukeWorker(config.id)
    panel = FlukePanel(config, library, worker)
    qtbot.addWidget(panel)
    return panel, worker


def capture_labels(panel: FlukePanel) -> set[str]:
    return set(panel.capture_buttons)


def reading_rows(panel: FlukePanel) -> list[str]:
    table = panel.readings_table
    return [table.item(row, 0).text() for row in range(table.rowCount())]


# ---- the panel follows the meter's model ----------------------------------------------------------

def test_190_panel_hides_minmax_and_shows_four_inputs(qtbot, library):
    """A four-channel Series II panel offers inputs A-D (and all four together), shows its four
    display slots as readings, and has no Min/Max control: its model has no min/max record. The 123
    panel is exactly as it is today - A, B and A+B, Min/Max shown, five reading rows by input."""
    panel, _ = build_panel(qtbot, library, FLUKE190)
    assert capture_labels(panel) == {"A", "B", "C", "D", "A+B+C+D"}
    assert panel.capture_buttons["A+B+C+D"].text() == "Capture A+B+C+D"
    assert panel.minmax_check.isHidden()
    assert reading_rows(panel) == ["R1", "R2", "R3", "R4"]

    panel123, _ = build_panel(qtbot, library, FLUKE123)
    assert capture_labels(panel123) == {"A", "B", "A+B"}
    assert not panel123.minmax_check.isHidden()
    assert reading_rows(panel123) == ["Main", "Sub", "Maximum", "Average", "Minimum"]
    # the three names the 123's buttons have always had are those same buttons
    assert panel123.capture_a_button is panel123.capture_buttons["A"]
    assert panel123.capture_b_button is panel123.capture_buttons["B"]
    assert panel123.capture_ab_button is panel123.capture_buttons["A+B"]


def test_two_channel_190_panel_shows_only_inputs_a_and_b(qtbot, library):
    """R5's panel half: the two-channel Series II has inputs A and B - its panel offers no C or D -
    while its readings are still the four display slots and Min/Max is still hidden."""
    panel, _ = build_panel(qtbot, library, FLUKE190_2CH)
    assert capture_labels(panel) == {"A", "B", "A+B"}
    assert not hasattr(panel, "capture_c_button")
    assert panel.minmax_check.isHidden()
    assert reading_rows(panel) == ["R1", "R2", "R3", "R4"]


def test_190_panel_shows_no_decoded_settings(qtbot, library):
    """`decodable_setup=False`: the 123's setup table is not shown and nothing is decoded for this
    meter - the table stays empty and says so - and a 123's decoded settings reaching the panel
    would not be shown as if they were the 190's."""
    panel, worker = build_panel(qtbot, library, FLUKE190)
    panel.refresh_button.click()
    assert panel.setting_values() == {}
    assert "not decoded" in panel.settings_heading.text()
    worker.settings.emit({"A range": "500 mV/div", "Timebase": "500 µs/div"})
    assert panel.setting_values() == {}

    panel123, worker123 = build_panel(qtbot, library, FLUKE123)
    panel123.refresh_button.click()
    assert panel123.setting_values()["Timebase"] == "1 ms/div"      # the 123's table, as today


def test_190_panel_setup_menus_list_fifteen_registers_and_no_clear_memories(qtbot, library):
    """Review I2/I3's panel half: the Store and Recall setup menus carry the registers the meter's profile
    has - 1 to 15 for a Series II (`store_registers`), not the 123's 1 to 10 - and the Meter menu has no
    "Clear memories" at all, because Plan 5 excludes `CM` on this meter. The 123 panel keeps its ten
    registers and its Clear memories action, exactly as its own panel tests pin them."""
    panel, _ = build_panel(qtbot, library, FLUKE190)
    for title in ("store", "recall"):
        submenu = menu_action(panel, title, "setup").menu()
        assert [action.text() for action in submenu.actions()] == [str(n) for n in range(1, 16)]
    assert "Clear memories…" not in [a.text().replace("&", "") for a in panel.meter_menu.actions()]

    panel123, _ = build_panel(qtbot, library, FLUKE123)
    for title in ("store", "recall"):
        submenu = menu_action(panel123, title, "setup").menu()
        assert [action.text() for action in submenu.actions()] == [str(n) for n in range(1, 11)]
    assert "Clear memories…" in [a.text().replace("&", "") for a in panel123.meter_menu.actions()]


def test_recalling_a_setup_holds_the_190_and_shows_the_banner(qtbot, library, fake_190_service):
    """Review I2's other half: a Store then Recall of register 15 reaches the simulated Series II through a
    real worker - the 123's ten-entry menu never offered 15 - and the panel's existing HOLD banner comes up:
    `RS` leaves a Series II held (p. 48) and the refresh that follows a recall reads that."""
    worker = FlukeWorker(FLUKE190).start()
    panel = FlukePanel(FLUKE190, library, worker)
    qtbot.addWidget(panel)
    try:
        menu_action(panel, "store", "setup").menu().actions()[14].trigger()    # register 15
        menu_action(panel, "recall", "setup").menu().actions()[14].trigger()
        until(qtbot, lambda: not panel.held_label.isHidden(), timeout=20000)
        assert panel.held_label.text() == HELD_MESSAGE
        assert panel.last_failure is None
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_panel_shows_hold_and_clears_it_after_arm(qtbot, library, held_190_service):
    """The GUI half of `test_hold_state_visible_and_cleared`: a real worker on a service whose
    simulated 190 is frozen shows `HELD_MESSAGE` after a Refresh, and Arm (`AT`) clears it with no
    further click - the message follows the meter, not the person's mouse."""
    service, port = held_190_service
    worker = FlukeWorker(FLUKE190).start()
    panel = FlukePanel(FLUKE190, library, worker)
    qtbot.addWidget(panel)
    try:
        panel.refresh_button.click()
        until(qtbot, lambda: not panel.held_label.isHidden(), timeout=10000)
        assert panel.held_label.text() == HELD_MESSAGE
        assert port.in_hold is True

        # the hold arrives before the Refresh ends, and Arm is off until it has: on a loaded runner a click in
        # between lands on a disabled button (seen on GitHub's ubuntu runner)
        until(qtbot, panel.arm_button.isEnabled, timeout=10000)
        panel.arm_button.click()                            # AT: the meter runs again, and the message
        until(qtbot, lambda: panel.held_label.isHidden(), timeout=10000)   # goes with it, unprompted
        assert port.in_hold is False

        assert service.status_v2()["instruments"]["fluke190"]["state"] in ("open", "closed")
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_a_status_that_refuses_shows_no_hold(qtbot, library, held_190_service, monkeypatch):
    """Advisory, as the CLI's `_note_held`: a refused status word says nothing about HOLD - the panel
    shows no HOLD message - and the refresh itself carries on and still shows the readings."""
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
    from metrideck.errors import ProtocolError

    _service, port = held_190_service
    real = FlukeScopeMeter.status
    asked: list = []

    def flaky(self):
        asked.append(True)
        if len(asked) == 1:                       # the one status read of this refresh, as a garbled
            raise ProtocolError("simulated: the status word did not answer")   # word does at the link
        return real(self)

    monkeypatch.setattr(FlukeScopeMeter, "status", flaky)
    worker = FlukeWorker(FLUKE190).start()
    panel = FlukePanel(FLUKE190, library, worker)
    qtbot.addWidget(panel)
    try:
        panel.refresh_button.click()
        # Wait for both halves of the refresh, not just the readings: the status word is read after them, and
        # under a loaded test run the readings can reach this window before that read has even started.
        until(qtbot, lambda: asked and panel.reading_values().get("R1") not in (None, ""), timeout=10000)
        assert panel.held_label.isHidden()                          # a failed check claims nothing
        assert asked and port.in_hold is True                       # nothing was cleared by it
    finally:
        monkeypatch.setattr(FlukeScopeMeter, "status", real)
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_a_refused_status_withdraws_an_earlier_hold_claim(qtbot, library, held_190_service, monkeypatch):
    """Advisory both ways. A refresh that read a HOLD shows the message; the next refresh's refused status
    word hides it rather than keeping a claim it can no longer check. Nothing crashes, and that refresh's
    readings still arrive - and the refusal changed nothing on the meter itself."""
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
    from metrideck.errors import ProtocolError

    _service, port = held_190_service
    real = FlukeScopeMeter.status
    refusing = [False]

    def maybe_flaky(self):
        if refusing[0]:
            raise ProtocolError("simulated: the status word did not answer")
        return real(self)

    monkeypatch.setattr(FlukeScopeMeter, "status", maybe_flaky)
    worker = FlukeWorker(FLUKE190).start()
    panel = FlukePanel(FLUKE190, library, worker)
    qtbot.addWidget(panel)
    try:
        panel.refresh_button.click()
        until(qtbot, lambda: not panel.held_label.isHidden(), timeout=10000)   # held, and said

        refusing[0] = True
        panel.refresh_button.click()
        until(qtbot, lambda: panel.held_label.isHidden(), timeout=10000)       # unknown: say nothing
        assert port.in_hold is True
        assert panel.reading_values().get("R1") not in (None, "")
    finally:
        monkeypatch.setattr(FlukeScopeMeter, "status", real)
        assert worker.shutdown(5.0) is True
        panel.shutdown()


# ---- "Download recording" follows the meter (review I1) -------------------------------------------------

def test_190_panel_download_recording_saves_a_log_with_the_190_columns(qtbot, library, trend_190_service,
                                                                       tmp_path):
    """Review I1 end to end: a 190 panel decodes no 123 settings, so "Download recording" is enabled by the
    meter's own TrendPlot probe, read on Refresh through the worker. Clicking it asks for the profile's four
    inputs, and the worker saves the recording as a log with the 190's columns - and, since review I4, with
    times relative to each input's first step and the sidecar saying why."""
    worker = FlukeWorker(FLUKE190).start()
    panel = FlukePanel(FLUKE190, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    try:
        assert not panel.trend_log_button.isEnabled()           # nothing read from the meter yet
        assert "Read the meter first" in panel.trend_log_button.toolTip()
        panel.refresh_button.click()
        until(qtbot, lambda: panel.trend_log_button.isEnabled(), timeout=20000)
        assert panel.setting_values() == {}                     # still no decoded settings anywhere
        assert panel.last_failure is None

        panel.trend_log_button.click()
        until(qtbot, lambda: any("saved as a log" in m for m in panel.messages), timeout=60000)
        logs = list((tmp_path / "logs").glob("*.csv"))
        assert len(logs) == 1
        rows = csv_rows(logs[0])
        assert rows[0] == trend_header_190("ABCD")              # the 190's columns, all four inputs
        assert all(row[0] == "" for row in rows[1:])            # I4: no absolute date invented
        meta = json.loads(logs[0].with_suffix(".json").read_text(encoding="utf-8"))
        assert "relative to each input's first step" in meta["time_note"]
        assert panel.last_failure is None
        until(qtbot, lambda: panel.trend_log_button.isEnabled(), timeout=5000)   # ready for the next download
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_190_panel_download_stays_disabled_while_the_meter_records_nothing(qtbot, library, fake_190_service,
                                                                           tmp_path):
    """The probe says no too: the service's 190 slot in its `scope` mode answers `trend_active()` False, and
    a Refresh keeps the button disabled with the reason in its tooltip - a meter recording nothing is not
    worth asking for, exactly the 123's rule, reached through the meter's own question."""
    worker = FlukeWorker(FLUKE190).start()
    panel = FlukePanel(FLUKE190, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    try:
        panel.refresh_button.click()
        # Wait for the answer itself rather than for the readings: while the refresh is still running the tip
        # says the meter is busy, and only the paint after it says what the meter told us.
        until(qtbot, lambda: "TrendPlot is off" in panel.trend_log_button.toolTip(), timeout=20000)
        assert not panel.trend_log_button.isEnabled()
        assert panel.reading_values().get("R1") not in (None, "")   # the probe changed nothing else
        assert panel.last_failure is None
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_the_123s_download_button_still_follows_its_decoded_settings(qtbot, library, trend_190_service,
                                                                     tmp_path):
    """The 123's path is untouched by I1: its Refresh decodes settings and never probes, the button follows
    the decoded `TrendPlot` entry, and its click downloads `AB` as a log with the 123's columns and its
    absolute meter-clock times - no `time_note`, because the 123's stamp-minus-steps rule stands."""
    worker = FlukeWorker(InstrumentConfig("fluke123", "fluke123", "FAKE")).start()
    panel = FlukePanel(InstrumentConfig("fluke123", "fluke123", "FAKE"), library, worker,
                       logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    try:
        panel.refresh_button.click()
        until(qtbot, lambda: panel.trend_log_button.isEnabled(), timeout=20000)
        assert panel.setting_values().get("TrendPlot") == "on"   # its decoded settings, as ever

        panel.trend_log_button.click()
        until(qtbot, lambda: any("saved as a log" in m for m in panel.messages), timeout=60000)
        logs = list((tmp_path / "logs").glob("*.csv"))
        assert len(logs) == 1
        assert csv_rows(logs[0])[0] == TREND_HEADER_123         # the 123's columns, as ever
        meta = json.loads(logs[0].with_suffix(".json").read_text(encoding="utf-8"))
        assert "time_note" not in meta                          # I4 left the 123's export alone
        assert panel.last_failure is None
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


# ---- the Capture tab reaches the service's 190 ----------------------------------------------------

def test_the_capture_tab_lists_the_190_the_service_reports(qtbot, fake_190_service, library):
    """The GUI half of `test_190_reachable_from_every_entry_point`: with `METRIDECK_FAKE_FLUKE190=1`
    the Capture tab's instrument list shows the service's `fluke190`, its panel opens, a capture of
    A-D goes through the service, and the Library holds exactly one record with channels 1-4
    labelled A-D. The instrument list on disk is never touched."""
    registry_file = Path(os.environ["METRIDECK_INSTRUMENTS"])
    before = registry_file.read_bytes() if registry_file.exists() else None

    from metrideck.config import DeskConfig
    from metrideck.desk.meters_page import MetersPage

    started: list[FlukeWorker] = []

    def make_worker(config: InstrumentConfig) -> FlukeWorker:
        worker = FlukeWorker(config).start()
        started.append(worker)
        return worker

    page = MetersPage(library, DeskConfig(path=library.dir / "cfg.json"), make_worker)
    qtbot.addWidget(page)
    try:
        page.set_status(fake_190_service.status_v2(), os.getpid())   # what the window's status poll hands it
        until(qtbot, lambda: "fluke190" in page.panels, timeout=20000)   # the page's own scheduled refresh
        assert "fluke123" in page.panels
        assert "fluke190" in page.ordered_ids()
        assert "fluke123" in page.ordered_ids()

        page.select("fluke190")
        assert page.current() == "fluke190"
        panel = page.panels["fluke190"]
        assert panel.config == FLUKE190
        panel.capture_buttons["A+B+C+D"].click()
        # capture and save both finished: the panel owes the Library nothing more
        until(qtbot, lambda: library.list_captures() and not panel.capture_in_progress(), timeout=30000)
        records = library.list_captures()
        assert len(records) == 1                                  # entered the Library once
        record = records[0]
        assert record.channels == [1, 2, 3, 4]
        assert record.client == "Fluke 190 Series II"
        assert [record.settings.get(f"Channel {ch} label") for ch in (1, 2, 3, 4)] == list("ABCD")
        until(qtbot, lambda: panel.capture_buttons["A+B+C+D"].isEnabled(), timeout=10000)
    finally:
        page.shutdown()

    after = registry_file.read_bytes() if registry_file.exists() else None
    assert after == before                                        # the 190 never reaches the registry


# ---- the Log tab resolves what the service reports --------------------------------------------------

def test_the_log_tab_resolves_the_190_the_service_reports(fake_190_service):
    """`fluke190:R1` in the Log tab resolves through the running service's report - the instrument
    list cannot hold that model - and the list on disk is left exactly as it was. A meter the Log
    tab can read is any model the meter layer has a profile for, not the 123 alone."""
    from metrideck.datalog.definition import LogDefinition, ReadingRef

    registry_file = Path(os.environ["METRIDECK_INSTRUMENTS"])
    before = registry_file.read_bytes() if registry_file.exists() else None

    worker = LogWorker()
    definition = LogDefinition(name="190", readings=(ReadingRef("fluke190", "R1"),),
                               interval_s=60.0, max_rows=2)
    assert worker._instruments(definition) == {"fluke190": ("fluke190", "FAKE190")}
    assert worker._connector("fluke190") is not None          # the Log tab can open this meter

    after = registry_file.read_bytes() if registry_file.exists() else None
    assert after == before


# ---- the Report renders the four inputs ------------------------------------------------------------

METER190_SETTINGS = {"Instrument": "Fluke 190 Series II",
                     "Fluke identity": "FLUKE-190-104;V01.00;2010-01-01;English",
                     "Channel 1 label": "A", "Channel 2 label": "B",
                     "Channel 3 label": "C", "Channel 4 label": "D",
                     "Serial port": "FAKE190"}


def _four_channel_capture() -> Capture:
    """A capture shaped like `FlukeScopeMeter.capture("ABCD")` of the simulated 190: four volt traces."""
    t = np.arange(4000) / 1e6
    traces = {ch: Trace(ch, np.sin(2 * np.pi * 1e3 * ch * t), 1e6, 1.0, 0.0) for ch in (1, 2, 3, 4)}
    return Capture(traces, True, datetime(2026, 12, 4, 9, 30))


def test_report_renders_four_channel_headings(tmp_path):
    """The Report half of `test_four_input_capture_roundtrip`: a four-input Fluke capture gets four
    channel headings - A, B, C and D - not CH1-CH4; a 123 capture renders exactly as today (its
    A/B headings are pinned in `test_report.py`)."""
    openpyxl = pytest.importorskip("openpyxl")
    lib = Library(tmp_path / "caps")
    record = lib.save_capture(_four_channel_capture(), name="190 ABCD", settings=dict(METER190_SETTINGS))
    out = report.export_report([record], name="series ii", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=NOW)
    wb = openpyxl.load_workbook(next(out.glob("*.xlsx")))
    text = "\n".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)
    assert "A, B, C, D" in text                                   # the Capture details channel list
    cells = {c.value for ws in wb for row in ws.iter_rows() for c in row}
    assert {"A", "B", "C", "D"} <= cells                           # the key-numbers rows, by input
    assert not any(str(v).startswith("CH") for v in cells if v is not None)
    for ch in (1, 2, 3, 4):
        csv = next(p for p in out.iterdir() if p.name.endswith(f"_ch{ch}.csv"))
        assert csv.read_bytes().startswith(b"time_s,volts\n")     # four per-channel CSVs


# ---- the 190's settings and bench lane say what is not decoded -------------------------------------

@pytest.fixture
def panel_190(qtbot, library):
    panel, _worker = build_panel(qtbot, library, FLUKE190)
    return panel


def test_bench_summary_undecoded(panel_190):
    """A 190's setup is not decoded, so its bench lane says so - it does not say the settings were not read."""
    assert panel_190.bench_summary() == "settings not decoded for this meter"


def test_undecoded_settings_table_hidden(panel_190):
    assert panel_190.settings_table.isHidden()
    assert "Raw setup" in panel_190.settings_heading.text()


def test_190_settings_note_wraps_and_does_not_widen_the_controls(qtbot, library, panel_190):
    """The long note wraps, and its width does not drive the controls pane: the 190's controls start no wider
    than 360 px (the limit, not the 123's width)."""
    assert panel_190.settings_heading.wordWrap()
    panel_190.resize(1280, 800)
    panel_190.show()
    qtbot.waitExposed(panel_190)
    qtbot.waitUntil(lambda: panel_190.splitter.sizes()[1] > 0, timeout=5000)
    QApplication.processEvents()
    assert 0 < panel_190.splitter.sizes()[1] <= 360, panel_190.splitter.sizes()


def test_190_capture_bar_fits_a_1280_window_without_scrolling(qtbot, library, panel_190):
    """Five capture buttons plus Min/Max and Download recording sit in the right-hand column: the controls
    column keeps its width, and nothing scrolls sideways at 1280 px."""
    panel_190.resize(1280, 800)
    panel_190.show()
    qtbot.waitExposed(panel_190)
    assert panel_190.primary_capture_button.text() == "Capture A+B+C+D"
    assert panel_190.primary_capture_button.parentWidget() is panel_190.view.parentWidget()
    assert panel_190.scroll.horizontalScrollBar().maximum() == 0


def test_190_readings_sit_directly_under_the_settings_note(qtbot, panel_190):
    """With no settings table, the readings follow the note, not the bottom of the controls column."""
    panel_190.resize(900, 700)
    panel_190.show()
    qtbot.waitExposed(panel_190)
    heading = panel_190.settings_heading
    heading_bottom = heading.mapTo(panel_190, QPoint(0, heading.height())).y()
    readings_top = panel_190.readings_table.mapTo(panel_190, QPoint(0, 0)).y()
    action_top = panel_190.auto_set_button.mapTo(panel_190, QPoint(0, 0)).y()
    assert heading_bottom <= readings_top < heading_bottom + 80, (heading_bottom, readings_top)
    assert readings_top < action_top


def test_190_refresh_through_the_real_worker_shows_source_and_unit(qtbot, library):
    """A Series II refreshed through the real FlukeWorker on the simulated meter: each display slot's row says
    which input it reads, and each value carries the unit the meter's own table gives for that slot."""
    from metrideck.instruments.fluke import sim190
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    meter = FlukeScopeMeter(sim190.fake_link(model="fluke190", mode="scope"))
    worker = FlukeWorker(FLUKE190, connect=lambda *a, **kw: meter).start()
    panel = FlukePanel(FLUKE190, library, worker)
    qtbot.addWidget(panel)
    try:
        with qtbot.waitSignal(worker.done, timeout=20000):
            panel.refresh_button.click()
        qtbot.waitUntil(
            lambda: (item := panel.readings_table.item(3, 1)) is not None and item.text() != "",
            timeout=10000,
        )
        assert reading_rows(panel) == ["R1 · A", "R2 · B", "R3 · C", "R4 · D"]
        assert [panel.readings_table.item(row, 1).text() for row in range(4)] == ["1 V", "2 V", "3 V", "4 V"]
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_190_panel_names_its_inputs_on_the_plot(qtbot, library):
    """The plot names the meter's inputs before any capture: the Series II's A-D on its channel buttons
    and in a math channel, the two-channel model's A and B."""
    panel, _ = build_panel(qtbot, library, FLUKE190)
    panel.view.set_math([{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}])
    assert panel.view.math_status()["M1"] == "needs A"
    panel2, _ = build_panel(qtbot, library, FLUKE190_2CH)
    panel2.view.set_math([{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}])
    assert panel2.view.math_status()["M1"] == "needs A"
    panel.view.show_capture(Capture({1: Trace(1, np.zeros(8), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V"),
                                     3: Trace(3, np.ones(8), 1e6, 0.0, 0.0, sample_resolution=1e-3, unit="V")},
                                    True, NOW, fresh=None))
    assert [panel.view.channel_buttons[ch].text() for ch in (1, 3)] == ["A", "C"]


def test_190_2ch_samples_switcher_and_live_streaming_with_save(qtbot, library, tmp_path):
    """Fluke 190-2ch panel offers an easy sample-size switcher (Acquisition) and a Live button + Save frame
    mirroring the Hantek CaptureTab."""
    from metrideck.instruments.fluke import sim190
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    meter = FlukeScopeMeter(sim190.fake_link(model="fluke190-2ch", mode="scope"))
    worker = FlukeWorker(
        FLUKE190_2CH,
        captures_dir=tmp_path / "captures",
        connect=lambda *a, **kw: meter,
    ).start()
    panel = FlukePanel(FLUKE190_2CH, library, worker)
    qtbot.addWidget(panel)
    try:
        assert not panel.samples_combo.isHidden()
        assert not panel.live_button.isHidden()
        assert panel.live_button.isCheckable()

        # Refresh so settings & writable choices populate
        with qtbot.waitSignal(worker.done, timeout=15000):
            panel.refresh_button.click()
        qtbot.waitUntil(lambda: panel.samples_combo.isEnabled(), timeout=5000)

        # Switch sample size to Normal 16-bit via samples_combo
        normal_idx = panel.samples_combo.findData("normal")
        assert normal_idx >= 0
        panel.samples_combo.setCurrentIndex(normal_idx)
        panel.samples_combo.activated.emit(normal_idx)
        qtbot.waitUntil(lambda: panel._settings.get("Acquisition") == "normal", timeout=10000)

        # The Replay row is usable until Live runs, and not while it does
        assert not panel.replay_capture_button.isHidden()
        qtbot.waitUntil(lambda: panel.replay_capture_button.isEnabled(), timeout=5000)

        # Toggle Live ON: switches to Waveform view, streams frames, enables Save current frame
        assert not panel.is_waveform_visible()
        saved_records = []
        panel.capture_saved.connect(saved_records.append)
        panel.live_button.setChecked(True)
        assert panel.is_waveform_visible()
        qtbot.waitUntil(lambda: panel.save_frame_button.isEnabled() and panel._live_running, timeout=15000)
        assert not panel.replay_capture_button.isEnabled()
        assert not panel.replay_live_button.isEnabled()

        # Save current live frame to the Library
        panel.save_frame_button.click()
        qtbot.waitUntil(lambda: len(saved_records) == 1, timeout=10000)

        # Toggle Live OFF
        panel.live_button.setChecked(False)
        assert not panel._live_running
    finally:
        panel.stop_live()
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_190_2ch_dmm_plumbed_into_panel_and_meter_deck(qtbot, library, tmp_path):
    """Dedicated 4 mm DMM input on Fluke 190-2ch is wired into FlukePanel's Meter view, FlukeWorker polling,
    and MeterWatchDeck tile menus & conflict checks."""
    from metrideck.desk.meter_deck import (
        MeterTileConfig,
        MeterWatchDeck,
        available_readings_for,
        validate_deck_tiles,
    )
    from metrideck.instruments.fluke import sim190
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    # 1. Watch deck reading choices & conflict rules
    choices = dict(available_readings_for(FLUKE190_2CH))
    assert "DMM" in choices and "R1" in choices
    cfgs = {FLUKE190_2CH.id: FLUKE190_2CH}

    # Single DMM tile is valid
    msgs, conflicts = validate_deck_tiles(
        [MeterTileConfig(FLUKE190_2CH.id, "DMM", measurement="DMM · Ohms")], cfgs
    )
    assert msgs == [] and conflicts == set()

    # Mixing DMM + Scope measurement is flagged as mutually exclusive
    msgs_mix, conflicts_mix = validate_deck_tiles(
        [
            MeterTileConfig(FLUKE190_2CH.id, "DMM", measurement="DMM · Ohms"),
            MeterTileConfig(FLUKE190_2CH.id, "R1", measurement="A · V rms"),
        ],
        cfgs,
    )
    assert len(msgs_mix) == 1 and "mutually exclusive" in msgs_mix[0]
    assert conflicts_mix == {0, 1}

    # Two different DMM functions at once are flagged
    msgs_dup, conflicts_dup = validate_deck_tiles(
        [
            MeterTileConfig(FLUKE190_2CH.id, "DMM", measurement="DMM · Ohms"),
            MeterTileConfig(FLUKE190_2CH.id, "DMM", measurement="DMM · V DC"),
        ],
        cfgs,
    )
    assert len(msgs_dup) == 1 and "one function at a time" in msgs_dup[0]
    assert conflicts_dup == {0, 1}

    # Watch deck updates DMM & Scope badges cleanly
    deck = MeterWatchDeck()
    qtbot.addWidget(deck)
    deck.set_instruments([FLUKE190_2CH])
    deck.update_tile(deck.tiles()[0], reading="DMM", measurement="DMM · Ohms")
    deck.update_fluke_settings(FLUKE190_2CH.id, {"View": "DMM", "DMM function": "Ohms"})
    deck.update_fluke_readings(
        FLUKE190_2CH.id,
        {"DMM": 10.5, "DMM.rel": 0.5},
        {"DMM": ("External", "Ω"), "DMM.rel": ("External (Rel)", "Ω")},
    )
    tile_w = deck._tile_widgets[0]
    assert "10.5" in tile_w.value_label.text() and "Ω" in tile_w.value_label.text()
    assert "4 mm DMM" in tile_w.badge_label.text()

    # 2. Live round-trip through FlukePanel + FlukeWorker + sim190
    meter = FlukeScopeMeter(sim190.fake_link(model="fluke190-2ch", mode="scope"))
    worker = FlukeWorker(
        FLUKE190_2CH,
        captures_dir=tmp_path / "captures",
        connect=lambda *a, **kw: meter,
    ).start()
    panel = FlukePanel(FLUKE190_2CH, library, worker)
    qtbot.addWidget(panel)
    try:
        assert panel.dmm_mode_combo is not None
        ohms_idx = panel.dmm_mode_combo.findData("Ohms")
        assert ohms_idx >= 0
        panel.dmm_mode_combo.setCurrentIndex(ohms_idx)
        panel.dmm_mode_combo.activated.emit(ohms_idx)
        qtbot.waitUntil(
            lambda: panel._settings.get("View") == "DMM" and panel._settings.get("DMM function") == "Ohms",
            timeout=10000,
        )
        qtbot.waitUntil(lambda: "DMM" in panel._readings, timeout=10000)
        assert panel._readings["DMM"] == pytest.approx(10.5)
        assert panel._dmm_card is not None and not panel._dmm_card["frame"].isHidden()

        # Switch back to Scope readings (R1-R4)
        scope_idx = panel.dmm_mode_combo.findData("")
        panel.dmm_mode_combo.setCurrentIndex(scope_idx)
        panel.dmm_mode_combo.activated.emit(scope_idx)
        qtbot.waitUntil(lambda: panel._settings.get("View") == "Scope", timeout=10000)
        assert panel._dmm_card["frame"].isHidden()
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_190_2ch_hantek_style_controls_and_option_pill_readings(qtbot, library):
    """Fluke 190-2ch shows Hantek-style channel/trigger option cards right away (disabled until first read)
    and uses borderless option-pill styling for readings and remaining settings (no spreadsheet grid)."""
    from PySide6.QtWidgets import QFrame

    panel, worker = build_panel(qtbot, library, FLUKE190_2CH)
    assert panel.settings_form is not None
    assert [b.title() for b in panel.form_boxes] == ["A", "B", "Timebase and trigger"]
    for key in ("A range", "A coupling", "A bandwidth", "A probe", "B", "B bandwidth", "Timebase", "Trigger type"):
        assert key in panel.form_controls
    # Controls stay disabled until the first settings read arrives (matching Hantek CaptureTab).
    assert not panel.form_controls["A coupling"].isEnabled()

    # Readings and settings use option-pill styling inside rounded cards without spreadsheet gridlines.
    for table in (panel.readings_table, panel.settings_table):
        assert not table.showGrid()
        assert table.frameShape() == QFrame.NoFrame
        assert table.objectName() == "flukeKVTable"
    assert panel.readings_table.horizontalHeader().isHidden()
    assert panel.readings_box.title() == "Readings"
    assert panel.controls_box.title() == "Meter controls"

    worker.settings.emit({
        "A": "on", "A range": "1 V/div", "A coupling": "DC", "A bandwidth": "Full", "A probe": "1:1",
        "A position": "0.00 div", "B": "on", "B range": "1 V/div", "B coupling": "DC", "B bandwidth": "20 MHz",
        "B probe": "1:1", "B position": "-1.00 div", "Timebase": "500 us/div",
        "Trigger position": "0.00 div", "Trigger type": "edge", "Trigger source": "A",
        "Trigger level": "0.00 div", "Trigger slope": "rising", "Trigger mode": "on trigger",
        "Acquisition": "glitch detect",
    })
    assert panel.form_controls["A coupling"].isEnabled()
    assert panel.form_controls["A bandwidth"].currentText() == "Full"
    assert panel.form_controls["B bandwidth"].currentText() == "20 MHz"
    assert panel.form_controls["Trigger type"].currentText() == "edge"


def test_190_2ch_capture_replay_keeps_its_frame_index(qtbot, tmp_path):
    """Capture frame on a 190-2ch: the past screen it selected, and the screens its replay buffer holds."""
    from metrideck.instruments.fluke import sim190
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    link = sim190.fake_link(model="fluke190-2ch", mode="scope")
    meter = FlukeScopeMeter(link)
    worker = FlukeWorker(FLUKE190_2CH, captures_dir=tmp_path / "captures", connect=lambda *a, **kw: meter).start()
    try:
        with qtbot.waitSignal(worker.captured, timeout=20000) as got:
            worker.capture_replay(-2, "t")
        capture, settings, tag = got.args
        assert tag == "t" and link._port.replay_index == -2
        assert (settings["Fluke replay frame"], settings["Fluke replay screens"]) == ("-2", "10")
    finally:
        assert worker.shutdown(5.0) is True


def test_190_2ch_dmm_box_goes_back_when_the_meter_did_not_take_the_function(qtbot, library):
    class Worker(StubFlukeWorker):
        reading_config_failed = Signal(str, str)

    worker = Worker(FLUKE190_2CH)
    panel = FlukePanel(FLUKE190_2CH, library, worker)
    qtbot.addWidget(panel)
    worker.settings.emit({"View": "Scope"})
    panel.dmm_mode_combo.setCurrentIndex(panel.dmm_mode_combo.findData("Ohms"))
    worker.reading_config_failed.emit("DMM", "no answer")
    assert panel.dmm_mode_combo.currentData() == ""
    qtbot.waitUntil(lambda: "refresh" in worker.calls)
    panel.shutdown()
