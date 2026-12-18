"""The Fluke 199C in Scope Desk: its panel, its worker, the TrendPlot download and the Log tab.

The meter is `sim199c.fake_link`, the simulated 199C whose TrendPlot records stop on any `QM` or `QW`, as the
real one's do. Every panel here is built on a real `FlukeWorker` whose connect hands it that simulated meter, so
the traffic the simulator's port records (`stopped_by`, `recording`) is what the panel really sent.

Isolation, as the other desk tests: the autouse fixtures of `conftest.py` give a private instrument list and
desk config; the message box is patched, never shown; nothing opens a serial port or a service."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Qt, Signal  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from metrideck.desk import log_worker  # noqa: E402
from metrideck.desk.add_instrument import AddInstrumentDialog  # noqa: E402
from metrideck.desk.fluke_panel import FlukePanel  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.desk.instruments_page import InstrumentsPage  # noqa: E402
from metrideck.desk.library import Library  # noqa: E402
from metrideck.desk.log_worker import LogWorker  # noqa: E402
from metrideck.instruments.fluke import sim199c  # noqa: E402
from metrideck.instruments.fluke.scopemeter import MeterStatus  # noqa: E402
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter  # noqa: E402
from metrideck.instruments.models import MODELS  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig, instruments_path  # noqa: E402

from metrideck.desk.config import DeskConfig  # noqa: E402
from metrideck.desk.window import MainWindow  # noqa: E402

from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_instruments_page import StubCaptureTab  # noqa: E402
from .test_window import GREEN, StubWorker, add_meters  # noqa: E402

FLUKE199C = InstrumentConfig("fluke199c", "fluke199c", "COM9")
PAUSED = "Readings paused: TrendPlot is recording, and reading would stop it"
SETTINGS_PAUSED = "Settings paused: TrendPlot is recording, and reading would stop it"
DOWNLOAD_QUESTION = "Downloading stops the meter's TrendPlot recording. Download anyway?"


@pytest.fixture
def library(tmp_path) -> Library:
    return Library(tmp_path / "library")


@pytest.fixture
def rig(qtbot, library, tmp_path):
    """`rig(mode)` builds a 199C panel on a real worker, whose meter is the simulated 199C in `mode`. It
    returns (panel, port, worker): the port is the simulator's own record of what was sent to it."""
    made = []

    def make(mode: str):
        link = sim199c.fake_link(mode=mode)
        port = link._port
        meter = FlukeScopeMeter(link)
        worker = FlukeWorker(FLUKE199C, connect=lambda *a, **kw: meter).start()
        panel = FlukePanel(FLUKE199C, library, worker, logs_dir=tmp_path / "logs")
        qtbot.addWidget(panel)
        made.append((worker, panel))
        return panel, port, worker

    yield make
    for worker, panel in made:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def refresh(qtbot, panel: FlukePanel, worker: FlukeWorker) -> None:
    """One Refresh, waited for through the worker's trailing `busy(False)` signal so all panel slots have run."""
    from PySide6.QtWidgets import QApplication

    with qtbot.waitSignal(worker.busy, check_params_cb=lambda on: not on, timeout=20000):
        panel.refresh_button.click()
    QApplication.processEvents()
    qtbot.waitUntil(lambda: panel.trend_log_button.isEnabled(), timeout=10000)


def ask_recorder(monkeypatch, answer) -> list[str]:
    """Patch the message box's question: it records its text and answers `answer`. Nothing is shown."""
    asked: list[str] = []

    def question(*args, **kwargs):
        asked.append(args[2])
        return answer

    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


def saved_logs(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "logs").glob("*.csv"))


# ---- what the panel shows ---------------------------------------------------------------------------

def test_the_199c_panel_shows_two_readings_and_its_decoded_settings(qtbot, rig):
    """A 199C's readings are its two display slots, R1 and R2 (not inputs A and B), and its setup, which
    decodes, fills the settings table with the 17 decoded 199C settings in decode order."""
    from metrideck.instruments.fluke.setup_map_199c import decode_settings

    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    rows = [panel.readings_table.item(row, 0).text() for row in range(panel.readings_table.rowCount())]
    assert rows == ["R1 · A", "R2 · A"]          # each slot's row names its source once the meter says it
    assert panel.reading_values()["R1"] not in ("", "–")
    expected = decode_settings(port.setup)
    actual = panel.setting_values()
    # R7-6: the table below the form lists only the decoded settings the form does not show
    assert set(actual) == set(expected) - set(panel.form_controls)
    assert set(panel._settings) == set(expected)          # the full decoded mapping stays with the panel
    assert panel.last_failure is None


def test_the_199c_panel_is_on_the_instrument_list_and_its_add_dialog(qtbot, tmp_path):
    """The model is addable, so the Add instrument dialog offers it, and a configured 199C opens a Fluke
    panel on the instrument list - not a 123's, and not a dead row."""
    assert MODELS["fluke199c"].addable
    dialog = AddInstrumentDialog(scan=lambda *a, **k: [], list_ports=lambda: [])
    qtbot.addWidget(dialog)
    assert dialog.model_combo.findData("fluke199c") >= 0

    from metrideck.desk.meters_page import MetersPage

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke199c", "model": "fluke199c", "port": "COM9"}]}), encoding="utf-8")
    page = MetersPage(Library(tmp_path / "lib"), DeskConfig(path=tmp_path / "cfg.json"), StubFlukeWorker)
    qtbot.addWidget(page)
    panel = page.panels["fluke199c"]
    assert isinstance(panel, FlukePanel)
    assert panel.model is MODELS["fluke199c"]
    rows = [panel.readings_table.item(row, 0).text() for row in range(panel.readings_table.rowCount())]
    assert rows == ["R1", "R2"]


