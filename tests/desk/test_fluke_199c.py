"""The Fluke 199C in Scope Desk: its panel, its worker, the TrendPlot download and the Log tab.

The meter is `sim199c.fake_link`, the simulated 199C whose TrendPlot records stop on any `QM` or `QW`, as the
real one's do. Every panel here is built on a real `FlukeWorker` whose connect hands it that simulated meter, so
the traffic the simulator's port records (`stopped_by`, `recording`) is what the panel really sent.

Isolation, as the other desk tests: the autouse fixtures of `conftest.py` give a private instrument list and
desk config; the message box is patched, never shown; nothing opens a serial port or a service."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtWidgets import QMessageBox  # noqa: E402

from freescope.datalog.definition import LogDefinition, ReadingRef  # noqa: E402
from freescope.desk.add_instrument import AddInstrumentDialog  # noqa: E402
from freescope.desk.fluke_panel import FlukePanel  # noqa: E402
from freescope.desk.fluke_worker import FlukeWorker  # noqa: E402
from freescope.desk.instruments_page import InstrumentsPage  # noqa: E402
from freescope.desk.library import Library  # noqa: E402
from freescope.desk.log_worker import LogWorker  # noqa: E402
from freescope.instruments.fluke import sim199c  # noqa: E402
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter  # noqa: E402
from freescope.instruments.models import MODELS  # noqa: E402
from freescope.instruments.registry import InstrumentConfig, instruments_path  # noqa: E402

from .test_fluke_panel import StubFlukeWorker  # noqa: E402
from .test_instruments_page import StubCaptureTab  # noqa: E402

FLUKE199C = InstrumentConfig("fluke199c", "fluke199c", "COM9")
PAUSED = "Readings paused: TrendPlot is recording, and reading would stop it"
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
    """One Refresh, waited for to the end (the worker's `done`)."""
    with qtbot.waitSignal(worker.done, timeout=20000):
        panel.refresh_button.click()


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

def test_the_199c_panel_shows_two_readings_and_its_five_decoded_settings(qtbot, rig):
    """A 199C's readings are its two display slots, R1 and R2 (not inputs A and B), and its setup, which
    decodes, fills the settings table with the five keys its setup map gives."""
    panel, _port, worker = rig("scope")
    refresh(qtbot, panel, worker)
    rows = [panel.readings_table.item(row, 0).text() for row in range(panel.readings_table.rowCount())]
    assert rows == ["R1", "R2"]
    assert panel.reading_values()["R1"] not in ("", "-")
    assert len(panel.setting_values()) == 5
    assert panel.last_failure is None


def test_the_199c_panel_is_on_the_instrument_list_and_its_add_dialog(qtbot, tmp_path):
    """The model is addable, so the Add instrument dialog offers it, and a configured 199C opens a Fluke
    panel on the instrument list - not a 123's, and not a dead row."""
    assert MODELS["fluke199c"].addable
    dialog = AddInstrumentDialog(scan=lambda *a, **k: [], list_ports=lambda: [])
    qtbot.addWidget(dialog)
    assert dialog.model_combo.findData("fluke199c") >= 0

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke199c", "model": "fluke199c", "port": "COM9"}]}), encoding="utf-8")
    page = InstrumentsPage(StubCaptureTab(), Library(tmp_path / "lib"), StubFlukeWorker)
    qtbot.addWidget(page)
    panel = page.panels["fluke199c"]
    assert isinstance(panel, FlukePanel)
    assert panel.model is MODELS["fluke199c"]
    rows = [panel.readings_table.item(row, 0).text() for row in range(panel.readings_table.rowCount())]
    assert rows == ["R1", "R2"]


# ---- readings while the meter records a TrendPlot ----------------------------------------------------

def test_a_refresh_on_a_recording_199c_shows_readings_paused_and_sends_nothing_to_stop_it(qtbot, rig):
    """The meter records a TrendPlot: the readings are paused, with the words the brief gives, and no error
    is raised. Nothing the refresh sent ended the recording (`stopped_by` is None), and the settings and the
    clock still came."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    assert not panel.paused_label.isHidden()
    assert panel.paused_label.text() == PAUSED
    assert port.stopped_by is None and port.recording
    assert panel.last_failure is None
    assert len(panel.setting_values()) == 5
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
    assert panel.reading_values()["R1"] not in ("", "-")


# ---- "Download recording" on a 199C ------------------------------------------------------------------

def test_download_while_recording_asks_and_answering_no_sends_nothing(qtbot, rig, monkeypatch, tmp_path):
    """The recording is running: the download asks first, with the words the brief gives. No answers no, and
    then nothing is sent: the port still records, and no log is written."""
    panel, port, worker = rig("trend")
    refresh(qtbot, panel, worker)
    qtbot.waitUntil(lambda: panel.trend_log_button.isEnabled(), timeout=10000)
    asked = ask_recorder(monkeypatch, QMessageBox.StandardButton.No)

    panel.trend_log_button.click()
    assert asked == [DOWNLOAD_QUESTION]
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

def test_the_log_tab_can_read_a_configured_199c(monkeypatch, tmp_path):
    """`fluke199c:R1` in a log definition resolves through the instrument list, and the Log tab has a door for
    the model: a serial ScopeMeter is opened on the 123's connector, as its profile decides what it answers."""
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke199c", "model": "fluke199c", "port": "COM9"}]}), encoding="utf-8")
    definition = LogDefinition(name="199C", readings=(ReadingRef("fluke199c", "R1"),),
                               interval_s=60.0, max_rows=2)
    worker = LogWorker()
    assert worker._instruments(definition) == {"fluke199c": ("fluke199c", "COM9")}
    assert worker._connector("fluke199c") is not None