# ---- readings while the meter records a TrendPlot ----------------------------------------------------

def test_a_refresh_on_a_recording_199c_shows_readings_paused_and_sends_nothing_to_stop_it(qtbot, rig):
    """The meter records a TrendPlot: the readings are paused, with the words the brief gives, and no error
    is raised. Nothing the refresh sent ended the recording (`stopped_by` is None), and the clock still came.
    The settings wait too (ruling P17: their QS would end the recording), so their table is empty and says so."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    assert not panel.paused_label.isHidden()
    assert panel.paused_label.text() == PAUSED
    assert port.stopped_by is None and port.recording
    assert panel.last_failure is None
    assert panel.settings_paused_label.text() == SETTINGS_PAUSED
    assert panel.clock_label.text() != "Meter clock: not read yet"
    assert panel.clock_label.text() != "Meter clock: not read yet"


def test_repeated_refreshes_while_recording_never_send_a_qm_or_qw(qtbot, rig):
    """No retry storm: each Refresh asks the meter what it is doing (IS, RD, RT, QS), and while the recording
    runs no QM or QW is sent, however often the person presses Refresh."""
    panel, port, worker = rig("trend")
    for _ in range(3):
        refresh(qtbot, panel, worker)
        assert panel.paused_label.text() == PAUSED
    assert port.stopped_by is None and port.recording


def test_readings_come_back_once_the_meter_stops_recording(qtbot, rig):
    """The paused state is not sticky: when the recording is stopped on the meter, the next Refresh reads the
    numbers and hides the paused text."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    assert not panel.paused_label.isHidden()
    port.recording = False                       # the person stopped the recording at the meter
    refresh(qtbot, panel, worker)
    assert panel.paused_label.isHidden()
    assert panel.reading_values()["R1"] not in ("", "–")


# ---- "Download recording" on a 199C ------------------------------------------------------------------

def test_download_while_recording_asks_and_answering_no_sends_nothing(qtbot, rig, monkeypatch, tmp_path):
    """The recording is running: the download asks first, with the words the brief gives. No answers no, and
    then nothing is sent: the port still records, and no log is written."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.No)

    sent_before = len(port.log)                # N3: what the meter is sent from the click on
    panel.trend_log_button.click()
    qtbot.waitUntil(lambda: bool(asked), timeout=20000)  # the question, then the queue run on: nothing else follows
    qtbot.wait(500)
    assert asked == [DOWNLOAD_QUESTION]
    assert port.log[sent_before:] == ["IS"]    # one IS to learn it is recording, and nothing else
    assert port.stopped_by is None and port.recording
    assert saved_logs(tmp_path) == []
    assert panel.last_failure is None


def test_download_while_recording_answering_yes_downloads_both_records_and_stops(qtbot, rig, monkeypatch,
                                                                                  tmp_path):
    """Yes: both trend channels of the 199C, R1 and R2, are downloaded as one log, and the download is what
    stops the recording - the only thing that does, as the meter's rule says."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    qtbot.waitUntil(lambda: panel.trend_log_button.isEnabled(), timeout=10000)
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.Yes)

    panel.trend_log_button.click()
    qtbot.waitUntil(lambda: any("saved as a log" in m for m in panel.messages), timeout=60000)
    assert asked == [DOWNLOAD_QUESTION]
    assert port.stopped_by is not None                      # the download stopped it, and only then
    assert not port.recording
    logs = saved_logs(tmp_path)
    assert len(logs) == 1
    header = logs[0].read_text(encoding="utf-8").splitlines()[0]
    assert "R1" in header and "R2" in header                # the meter's readings, not its inputs
    assert panel.last_failure is None


def test_download_of_a_stopped_recording_asks_nothing(qtbot, rig, monkeypatch, tmp_path):
    """A TrendPlot that is stopped holds a record and records nothing: the download needs no question and
    saves the record, and the meter is left as it was."""
    panel, port, worker = rig("trend_stopped")
    refresh(qtbot, panel, worker)
    assert panel.paused_label.isHidden()                    # nothing is recording, so nothing is paused
    qtbot.waitUntil(lambda: panel.trend_log_button.isEnabled(), timeout=10000)
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.No)

    panel.trend_log_button.click()
    qtbot.waitUntil(lambda: any("saved as a log" in m for m in panel.messages), timeout=60000)
    assert asked == []
    assert port.stopped_by is None and not port.recording
    assert len(saved_logs(tmp_path)) == 1


# ---- the Log tab reads a 199C -----------------------------------------------------------------------

def test_the_log_tab_reads_a_199c_through_the_serial_fluke123_door(monkeypatch):
    """`fluke199c` in a log definition takes the serial door the 123 takes (`open_fluke`, the one the Log tab
    opens every serial ScopeMeter on), and through that door the meter's own R1 is read: 0.699 on the
    simulated 199C's scope replies, with the port the instrument list gives it."""
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    asked: list[dict] = []

    class Door:
        @staticmethod
        def connect(*args, **kwargs):
            asked.append(kwargs)
            return meter

    monkeypatch.setattr(log_worker, "Fluke123", Door)
    connector = LogWorker()._connector("fluke199c")
    assert connector is log_worker.open_fluke
    with connector(ident="fluke199c", port="COM9", kind="gui", share=True, name="MetriDeck", cancel=None,
                   on_socket=None) as source:
        values = source.read(["R1"])
    assert values["R1"][0] == pytest.approx(0.699)
    assert asked[0]["expect_port"] == "COM9"


# ---- what a refresh sends, and the download's own check ---------------------------------------------

def test_refresh_on_a_199c_sends_no_qw_and_no_qm_while_recording(qtbot, rig):
    """Review I1: Refresh learns the recording state from IS alone. A stored record is not probed by a QW, so
    a recording that starts just after IS cannot be ended by a Refresh; and while recording, the readings are
    not asked for at all."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    sent = [line for line in port.log if line.split(" ")[0] in ("QW", "QM")]
    assert sent == []
    assert panel.paused_label.text() == PAUSED


def test_refresh_on_a_199c_that_is_not_recording_sends_no_qw(qtbot, rig):
    """Review I1, the race's own case: no recording now. The probe used to ask for a stored record with `QW 11,S`,
    and a recording started between that IS and that QW would be ended with no question. Refresh sends no QW at
    all, recording or not (its readings are QM, which a meter that is not recording answers)."""
    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    assert [line for line in port.log if line.split(" ")[0] == "QW"] == []
    assert panel.paused_label.isHidden()


def test_the_download_button_is_available_on_a_199c_before_any_refresh(qtbot, rig):
    """Review I1: the download asks the meter itself at download time, so the button needs no earlier Refresh
    to say whether a recording exists - it is available as soon as the meter is connected."""
    panel, _port, _worker = rig("scope")
    assert panel.trend_log_button.isEnabled()


def test_199c_download_recording_is_in_the_capture_bar(qtbot, rig):
    """Task 4: the Download recording button sits in the capture bar with the capture buttons, on the plot's
    side of the panel and not in the controls, and it stays enabled as it was (the meter is free, a log folder
    is set)."""
    panel, _port, _worker = rig("scope")
    assert panel.trend_log_button.parentWidget() is panel.primary_capture_button.parentWidget()
    assert panel.trend_log_button.parentWidget() is panel.view.parentWidget()
    assert not panel.scroll.widget().isAncestorOf(panel.trend_log_button)
    assert panel.trend_log_button.isEnabled()


def test_a_recording_that_starts_after_refresh_asks_before_it_is_ended(qtbot, rig, monkeypatch, tmp_path):
    """Review I3: the decision is taken at download time, from a fresh IS. The meter was not recording at the
    Refresh; a recording that started after it is asked about, and No leaves it running with nothing sent
    after the IS."""
    panel, port, worker = rig("trend_stopped")
    refresh(qtbot, panel, worker)
    port.recording = True                              # the person started a TrendPlot after the Refresh
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.No)

    panel.trend_log_button.click()
    qtbot.waitUntil(lambda: bool(asked), timeout=20000)  # the question, then the queue run on: nothing else follows
    qtbot.wait(500)
    assert asked == [DOWNLOAD_QUESTION]
    assert port.stopped_by is None and port.recording
    assert saved_logs(tmp_path) == []


def test_a_recording_that_starts_after_refresh_is_stopped_only_on_yes(qtbot, rig, monkeypatch, tmp_path):
    """The same case answered Yes: both records are downloaded and the download is what stops the recording."""
    panel, port, worker = rig("trend_stopped")
    refresh(qtbot, panel, worker)
    port.recording = True
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.Yes)

    panel.trend_log_button.click()
    qtbot.waitUntil(lambda: any("saved as a log" in m for m in panel.messages), timeout=60000)
    assert asked == [DOWNLOAD_QUESTION]
    assert port.stopped_by is not None and not port.recording
    assert len(saved_logs(tmp_path)) == 1


def test_a_recording_that_stopped_after_refresh_downloads_without_a_question(qtbot, rig, monkeypatch, tmp_path):
    """The other way round: the meter was recording at the Refresh and stopped since. No question is asked,
    and the download is a successful one."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    port.recording = False                             # stopped at the meter after the Refresh
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.No)

    panel.trend_log_button.click()
    qtbot.waitUntil(lambda: any("saved as a log" in m for m in panel.messages), timeout=60000)
    assert asked == []
    assert port.stopped_by is None
    assert len(saved_logs(tmp_path)) == 1
    assert panel.last_failure is None


def test_a_guarded_download_that_hits_a_recording_asks_too(qtbot, rig, monkeypatch, tmp_path):
    """Review I3's second case: the fresh IS said "not recording", but the recording started in between and the
    guard refuses the first QW with RecordingWouldStop. That is the question, never a failure, and No sends
    nothing more."""
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter as Meter

    panel, port, worker = rig("trend_stopped")
    refresh(qtbot, panel, worker)
    port.recording = True
    real_status = Meter.status
    stale = [True]

    def not_yet_recording(self):
        status = real_status(self)
        if stale:
            stale.pop()
            return MeterStatus(status.word, status.flags, triggered=status.triggered, on=status.on,
                               remote=status.remote, display_held=status.display_held, recording=False)
        return status

    monkeypatch.setattr(Meter, "status", not_yet_recording)
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.No)

    panel.trend_log_button.click()
    qtbot.waitUntil(lambda: bool(asked), timeout=20000)  # the question, then the queue run on: nothing else follows
    qtbot.wait(500)
    assert asked == [DOWNLOAD_QUESTION]
    assert port.stopped_by is None and port.recording
    assert saved_logs(tmp_path) == []
    assert panel.last_failure is None


# ---- a poll tick while the meter records -------------------------------------------------------------

class PollDriver(QObject):
    """Queued calls into a worker's poll slots, the way the panel makes them."""

    poll = Signal(float)
    stop = Signal()


def test_a_poll_tick_while_recording_shows_paused_and_sends_no_qm(qtbot, rig):
    """Review M2: the readings poll shows the paused state on a recording 199C, sends no QM (or QW) and makes
    no error. The poll is the worker's own timer, driven here as the panel would drive it."""
    panel, port, worker = rig("trend")
    panel.show()                                    # shown, so isVisible() below sees the whole chain of parents
    paused: list[str] = []
    readings: list[dict] = []
    failed: list[str] = []
    worker.readings_paused.connect(paused.append)
    worker.readings.connect(readings.append)
    worker.failed.connect(failed.append)
    driver = PollDriver()
    driver.poll.connect(worker.poll_readings)
    driver.stop.connect(worker.stop_polling)
    driver.poll.emit(0.05)
    try:
        qtbot.waitUntil(lambda: len(paused) >= 2, timeout=10000)
    finally:
        driver.stop.emit()
    assert set(paused) == {PAUSED}
    qtbot.waitUntil(lambda: panel.paused_label.isVisible() and panel.paused_label.text() == PAUSED,
                    timeout=10000)                  # the panel shows it, not only the worker says it
    assert readings == []
    assert failed == []
    assert port.stopped_by is None and port.recording
    assert [line for line in port.log if line.split(" ")[0] in ("QM", "QW")] == []


# ---- an override held for a download that asks first (review N1) ---------------------------------------

class OverrideMeter(FlukeScopeMeter):
    """A meter whose link can be overridden, as a service link can: it records each override and release, so a
    test sees when the hold was taken and let go. Nothing is sent to the simulator for either."""

    def __init__(self, link):
        super().__init__(link)
        self.events: list[str] = []

    def override(self):
        self.events.append("override")
        return None

    def release(self) -> None:
        self.events.append("release")


class OverrideDriver(QObject):
    """Queued calls into the worker's override slot, the way the panel makes them."""

    override = Signal()


def overridden_199c(qtbot, library, tmp_path, mode: str):
    """A 199C panel on a cold worker whose meter can be overridden. Cold: the override is taken before any
    refresh, as the worker's own override tests take it (the one meter object is then the holder's connection).
    Returns (panel, port, worker, meter, driver)."""
    link = sim199c.fake_link(mode=mode)
    port = link._port
    meter = OverrideMeter(link)
    worker = FlukeWorker(FLUKE199C, connect=lambda *a, **kw: meter).start()
    panel = FlukePanel(FLUKE199C, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    driver = OverrideDriver()
    driver.override.connect(worker.override)
    return panel, port, worker, meter, driver


def close_overridden(worker, panel, driver) -> None:
    assert worker.shutdown(5.0) is True
    panel.shutdown()


def test_a_held_override_passes_on_through_the_consent_question_to_the_yes_download(qtbot, library, tmp_path,
                                                                                    monkeypatch):
    """N1 (a): with an override held, a recording 199C's download asks; the consent job does not use the
    override up. After Yes, the stopping download runs while the override is still held, and only that download
    lets it go."""
    panel, port, worker, meter, driver = overridden_199c(qtbot, library, tmp_path, "trend")
    try:
        driver.override.emit()
        qtbot.waitUntil(lambda: meter.events == ["override"], timeout=10000)
        asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.Yes)
        held_at_save: list[list[str]] = []
        worker.trend_log_saved.connect(lambda _path: held_at_save.append(list(meter.events)))

        panel.trend_log_button.click()
        qtbot.waitUntil(lambda: bool(held_at_save), timeout=60000)
        assert asked == [DOWNLOAD_QUESTION]
        assert held_at_save == [["override"]]           # the stopping download ran under the held override
        assert port.stopped_by is not None and not port.recording
        qtbot.waitUntil(lambda: meter.events == ["override", "release"], timeout=10000)
        assert len(saved_logs(tmp_path)) == 1
    finally:
        close_overridden(worker, panel, driver)


def test_a_held_override_is_released_at_once_when_the_download_is_declined(qtbot, library, tmp_path, monkeypatch):
    """N1 (b): with an override held, answering No lets it go straight away, and nothing more is sent to a
    meter that is still recording."""
    panel, port, worker, meter, driver = overridden_199c(qtbot, library, tmp_path, "trend")
    released: list[bool] = []
    worker.released.connect(lambda: released.append(True))
    try:
        driver.override.emit()
        qtbot.waitUntil(lambda: meter.events == ["override"], timeout=10000)
        asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.No)
        sent_before = len(port.log)

        panel.trend_log_button.click()
        qtbot.waitUntil(lambda: bool(released), timeout=10000)
        assert asked == [DOWNLOAD_QUESTION]
        assert meter.events == ["override", "release"]
        assert port.log[sent_before:] == ["IS"]         # the consent check's IS, and nothing after the No
        assert port.stopped_by is None and port.recording
        assert saved_logs(tmp_path) == []
    finally:
        close_overridden(worker, panel, driver)


# ---- a Refresh on a recording 199C sends no QS, QM, QW or QP (final review I1, ruling P17) ---------------------

def test_a_refresh_on_a_recording_199c_sends_no_qs_qm_qw_or_qp_and_says_settings_paused(qtbot, rig, monkeypatch):
    """The Refresh checks the recording with IS first and then asks for nothing that would end it: no QS for the
    settings, no QM or QW for the readings, no QP. The settings view says why it has no table, in the words the
    readings use, with no error dialog; nothing the Refresh sent ended the recording. The header keeps the time of
    the last successful read: the paused Refresh does not stamp it again (the clock here is controlled, so a wrong
    re-stamp would show 10:05:00, not the same second)."""
    from metrideck.desk import fluke_panel as fluke_panel_module
    now = [datetime(2026, 12, 7, 10, 0, 0)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(fluke_panel_module, "datetime", Clock)
    panel, port, worker = rig("trend_stopped")
    refresh(qtbot, panel, worker)                       # a successful read at 10:00:00
    assert panel.read_at_label.text() == "Read from the meter at 10:00:00"
    port.recording = True                               # the person started a TrendPlot after that read
    now[0] = datetime(2026, 12, 7, 10, 5, 0)
    mark = len(port.log)
    refresh(qtbot, panel, worker)
    sent = [line for line in port.log[mark:] if line.split(" ")[0] in ("QS", "QM", "QW", "QP")]
    assert sent == []
    assert port.stopped_by is None and port.recording
    assert not panel.settings_paused_label.isHidden()
    assert panel.settings_paused_label.text() == SETTINGS_PAUSED
    assert panel.last_failure is None
    assert panel.read_at_label.text() == "Read from the meter at 10:00:00"


def test_a_refresh_on_a_199c_that_stops_recording_reads_its_settings_again(qtbot, rig):
    """Once the recording has stopped on the meter, the next Refresh reads the settings and hides the pause."""
    from metrideck.instruments.fluke.setup_map_199c import decode_settings

    panel, port, worker = rig("trend_stopped")
    refresh(qtbot, panel, worker)
    assert panel.settings_paused_label.isHidden()
    expected = decode_settings(port.setup)
    actual = panel.setting_values()
    assert set(actual) == set(expected) - set(panel.form_controls)   # R7-6: only what the form does not show
    assert set(panel._settings) == set(expected)


# ---- an override held while the consent question is open (final review I2, ruling I2) ------------------------

def question_with_poll(monkeypatch, qtbot, worker, driver, meter, answer, events_during: list, *, timeout_gen=False):
    """A question that is answered only after a readings poll tick has run to its end while it is open, the way the
    person's own time at the question does: the poll is the worker's own timer, started and stopped as the panel
    drives it. `events_during` gets what the override did at that moment. With `timeout_gen` the override's keep
    timer runs out while the question is open (its release is what `_on_override_timeout` does) before the answer."""
    asked: list[str] = []
    paused: list[str] = []
    worker.readings_paused.connect(paused.append)

    def question(*args, **kwargs):
        asked.append(args[2])
        before = len(paused)
        driver.poll.emit(0.05)
        try:
            qtbot.waitUntil(lambda: len(paused) > before, timeout=10000)
        finally:
            driver.stop.emit()
        events_during.append(list(meter.events))
        if timeout_gen:
            worker._on_override_timeout(worker._override_gen)    # the keep time runs out while the question waits
        return answer

    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


class PollAndOverrideDriver(OverrideDriver):
    """The override driver, and the poll's start and stop as the panel makes them."""

    poll = Signal(float)
    stop = Signal()


def overridden_199c_polling(qtbot, library, tmp_path, mode: str):
    """`overridden_199c`, with a poll driver as well, and the meter's override events kept after a release."""
    panel, port, worker, meter, _ = overridden_199c(qtbot, library, tmp_path, mode)
    driver = PollAndOverrideDriver()
    driver.override.connect(worker.override)
    driver.poll.connect(worker.poll_readings)
    driver.stop.connect(worker.stop_polling)
    return panel, port, worker, meter, driver


def test_a_poll_tick_between_the_consent_question_and_yes_does_not_release_the_override(qtbot, library, tmp_path,
                                                                                      monkeypatch):
    """I2 (a): the question is open, a readings poll runs (the recording is paused, no QM is sent), and the override
    is still held. Yes then runs the stopping download under it, and only that download lets it go."""
    panel, port, worker, meter, driver = overridden_199c_polling(qtbot, library, tmp_path, "trend")
    events_during: list = []
    try:
        driver.override.emit()
        qtbot.waitUntil(lambda: meter.events == ["override"], timeout=10000)
        asked = question_with_poll(monkeypatch, qtbot, worker, driver, meter, QMessageBox.StandardButton.Yes,
                                   events_during)
        held_at_save: list[list[str]] = []
        worker.trend_log_saved.connect(lambda _path: held_at_save.append(list(meter.events)))
        panel.trend_log_button.click()
        qtbot.waitUntil(lambda: bool(held_at_save), timeout=60000)
        assert asked == [DOWNLOAD_QUESTION]
        assert events_during == [["override"]]          # the poll tick did not let the override go
        assert held_at_save == [["override"]]           # Yes ran under the override the question was waiting on
        assert port.stopped_by is not None and not port.recording
        qtbot.waitUntil(lambda: meter.events == ["override", "release"], timeout=10000)
    finally:
        close_overridden(worker, panel, driver)


def test_a_poll_tick_between_the_consent_question_and_no_releases_the_override_only_on_no(qtbot, library, tmp_path,
                                                                                         monkeypatch):
    """I2 (b): the same poll tick while the question is open leaves the override held; No then lets it go, once, and
    nothing more is sent to the meter that is still recording."""
    panel, port, worker, meter, driver = overridden_199c_polling(qtbot, library, tmp_path, "trend")
    events_during: list = []
    released: list[bool] = []
    worker.released.connect(lambda: released.append(True))
    try:
        driver.override.emit()
        qtbot.waitUntil(lambda: meter.events == ["override"], timeout=10000)
        asked = question_with_poll(monkeypatch, qtbot, worker, driver, meter, QMessageBox.StandardButton.No,
                                   events_during)
        panel.trend_log_button.click()
        qtbot.waitUntil(lambda: bool(released), timeout=10000)
        assert asked == [DOWNLOAD_QUESTION]
        assert events_during == [["override"]]
        assert meter.events == ["override", "release"]
        assert port.stopped_by is None and port.recording
        assert [line for line in port.log if line.split(" ")[0] in ("QM", "QW")] == []
    finally:
        close_overridden(worker, panel, driver)


def test_the_keep_time_running_out_while_the_question_is_open_releases_it_and_yes_runs_as_an_ordinary_download(
        qtbot, library, tmp_path, monkeypatch):
    """I2 (c): the override's keep time runs out while the question waits. The override is released then, and the
    pending consent is cleared with it. A Yes after that is an ordinary download: it runs, it is not made to act as
    if the override were still held, and it releases nothing more."""
    panel, port, worker, meter, driver = overridden_199c_polling(qtbot, library, tmp_path, "trend")
    events_during: list = []
    try:
        driver.override.emit()
        qtbot.waitUntil(lambda: meter.events == ["override"], timeout=10000)
        asked = question_with_poll(monkeypatch, qtbot, worker, driver, meter, QMessageBox.StandardButton.Yes,
                                   events_during, timeout_gen=True)
        held_at_save: list[list[str]] = []
        worker.trend_log_saved.connect(lambda _path: held_at_save.append(list(meter.events)))
        panel.trend_log_button.click()
        qtbot.waitUntil(lambda: bool(held_at_save), timeout=60000)
        assert asked == [DOWNLOAD_QUESTION]
        assert events_during == [["override"]]
        assert held_at_save == [["override", "release"]]   # the timer released it before Yes ran
        assert port.stopped_by is not None and not port.recording
        assert worker._consent_pending is False
        assert meter.events == ["override", "release"]     # Yes did not release it a second time
        assert len(saved_logs(tmp_path)) == 1
    finally:
        close_overridden(worker, panel, driver)


def test_readings_that_pause_stop_showing_the_numbers_read_before(qtbot, rig):
    """Review M2: a Refresh reads the two readings; then the meter starts recording and the next Refresh pauses them.
    The table must not keep those numbers beside the pause notice as if they were the meter's now: they go until the
    next successful read."""
    panel, port, worker = rig("trend_stopped")
    refresh(qtbot, panel, worker)
    shown = [panel.readings_table.item(row, 1).text() for row in range(panel.readings_table.rowCount())]
    assert all(shown), shown                              # numbers came back on a stopped meter
    port.recording = True                                 # the person starts TrendPlot on the meter
    refresh(qtbot, panel, worker)
    assert panel.paused_label.text() == PAUSED
    after = [panel.readings_table.item(row, 1).text() for row in range(panel.readings_table.rowCount())]
    assert after == ["" for _ in shown], after


# ---- wording that follows the meter: its registers, its raw setup, its bench summary ----------------

@pytest.fixture
def panel_199c(qtbot, library):
    panel = FlukePanel(FLUKE199C, library, StubFlukeWorker(FLUKE199C))
    qtbot.addWidget(panel)
    return panel


def test_register_wording_follows_profile(qtbot, library, panel_199c):
    """The 199C has 15 setup registers and the 123 has 10: each meter's own count, in the tooltip of its Meter
    button (the Clear memories prompt is built from the same count)."""
    assert "15 setup registers" in panel_199c.meter_button.toolTip()
    panel123 = FlukePanel(InstrumentConfig("fluke123", "fluke123", "COM6"), library,
                          StubFlukeWorker("fluke123"))
    qtbot.addWidget(panel123)
    assert "10 setup registers" in panel123.meter_button.toolTip()


def test_raw_setup_title_names_meter(panel_199c):
    panel_199c._on_setup_block(SimpleNamespace(raw=b"\x00", text="", nodes=()))
    assert panel_199c._raw_dialog.windowTitle() == "Fluke 199C setup, as the meter sent it"


def test_space_on_199c_panel_uses_guarded_capture(qtbot, tmp_path):
    """Space on a 199C's page emits the same capture request its own button does: the window calls no meter."""
    hantek = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), hantek, make_fluke_worker=StubFlukeWorker)
    qtbot.addWidget(win)
    add_meters(win, FLUKE199C)
    hantek.status_changed.emit(GREEN)
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select(FLUKE199C.id)
    panel = win.meters_page.panels[FLUKE199C.id]
    asked = []
    panel._ask_capture.connect(lambda *args: asked.append(args))
    win.capture_action.trigger()
    assert len(asked) == 1
    assert asked[0][0] == panel._capture_channels[panel._combo_label]
    assert "capture" not in hantek.calls
    # the capture's save finishes on its own thread: teardown must not close the window mid-capture (closing would
    # ask "A capture is in progress — close anyway?", which a busy machine reached)
    qtbot.waitUntil(lambda: not panel.capture_in_progress(), timeout=10000)


def test_space_on_a_recording_199c_with_the_real_worker_sends_no_query_that_stops_it(qtbot, tmp_path):
    """The window's Space action on a 199C whose TrendPlot is recording, with the REAL FlukeWorker on the
    simulated meter: the recording goes on (`stopped_by` is None) and the action sends no QS, QM, QW or QP
    (an IS is allowed). The routing test above pins which request the action makes; this one pins what the
    meter receives."""
    link = sim199c.fake_link(mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    workers: list[FlukeWorker] = []

    def make_worker(instrument):
        worker = FlukeWorker(instrument, connect=lambda *a, **kw: meter).start()
        workers.append(worker)
        return worker

    hantek = StubWorker()
    win = MainWindow(DeskConfig(path=tmp_path / "cfg.json"), hantek, make_fluke_worker=make_worker)
    qtbot.addWidget(win)
    panel = None
    try:
        add_meters(win, FLUKE199C)
        hantek.status_changed.emit(GREEN)
        win.tabs.setCurrentWidget(win.meters_page)
        win.meters_page.select(FLUKE199C.id)
        panel = win.meters_page.panels[FLUKE199C.id]
        asked: list[tuple] = []
        panel._ask_capture.connect(lambda *args: asked.append(args))
        mark = len(port.log)
        win.capture_action.trigger()
        qtbot.waitUntil(lambda: not panel.capture_in_progress(), timeout=20000)
        assert len(asked) == 1, "the Space action did not reach the panel's worker"
        sent = [line for line in port.log[mark:] if line.split(" ")[0] in ("QS", "QM", "QW", "QP")]
        assert sent == []
        assert port.stopped_by is None and port.recording
    finally:
        for worker in workers:
            assert worker.shutdown(5.0) is True
        if panel is not None:
            panel.shutdown()


def test_slot_panel_shows_source_and_unit(panel_199c):
    panel_199c._on_reading_info({"R1": ("A", "V"), "R2": ("B", "Hz")})
    panel_199c._on_readings({"R1": 0.699, "R2": 1000.0})
    assert panel_199c.reading_values() == {"R1": "0.699 V", "R2": "1000 Hz"}
    assert panel_199c.readings_table.item(0, 0).text() == "R1 · A"


def test_slot_panel_without_sources_keeps_plain_slot_names(panel_199c):
    panel_199c._on_readings({"R1": None, "R2": 2.0})
    assert panel_199c.reading_values() == {"R1": "–", "R2": "2"}
    assert panel_199c.readings_table.item(0, 0).text() == "R1"


def test_math_sends_nothing(qtbot, rig):
    """Editing and evaluating math is arithmetic on a capture in memory: the meter hears nothing, so a
    TrendPlot recording it is making goes on."""
    from .conftest import make_capture

    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    panel.view.set_capture_info("x", make_capture(), None)
    panel.view.show_capture(make_capture())
    sent = len(port.log)
    new = [{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}]
    panel.view.set_math(new)
    panel.view.math_changed.emit(new)
    assert panel.view.math_traces()
    panel.view.set_math([])
    panel.view.math_changed.emit([])
    assert len(port.log) == sent
    assert port.stopped_by is None


def test_a_readings_preflight_timeout_marks_the_readings_stale(qtbot, rig, monkeypatch):
    """Round 3: the 199C's recording check (IS) before its readings is part of reading them. When it times out
    after a good read, the old numbers say they are old and the header keeps the last good time."""
    from metrideck.errors import ScopeTimeout

    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    good, good_time = panel.reading_values(), panel._read_at
    assert good["R1"] not in ("", "–") and panel.last_failure is None
    real_status = FlukeScopeMeter.status
    calls = []

    def status(self):
        calls.append(1)
        if len(calls) == 2:                     # the settings' check is the first of a Refresh, the readings' the second
            raise ScopeTimeout("the meter did not answer IS")
        return real_status(self)

    monkeypatch.setattr(FlukeScopeMeter, "status", status)
    panel.refresh_button.click()
    qtbot.waitUntil(lambda: panel.last_failure is not None, timeout=20000)
    qtbot.waitUntil(lambda: not panel._busy, timeout=10000)
    assert panel.reading_values() == good
    item = panel.readings_table.item(0, 1)
    assert item.data(Qt.ForegroundRole) is not None                    # marked stale
    assert f"{good_time:%H:%M:%S}" in panel.read_at_label.text() and "failed" in panel.read_at_label.text()


# ---- the replay buffer and Capture frame (bench 2026-12-17, hardware-notes 199C-7) ----------------------------

def test_refresh_reports_the_replay_buffer(qtbot, rig):
    panel, port, worker = rig("scope")
    with qtbot.waitSignal(worker.replay_state, timeout=20000) as got:
        panel.refresh_button.click()
    assert got.args == [22, 0]


def test_capture_replay_selects_the_frame_and_keeps_its_index(qtbot, rig):
    panel, port, worker = rig("scope")
    with qtbot.waitSignal(worker.captured, timeout=20000) as got:
        worker.capture_replay(-3, "t")
    capture, settings, tag = got.args
    assert tag == "t" and port.replay_index == -3 and port.in_hold
    assert (settings["Fluke replay frame"], settings["Fluke replay screens"]) == ("-3", "22")
    assert all(len(trace.volts) == 300 for trace in capture.traces.values())
    with qtbot.waitSignal(worker.replay_state, timeout=20000) as state:
        worker.run_action("arm")
    assert state.args == [22, 0] and not port.in_hold


def test_capture_replay_while_recording_sends_nothing_that_ends_it(qtbot, rig):     # Review Focus 2
    panel, port, worker = rig("trend")
    with qtbot.waitSignal(worker.capture_failed, timeout=20000):
        worker.capture_replay(-1, "t")
    assert port.recording and port.stopped_by is None
    assert not [line for line in port.log if line.split(" ")[0] in ("RP", "QW")]


def test_capture_replay_with_b_off_captures_a_alone(qtbot, rig):                     # Review Focus 3
    from metrideck.instruments.fluke.codec import edit_setup
    panel, port, worker = rig("scope")
    port.setup = edit_setup(port.setup, {20: b"\x00\x00"})
    with qtbot.waitSignal(worker.captured, timeout=20000) as got:
        worker.capture_replay(-1, "t")
    assert list(got.args[0].traces) == [1]


# ---- the panel: Depth on the 199C, the Replay row, the partial-sweep notice ------------------------------------

def _recorded(name: str) -> bytes:
    return (Path(__file__).parents[1] / "fluke" / "fixtures" / "199c" / name).read_bytes()


def test_the_199c_panel_offers_depth_with_its_own_items(qtbot, rig):
    panel, port, worker = rig("scope")
    assert not panel.samples_combo.isHidden()
    assert [panel.samples_combo.itemText(i) for i in range(panel.samples_combo.count())] == [
        "300 pts (Glitch detect)", "Up to 3,000 pts (Normal)", "Up to 3,000 pts (Smooth)"]
    assert "AUTO switches glitch detect back on" in panel.samples_combo.toolTip()


def test_depth_normal_on_a_199c_in_auto_writes_node_35_by_the_way_out(qtbot, library, tmp_path):
    from metrideck.instruments.fluke.codec import parse_setup
    link = sim199c.fake_link(mode="scope", manual_register=15, auto_refuses_writes=True)
    meter = FlukeScopeMeter(link)
    worker = FlukeWorker(FLUKE199C, captures_dir=tmp_path / "captures", connect=lambda *a, **kw: meter).start()
    panel = FlukePanel(FLUKE199C, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    try:
        refresh(qtbot, panel, worker)
        qtbot.waitUntil(lambda: panel.samples_combo.isEnabled(), timeout=5000)
        normal = panel.samples_combo.findData("normal")
        panel.samples_combo.setCurrentIndex(normal)
        panel.samples_combo.activated.emit(normal)
        qtbot.waitUntil(lambda: panel._settings.get("Acquisition") == "normal", timeout=20000)
        nodes = {node.id: node.data for node in parse_setup(link._port.setup)}
        assert (nodes[35], nodes[115]) == (b"\x00", b"\x00")
        # final review: the read-back flash gives the Depth box its own tip back, not an empty one
        from metrideck.desk.fluke_panel import SAMPLES_199C_TIP
        qtbot.waitUntil(lambda: panel.samples_combo.toolTip() == SAMPLES_199C_TIP, timeout=5000)
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_depth_follows_the_meter_back_to_glitch_detect_after_auto(qtbot, rig):     # Review Focus 1
    from metrideck.instruments.fluke.codec import edit_setup
    panel, port, worker = rig("scope")
    port.setup = edit_setup(port.setup, {35: b"\x00"})
    refresh(qtbot, panel, worker)
    assert panel.samples_combo.currentData() == "normal"
    port.setup = edit_setup(port.setup, {35: b"\x80"})                  # AUTO on the meter sets glitch detect
    refresh(qtbot, panel, worker)
    assert panel.samples_combo.currentData() == "glitch detect"


def test_the_replay_row_shows_on_the_199c_and_not_on_a_123(qtbot, library, rig):
    panel, port, worker = rig("scope")
    assert not panel.replay_capture_button.isHidden() and not panel.replay_spin.isHidden()
    assert panel.replay_count_label.text() == "of – screens"
    stub = StubFlukeWorker("fluke123")
    panel_123 = FlukePanel(InstrumentConfig("fluke123", "fluke123", "COM8"), library, stub)
    qtbot.addWidget(panel_123)
    assert panel_123.replay_capture_button.isHidden() and panel_123.replay_spin.isHidden()


def test_capture_frame_saves_the_past_screen_and_back_to_live_leaves_replay(qtbot, rig):
    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    assert panel.replay_count_label.text() == "of 22 screens"
    panel.replay_spin.setValue(-2)
    with qtbot.waitSignal(panel.capture_saved, timeout=20000) as saved:
        panel.replay_capture_button.click()
    assert saved.args[0].settings["Fluke replay frame"] == "-2" and port.in_hold
    qtbot.waitUntil(lambda: panel.replay_live_button.isEnabled(), timeout=5000)
    with qtbot.waitSignal(worker.done, timeout=20000):
        panel.replay_live_button.click()
    assert port.replay_index == 0 and not port.in_hold


def test_the_frame_picker_stops_at_the_oldest_screen_the_meter_holds(qtbot, rig):     # Review Focus 5
    panel, port, worker = rig("scope")
    assert panel.replay_spin.minimum() == -99
    refresh(qtbot, panel, worker)
    assert panel.replay_spin.minimum() == -21
    panel.replay_spin.setValue(-50)
    assert panel.replay_spin.value() == -21


def test_a_partial_sweep_capture_tells_the_person(qtbot, rig):
    panel, port, worker = rig("scope")
    port.setup, port.traces = _recorded("qs_normal_100ms.bin"), {10: _recorded("qw10_partial_100ms.bin")}
    refresh(qtbot, panel, worker)
    with qtbot.waitSignal(panel.capture_saved, timeout=20000):
        panel.capture("A")
    assert any("partial sweep, 813 of 2400 samples (406.5 ms of 1.2 s)" in m for m in panel.messages)


# ---- final review fixes ----------------------------------------------------------------------------------------

def test_capture_frame_is_off_while_the_meters_replay_buffer_is_empty(qtbot, rig):
    """Back to live empties the meter's replay buffer (hardware-notes 199C-7): the row then offers no frame."""
    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    with qtbot.waitSignal(panel.capture_saved, timeout=20000):
        panel.replay_capture_button.click()
    qtbot.waitUntil(lambda: panel.replay_live_button.isEnabled(), timeout=5000)
    port.replay_count = 0                               # what AT leaves on the real meter
    with qtbot.waitSignal(worker.replay_state, timeout=20000):
        panel.replay_live_button.click()
    qtbot.waitUntil(lambda: panel.replay_count_label.text() == "of 0 screens", timeout=5000)
    refresh(qtbot, panel, worker)                       # still empty: nothing to capture
    assert not panel.replay_capture_button.isEnabled()
    assert "empty" in panel.replay_capture_button.toolTip()
    port.replay_count = 5                               # it refills while live
    refresh(qtbot, panel, worker)
    assert panel.replay_capture_button.isEnabled()


def test_back_to_live_is_offered_only_while_the_meter_holds_a_screen(qtbot, rig):
    """Back to live empties the meter's replay buffer, so a live meter is not offered it."""
    panel, port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    assert not panel.replay_live_button.isEnabled()
    assert "empties" in panel.replay_live_button.toolTip()
    with qtbot.waitSignal(panel.capture_saved, timeout=20000):
        panel.replay_capture_button.click()
    qtbot.waitUntil(lambda: panel.replay_live_button.isEnabled(), timeout=5000)


def test_an_unreadable_replay_answer_leaves_the_rest_of_refresh(qtbot, rig):
    """A garbled `RP` reply on a mode nobody benched must not take the identity, readings and clock down."""
    panel, port, worker = rig("scope")
    failures = []
    worker.failed.connect(failures.append)
    port.replay_count = "busy"                          # RP answers "busy,0": unreadable
    refresh(qtbot, panel, worker)
    assert failures == []
    assert panel.replay_count_label.text() == "of – screens"
    assert "not read yet" not in panel.clock_label.text()
