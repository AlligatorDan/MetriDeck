"""FlukePanel: one configured Fluke 123 inside the Capture tab.

Most tests drive a stub worker with `FlukeWorker`'s signals and slots, driven the same way the real panel
drives it: through signals, never by calling a slot across threads. The last tests use a real `FlukeWorker`
against the in-process service of the service tests, whose simulated meter sits behind a "COM port". Nothing
here opens a serial port or a service process, and every wait is bounded."""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, Qt, Signal, Slot  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton  # noqa: E402

from metrideck.desk.fluke_panel import CONTROLS_MAX_W, FlukePanel  # noqa: E402
from metrideck.desk.fluke_worker import FlukeWorker  # noqa: E402
from metrideck.records.library import Library  # noqa: E402
from metrideck.errors import DsoError, FlukeRejected  # noqa: E402
from metrideck.instruments.fluke import SetupBlock  # noqa: E402
from metrideck.instruments.fluke.f123 import SetupNode  # noqa: E402
from metrideck.instruments.registry import InstrumentConfig  # noqa: E402

from service import test_slots  # noqa: E402
from .conftest import make_capture  # noqa: E402

rig, no_link_pauses = test_slots.rig, test_slots.no_link_pauses
FLUKE = InstrumentConfig("fluke123", "fluke123", "COM6")
SETUP_NODES = [(10, b"\x01\x03"), (12, b"\x01\x01"), (111, b"\x00\x0f")]
BLOCK = SetupBlock(b"".join(bytes([node]) + data for node, data in SETUP_NODES),
                   [SetupNode(node, data, last) for (node, data), last in zip(SETUP_NODES, (False, False, True))],
                   "SCOPE  1MS/DIV")
ME = os.getpid()


def slot(**kw) -> dict:
    """One instrument slot, as a protocol-2 service status publishes it."""
    public = dict.fromkeys(test_slots.SLOT_KEYS)
    public.update({"id": FLUKE.id, "model": FLUKE.model, "port": FLUKE.port, "state": "closed"})
    public.update(kw)
    return public


class StubFlukeWorker(QObject):
    """The worker the panel talks to: `FlukeWorker`'s signals and slots, answering at once."""

    busy = Signal(bool)
    writing = Signal(bool)                  # a `set_settings` job runs (R7-5): not the generic `busy`
    failed = Signal(str)
    identity = Signal(str)
    settings = Signal(dict)
    setup_block = Signal(object)
    readings = Signal(dict)
    clock = Signal(object)
    captured = Signal(object, dict, object)
    live_frame = Signal(object, dict, int)
    live_state = Signal(bool, str)
    capture_skipped = Signal(object, str)
    capture_failed = Signal(object, str)
    screenshot_saved = Signal(str)
    setup_saved = Signal(str)
    trend_log_saved = Signal(str)             # the CSV of a TrendPlot recording downloaded to the logs folder
    trend_log_notice = Signal(str)            # what the meter's clock has to say about it
    trend_log_ended = Signal()                # the download is over, however it went
    done = Signal(str)
    released = Signal()
    writable = Signal(dict)
    settings_written = Signal(dict, str, int)   # the read-back, the backup path and the write's id (R7-8)
    settings_write_failed = Signal(str, int, object)    # the terminal outcome of a failed write (R7-7, R7-8):
                                                # the message and the write's id
    write_blocked = Signal(str)
    readings_failed = Signal()              # the readings did not come: the numbers on show are not the latest
    readings_stale = Signal(str)            # the display changed during the read: the readings stay, marked stale
    settings_paused = Signal(str)           # the settings wait while a 199C's TrendPlot records

    def __init__(self, instrument: InstrumentConfig | str = "fluke123") -> None:
        super().__init__()
        if isinstance(instrument, InstrumentConfig):
            self.config = instrument
            self.instrument_id = instrument.id
        else:
            self.instrument_id = instrument
            self.config = InstrumentConfig(instrument, "fluke123", None)
        self.calls: list[str] = []
        self.trend_requests: list[tuple[str, str]] = []
        self.identity_text = "FLUKE ELECTRONIC INTERNATIONAL;FLUKE 123;0001;V02.04"
        self.settings_values = {"Input": "A DC coupled", "Timebase": "1 ms/div"}
        self.readings_values = {"A.main": 1.5, "A.sub": 0.25, "B.main": None, "B.sub": None}
        self.clock_value = datetime(2026, 11, 18, 9, 30, 0)
        self.block = BLOCK
        self.capture_settings = {"Instrument": "Fluke 123", "Channel 1 label": "A", "Channel 2 label": "B"}
        self.capture_error: Exception | None = None
        self.readings_error: Exception | None = None
        self.answer_captures = True

    @Slot()
    def refresh(self) -> None:
        self.calls.append("refresh")
        self.identity.emit(self.identity_text)
        self.settings.emit(dict(self.settings_values))
        if self.readings_error is not None:
            self.failed.emit(str(self.readings_error))
            return
        self.readings.emit(dict(self.readings_values))
        self.clock.emit(self.clock_value)           # a refresh reads the meter's clock too

    @Slot(bool, int)
    def set_live_session(self, on: bool, session: int) -> None:
        self.calls.append(f"live:{on}:{session}")
        self.live_state.emit(bool(on), "")

    @Slot()
    def read_setup(self) -> None:
        self.calls.append("read_setup")
        self.setup_block.emit(self.block)

    @Slot(dict, int)
    def set_settings(self, changes: dict, write_id: int) -> None:
        self.calls.append(f"set_settings {sorted(changes.items())}")

    @Slot(str, bool, object, object)
    def capture(self, channels: str, minmax: bool, tag: object = None, hold_wait_s: object = None) -> None:
        self.calls.append(f"capture {channels} minmax={minmax} hold={hold_wait_s}")
        if self.capture_error is not None:
            if tag is not None:                          # as the real worker: the tag answers the capture,
                self.capture_failed.emit(tag, str(self.capture_error))
            self.failed.emit(str(self.capture_error))    # and then the bare failure it also raises
            return
        if not self.answer_captures:
            return                                       # a 20 s transfer: the panel stays busy
        self.captured.emit(make_capture(channels=(1, 2)), dict(self.capture_settings), tag)

    @Slot(str)
    def run_action(self, name: str) -> None:
        self.calls.append(f"run_action {name}")

    @Slot(int)
    def store_setup(self, register: int) -> None:
        self.calls.append(f"store_setup {register}")

    @Slot(int)
    def recall_setup(self, register: int) -> None:
        self.calls.append(f"recall_setup {register}")

    @Slot(str)
    def save_setup(self, path: str) -> None:
        self.calls.append(f"save_setup {path}")

    @Slot(str)
    def load_setup(self, path: str) -> None:
        self.calls.append(f"load_setup {path}")

    @Slot(str)
    def save_screenshot(self, path: str) -> None:
        self.calls.append(f"save_screenshot {path}")

    @Slot(str, str)
    def save_trend_log(self, channels: str, folder: str) -> None:
        self.calls.append("save_trend_log")
        self.trend_requests.append((channels, folder))

    @Slot()
    def sync_clock(self) -> None:
        self.calls.append("sync_clock")
        self.clock.emit(datetime.now())

    @Slot(bool)
    def set_keypad(self, locked: bool) -> None:
        self.calls.append(f"set_keypad {locked}")

    @Slot(float)
    def poll_readings(self, interval_s: float) -> None:
        self.calls.append(f"poll_readings {interval_s}")

    @Slot()
    def stop_polling(self) -> None:
        self.calls.append("stop_polling")

    @Slot()
    def ask_release(self) -> None:
        self.calls.append("ask_release")

    @Slot()
    def override(self) -> None:
        self.calls.append("override")

    def shutdown(self, timeout_s: float = 10.0) -> bool:
        self.calls.append("shutdown")
        return True


@pytest.fixture
def library(tmp_path) -> Library:
    return Library(tmp_path / "library")


def build(qtbot, library: Library, worker: StubFlukeWorker | None = None,
          config: InstrumentConfig = FLUKE, logs_dir=None) -> tuple[FlukePanel, StubFlukeWorker]:
    worker = StubFlukeWorker(config.id) if worker is None else worker
    panel = FlukePanel(config, library, worker, logs_dir=logs_dir)
    qtbot.addWidget(panel)
    return panel, worker


def menu_action(panel: FlukePanel, *words: str):
    """A "Meter" menu action whose text holds every word, submenus included."""
    def walk(actions):
        for action in actions:
            text = action.text().replace("&", "")
            if all(word.lower() in text.lower() for word in words):
                return action
            found = walk(action.menu().actions()) if action.menu() is not None else None
            if found is not None:
                return found
        return None
    found = walk(panel.meter_menu.actions())
    assert found is not None, f"no Meter menu action for {words}"
    return found


def until(qtbot, pred, timeout: int = 10000) -> None:
    qtbot.waitUntil(lambda: bool(pred()), timeout=timeout)


# ---- what the panel shows -------------------------------------------------------------------------

def test_refresh_shows_the_meter_its_settings_and_its_numbers(qtbot, library):
    panel, worker = build(qtbot, library)
    panel.refresh_button.click()
    assert worker.calls == ["refresh"]
    assert "FLUKE 123" in panel.identity_label.text()
    assert panel.setting_values()["Timebase"] == "1 ms/div"
    assert panel.reading_values()["A.main"] == "1.5"
    assert panel.reading_values()["B.main"] == "–"          # a reading the meter does not have


def test_error_status_leaves_only_refresh(qtbot, library):
    panel, worker = build(qtbot, library)
    panel.set_status(slot(state="error", error="could not open COM6: no meter"), ME)
    assert panel.refresh_button.isEnabled()
    for button in (panel.capture_a_button, panel.capture_ab_button, panel.auto_set_button):
        assert not button.isEnabled()
        assert "no meter" in button.toolTip()
    assert "no meter" in panel.status_label.text()
    panel.refresh_button.click()                            # Refresh is how a meter panel retries
    assert worker.calls == ["refresh"]


def test_rejected_reading_is_shown_in_the_panel_never_a_traceback(qtbot, library):
    panel, worker = build(qtbot, library)
    worker.readings_error = FlukeRejected("QM 11", 2, 8, "not valid in the meter's present state")
    panel.refresh_button.click()
    shown = panel.status_row.label.text()
    assert "not valid in the meter's present state" in shown
    assert "Traceback" not in shown and ".py" not in shown
    assert any("not valid in the meter's present state" in m for m in panel.messages)


def test_a_refused_waveform_query_saves_nothing(qtbot, library):
    panel, worker = build(qtbot, library)
    worker.capture_error = FlukeRejected("QW 11", 2, 8, "not valid in the meter's present state")
    panel.capture_a_button.click()
    assert "not valid in the meter's present state" in panel.status_row.label.text()
    assert library.list_captures() == []
    assert panel.capture_a_button.isEnabled()               # the panel is ready for the next try


def test_raw_setup_shows_the_nodes_and_their_hex(qtbot, library):
    panel, worker = build(qtbot, library)
    panel.raw_setup_button.click()
    assert worker.calls == ["read_setup"]
    text = panel.raw_setup_text()
    assert "10" in text and "0x0103" in text
    assert "111" in text and "0x000f" in text


def test_clock_is_shown_and_sync_marked_only_when_the_meter_is_off(qtbot, library):
    panel, worker = build(qtbot, library)
    assert not panel.clock_button.isHidden()                # always there, in a row with the clock
    assert panel.clock_label.text() == "Meter clock: not read yet"
    worker.clock_value = datetime.now() - timedelta(minutes=5)     # the meter says it is five minutes off
    panel.refresh_button.click()                                   # a refresh is what reads its clock
    assert f"{worker.clock_value:%Y-%m-%d %H:%M:%S}" in panel.clock_label.text()
    assert "color" in panel.clock_button.styleSheet()              # marked: the meter is off
    panel.sync_clock_button.click()
    assert "sync_clock" in worker.calls
    assert panel.clock_button.styleSheet() == ""            # the meter answers that it agrees now
    worker.clock_value = datetime.now() + timedelta(seconds=10)    # still close: no mark after the next refresh
    panel.refresh_button.click()
    assert panel.clock_button.styleSheet() == ""


def test_clock_mark_boundary_is_strictly_more_than_clock_off_s(qtbot, library, monkeypatch):
    """Amber only when the meter is MORE than CLOCK_OFF_S (60 s) off: exactly 60 s is not marked, 61 s is."""
    from metrideck.desk import fluke_panel as fp

    fixed = datetime(2026, 12, 6, 10, 0, 0)

    class _FixedDatetime:
        @staticmethod
        def now():
            return fixed

    monkeypatch.setattr("metrideck.desk.fluke_panel.datetime", _FixedDatetime)
    assert fp._clock_off(fixed - timedelta(seconds=60)) == ""
    assert fp._clock_off(fixed - timedelta(seconds=61)) != ""
    panel, _ = build(qtbot, library)
    panel._on_clock(fixed - timedelta(seconds=60))
    assert panel.clock_button.styleSheet() == ""
    panel._on_clock(fixed - timedelta(seconds=61))
    assert "color" in panel.clock_button.styleSheet()


def test_one_clock_button(qtbot, library):
    panel, _ = build(qtbot, library)
    assert panel.clock_button is panel.sync_clock_button
    assert panel.clock_button.text() == "Sync clock"
    texts = [b.text() for b in panel.findChildren(QPushButton)]
    assert texts.count("Sync clock") == 1 and "Sync meter clock" not in texts


def test_clock_button_marked_when_off(qtbot, library):
    panel, _ = build(qtbot, library)
    panel._on_clock(datetime.now() - timedelta(hours=3))
    assert "color" in panel.clock_button.styleSheet()
    panel._on_clock(datetime.now())
    assert panel.clock_button.styleSheet() == ""


def test_clock_off_words():
    from metrideck.desk.fluke_panel import _clock_off

    now = datetime.now()
    assert _clock_off(now - timedelta(hours=3)) == "3.0 hours"
    assert _clock_off(now - timedelta(days=5)) == "5 days"
    assert _clock_off(now - timedelta(days=4000)) == "11.0 years"


def test_missing_reading_is_en_dash():
    from metrideck.desk.fluke_panel import _number, _reading

    assert _reading(None, None) == "–" and _number(None) == "–"


def test_bench_summary_prefers_timebase_and_ranges(qtbot, library):
    panel, _ = build(qtbot, library)
    panel._on_settings({"A": "on", "A coupling": "DC", "A range": "500 mV/div", "B range": "2 V/div",
                        "Timebase": "500 µs/div", "Trigger source": "A"})
    assert panel.bench_summary() == "Timebase 500 µs/div  A range 500 mV/div  B range 2 V/div  Trigger source A"


def test_bench_summary_falls_back_to_the_first_settings(qtbot, library):
    panel, _ = build(qtbot, library)
    panel._on_settings({"Input": "A DC coupled", "Probe": "1:1", "Slope": "rising", "Mode": "auto", "Extra": "x"})
    assert panel.bench_summary() == "Input A DC coupled  Probe 1:1  Slope rising  Mode auto"


# ---- captures ---------------------------------------------------------------------------------------

def test_capture_saves_one_fluke_record_with_channel_labels(qtbot, library):
    panel, worker = build(qtbot, library)
    panel.capture_ab_button.click()
    assert worker.calls[-1] == "capture AB minmax=False hold=None"
    # the file is in the library before the panel hears that it is saved, and the title follows the latter: on a
    # loaded runner the test looked in between (seen on GitHub's windows runner)
    until(qtbot, lambda: library.list_captures() and not panel.saves_pending())
    records = library.list_captures()
    assert len(records) == 1
    assert records[0].client == "Fluke 123"
    assert records[0].channels == [1, 2]
    assert records[0].settings["Channel 1 label"] == "A"
    assert records[0].settings["Serial port"] == "COM6"
    assert "Fluke" in panel.view.title()


def test_minmax_and_the_two_inputs_are_the_meter_options(qtbot, library):
    panel, worker = build(qtbot, library)
    panel.minmax_check.setChecked(True)
    panel.capture_a_button.click()
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=10000)   # the next capture waits for A's save
    panel.capture_b_button.click()
    assert worker.calls[-2:] == ["capture A minmax=True hold=None", "capture B minmax=True hold=None"]


def test_capture_saved_once_and_the_panel_can_capture_again(qtbot, library):
    panel, _ = build(qtbot, library)
    saved: list = []
    panel.capture_saved.connect(saved.append)
    panel.capture_ab_button.click()
    until(qtbot, lambda: len(saved) == 1)
    until(qtbot, lambda: panel.capture_ab_button.isEnabled())
    panel.capture_ab_button.click()
    until(qtbot, lambda: len(saved) == 2)
    assert len(library.list_captures()) == 2


# ---- the capture bar: above the plot, with Name and notes ---------------------------------------------

def test_capture_bar_above_plot(qtbot, library):
    panel, _ = build(qtbot, library)
    assert panel.primary_capture_button.text() == "Capture A+B"
    assert "1f6fbf" in panel.primary_capture_button.styleSheet().lower()      # CAPTURE_FILL
    assert panel.primary_capture_button is panel.capture_ab_button
    # the bar and the plot share the right-hand column; the bar is not in the left scroll area
    assert panel.primary_capture_button.parentWidget() is panel.view.parentWidget()
    assert panel.trend_log_button.parentWidget() is panel.view.parentWidget()
    assert panel.meta.parentWidget() is panel.view.parentWidget()
    assert not panel.primary_capture_button.isAncestorOf(panel.scroll)
    assert panel.scroll.widget().isAncestorOf(panel.auto_set_button)
    assert not panel.scroll.widget().isAncestorOf(panel.primary_capture_button)
    assert panel.meta.name_edit.text() == "Fluke 123 1"


def test_capture_bar_restyles_with_the_theme(qtbot, library):
    panel, _ = build(qtbot, library)
    panel.apply_theme(False)
    assert "1f6fbf" in panel.primary_capture_button.styleSheet().lower()
    panel.apply_theme(True)
    assert "1f6fbf" in panel.primary_capture_button.styleSheet().lower()


def test_fluke_capture_uses_typed_name_and_notes(qtbot, library):
    panel, _ = build(qtbot, library)
    panel.meta.name_edit.setText("Bench run 7")
    panel.meta.notes_edit.setText("probe x10")
    saved: list = []
    panel.capture_saved.connect(saved.append)
    panel.capture("A+B")
    until(qtbot, lambda: len(saved) == 1)
    record = saved[0]
    assert record.name == "Bench run 7" and record.notes == "probe x10"
    assert panel.meta.name_edit.text() == "Bench run 8"


def test_name_snapshot_at_request(qtbot, library):
    """The name and notes are read when Capture is pressed: the reply arrives later, and editing the fields
    while the meter is still transferring does not rename that capture."""
    panel, worker = build(qtbot, library)
    worker.answer_captures = False              # the meter holds its reply: the transfer is still running
    panel.meta.name_edit.setText("Run 3")
    panel.meta.notes_edit.setText("first")
    saved: list = []
    panel.capture_saved.connect(saved.append)
    panel.capture("A+B")
    tag = panel._request
    panel.meta.name_edit.setText("Typed later")
    panel.meta.notes_edit.setText("second")
    worker.captured.emit(make_capture(channels=(1, 2)), dict(worker.capture_settings), tag)
    until(qtbot, lambda: len(saved) == 1)
    assert saved[0].name == "Run 3" and saved[0].notes == "first"
    assert panel.meta.name_edit.text() == "Typed later"
    assert panel.meta.notes_edit.text() == "second"


def test_failed_capture_keeps_typed_name(qtbot, library):
    panel, worker = build(qtbot, library)
    worker.capture_error = RuntimeError("refused")
    panel.meta.name_edit.setText("Keep me")
    panel.capture("A+B")
    assert panel.meta.name_edit.text() == "Keep me"
    assert library.list_captures() == []


def test_tagged_capture_failure_keeps_typed_name_and_clears_the_pending_capture(qtbot, library):
    """The meter refuses this capture by its tag: the typed name stays, and nothing is left pending."""
    panel, worker = build(qtbot, library)
    worker.answer_captures = False
    panel.meta.name_edit.setText("Keep me")
    panel.capture("A+B")
    assert panel.capture_in_progress()
    worker.capture_failed.emit(panel._request, "refused")
    assert panel.meta.name_edit.text() == "Keep me"
    assert not panel.capture_in_progress()
    assert library.list_captures() == []


def test_bare_failure_keeps_a_typed_capture_name_and_notes(qtbot, library):
    """A worker that answers captures by tag: a bare `failed` is some other read that went wrong. The typed
    capture still waits for its own answer, and the name and notes the person gave it are kept."""
    panel, worker = build(qtbot, library)
    worker.answer_captures = False
    panel.meta.name_edit.setText("probe X")
    panel.meta.notes_edit.setText("n")
    saved: list = []
    panel.capture_saved.connect(saved.append)
    panel.capture("A+B")
    tag = panel._request
    worker.failed.emit("a read went wrong")
    assert panel.capture_in_progress()
    worker.captured.emit(make_capture(channels=(1, 2)), dict(worker.capture_settings), tag)
    until(qtbot, lambda: len(saved) == 1)
    assert saved[0].name == "probe X" and saved[0].notes == "n"


def test_capture_buttons_stay_off_until_the_typed_save_is_done(qtbot, library, monkeypatch):
    """While a typed capture is still being saved, its buttons (and so Space) stay off, so a second press
    cannot reuse the automatic name. Once the save is done the buttons are back and the name has counted up."""
    panel, _ = build(qtbot, library)
    release = threading.Event()
    real_save = library.save_capture

    def held_save(*args, **kwargs):
        release.wait(10)
        return real_save(*args, **kwargs)

    monkeypatch.setattr(library, "save_capture", held_save)
    panel.meta.name_edit.setText("Run 3")
    try:
        panel.capture("A+B")
        qtbot.waitUntil(lambda: panel.saves_pending(), timeout=10000)
        assert panel._meta_saves
        for button in panel.capture_buttons.values():
            assert not button.isEnabled()
    finally:
        release.set()
    until(qtbot, lambda: not panel.saves_pending())
    for button in panel.capture_buttons.values():
        assert button.isEnabled()
    assert panel.meta.name_edit.text() == "Run 4"


def test_a_failure_shows_once_in_the_status_row_and_the_status_line_stays_out(qtbot, library):
    panel, _ = build(qtbot, library)
    panel._on_failed("meter refused")
    assert panel.status_row.label.text() == "meter refused"
    assert panel.status_label.text() == ""
    assert panel.status_label.isHidden()
    assert not panel.status_label.sizePolicy().retainSizeWhenHidden()


def test_bench_capture_name_unchanged(qtbot, library):
    """Capture all keeps today's name for its captures: the panel's label, and no notes."""
    panel, _ = build(qtbot, library)
    panel.meta.name_edit.setText("Typed name")
    panel.meta.notes_edit.setText("typed notes")
    done: list = []
    panel.bench_capture_done.connect(lambda tag, record, reason: done.append((tag, record, reason)))
    panel.request_bench_capture("tag-1")
    until(qtbot, lambda: done)
    record = done[0][1]
    assert record is not None and record.name == "Fluke 123 A+B" and record.notes == ""
    assert panel.meta.name_edit.text() == "Typed name"


def test_bench_capture_does_not_count_the_name_up(qtbot, library):
    """A Capture all capture is not the person's: even a Name field that shows its name stays as it is."""
    panel, _ = build(qtbot, library)
    panel.meta.name_edit.setText("Fluke 123 A+B")
    done: list = []
    panel.bench_capture_done.connect(lambda tag, record, reason: done.append((tag, record, reason)))
    panel.request_bench_capture("tag-2")
    until(qtbot, lambda: done and done[0][1] is not None)
    assert panel.meta.name_edit.text() == "Fluke 123 A+B"


@pytest.mark.parametrize("config", [
    InstrumentConfig("fluke123", "fluke123", "COM6"),
    InstrumentConfig("fluke190", "fluke190", "FAKE190"),        # four inputs: the widest action grid
    InstrumentConfig("fluke199c", "fluke199c", "COM9"),
], ids=["123", "190", "199C"])
def test_controls_column_starts_at_most_360_px(qtbot, library, config):
    """On a 1280 x 800 window, once laid out, the controls column is at most CONTROLS_MAX_W wide: the width the
    splitter actually gives it, not the value the constructor asked for."""
    panel, _ = build(qtbot, library, config=config)
    panel.resize(1280, 800)
    panel.show()
    qtbot.waitExposed(panel)
    qtbot.waitUntil(lambda: panel.splitter.sizes()[1] > 0, timeout=5000)
    QApplication.processEvents()
    assert 0 < panel.splitter.sizes()[1] <= CONTROLS_MAX_W, (config.id, panel.splitter.sizes())


# ---- a 123's readings: the value, the time the meter keeps for it, and the dash for none ---------------

def test_123_readings_show_value_with_its_time_and_dash_for_none(qtbot, library):
    """A 123 reads by input. A reading the meter keeps a time for (TrendPlot maximum, average, minimum) shows that
    time in brackets after its value; a reading with no value, or none sent, shows the dash."""
    panel, worker = build(qtbot, library)
    worker.readings.emit({"A.main": 1.5, "A.max": 2.0, "A.max_time": 12.5,
                          "B.main": None, "B.max": None, "B.max_time": None})
    table = panel.readings_table
    assert table.item(0, 1).text() == "1.5"                     # A Main
    assert table.item(2, 1).text() == "2 (at 12.5 s)"          # A Maximum, with the time the meter took it
    assert table.item(1, 1).text() == "–"                       # A Sub: not sent at all
    assert table.item(0, 2).text() == "–"                       # B Main: sent as None
    assert table.item(2, 2).text() == "–"                       # B Maximum: no value, so no time either


# ---- the TrendPlot recording -------------------------------------------------------------------------


def test_the_recording_button_follows_what_the_meter_says(qtbot, library, tmp_path):
    """"Download recording" is offered only while the meter says TrendPlot is on: with it off there is no
    recording in the meter to ask for."""
    panel, worker = build(qtbot, library, logs_dir=tmp_path / "logs")
    assert not panel.trend_log_button.isEnabled()            # nothing read from the meter yet
    assert "TrendPlot" in panel.trend_log_button.toolTip()
    worker.settings.emit({"TrendPlot": "on", "A": "on", "B": "on"})
    assert panel.trend_log_button.isEnabled()
    worker.settings.emit({"TrendPlot": "off", "A": "on", "B": "on"})
    assert not panel.trend_log_button.isEnabled()
    assert "TrendPlot is off" in panel.trend_log_button.toolTip()


def test_download_recording_asks_for_the_inputs_that_are_on(qtbot, library, tmp_path):
    """The panel asks its own worker to save the meter's TrendPlot as a log, for the inputs the meter has
    on, into the logs folder it was given."""
    panel, worker = build(qtbot, library, logs_dir=tmp_path / "logs")
    worker.settings.emit({"TrendPlot": "on", "A": "on", "B": "off"})
    panel.trend_log_button.click()
    assert worker.calls[-1] == "save_trend_log"
    assert worker.trend_requests == [("A", str(tmp_path / "logs"))]


def test_closing_during_a_download_is_asked_about(qtbot, library, tmp_path):
    panel, worker = build(qtbot, library, logs_dir=tmp_path / "logs")
    worker.settings.emit({"TrendPlot": "on", "A": "on", "B": "on"})
    assert not panel.capture_in_progress()
    panel.trend_log_button.click()
    assert panel.capture_in_progress()
    worker.failed.emit("a reading went wrong")                 # something else the meter was doing
    assert panel.capture_in_progress()
    worker.trend_log_ended.emit()
    assert not panel.capture_in_progress()


def test_closing_is_asked_about_until_the_last_download_is_over(qtbot, library, tmp_path):
    panel, worker = build(qtbot, library, logs_dir=tmp_path / "logs")
    worker.settings.emit({"TrendPlot": "on", "A": "on", "B": "on"})
    panel.download_recording()
    panel.download_recording()
    worker.trend_log_ended.emit()
    assert panel.capture_in_progress()
    worker.trend_log_ended.emit()
    assert not panel.capture_in_progress()


def test_download_recording_tells_the_person_where_it_went(qtbot, library, tmp_path):
    """The saved log's path, and anything the meter's clock has to say about its times, come back to the
    panel, which stays ready for the next download."""
    panel, worker = build(qtbot, library, logs_dir=tmp_path / "logs")
    worker.settings.emit({"TrendPlot": "on", "A": "on", "B": "on"})
    path = tmp_path / "logs" / "2026-11-18_093000_TrendPlot.csv"
    worker.trend_log_notice.emit("the meter clock is off by 3 minutes; times are the meter's")
    worker.trend_log_saved.emit(str(path))
    until(qtbot, lambda: any(str(path) in line for line in panel.messages))
    assert any("meter clock is off" in line for line in panel.messages)
    assert panel.trend_log_button.isEnabled()               # ready for the next download


def test_the_panel_is_quiet_while_a_transfer_runs(qtbot, library):
    worker = StubFlukeWorker()
    worker.answer_captures = False                          # answers nothing: a 20 s screen transfer
    panel, _ = build(qtbot, library, worker)
    panel.capture_ab_button.click()
    assert not panel.capture_ab_button.isEnabled() and not panel.auto_set_button.isEnabled()
    assert panel.capture_in_progress()
    assert panel.refresh_button.isEnabled()


# ---- the meter's own actions ------------------------------------------------------------------------

def test_destructive_actions_ask_first(qtbot, library, monkeypatch):
    panel, worker = build(qtbot, library)
    asked: list[str] = []
    Btn = QMessageBox.StandardButton
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a[2]) or Btn.No)
    monkeypatch.setattr("metrideck.desk.fluke_panel.QFileDialog.getOpenFileName",
                        staticmethod(lambda *a, **k: (str(library.dir / "meter.fluke-setup.json"), "")))
    for words in (("default setup",), ("reset",), ("clear memories",), ("power off",)):
        menu_action(panel, *words).trigger()
    panel.load_setup_button.click()
    assert worker.calls == []                                 # nothing reached the meter, file picked or not
    assert len(asked) == 5
    assert any("saved setups" in text for text in asked)      # Clear memories says what it wipes
    assert any("replaced" in text for text in asked)          # Load setup says it programs the meter
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: Btn.Yes)
    menu_action(panel, "reset").trigger()
    assert worker.calls == ["run_action reset", "refresh"]      # and the panel reads the meter again


def test_refresh_follows_the_actions_that_change_the_meter(qtbot, library, monkeypatch):
    panel, worker = build(qtbot, library)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    panel.auto_set_button.click()
    menu_action(panel, "default", "setup").trigger()
    menu_action(panel, "recall", "setup").menu().actions()[2].trigger()
    menu_action(panel, "reset").trigger()
    asked_actions = [call for call in worker.calls if call != "refresh"]
    assert asked_actions == ["run_action auto_set", "run_action default_setup", "recall_setup 3",
                             "run_action reset"]
    assert worker.calls.count("refresh") == 4             # each one of those changes what the meter shows


def test_store_setup_asks_for_a_register_and_leaves_the_panel_as_it_is(qtbot, library):
    panel, worker = build(qtbot, library)
    submenu = menu_action(panel, "store", "setup").menu()
    assert [action.text() for action in submenu.actions()] == [str(n) for n in range(1, 11)]
    submenu.actions()[4].trigger()
    assert worker.calls == ["store_setup 5"]


def test_setup_and_screenshot_files_go_to_and_from_the_meter(qtbot, library, monkeypatch):
    panel, worker = build(qtbot, library)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr("metrideck.desk.fluke_panel.QFileDialog.getSaveFileName",
                        staticmethod(lambda *a, **k: (str(library.dir / "meter.png"), "")))
    monkeypatch.setattr("metrideck.desk.fluke_panel.QFileDialog.getOpenFileName",
                        staticmethod(lambda *a, **k: (str(library.dir / "meter.fluke-setup.json"), "")))
    panel.screenshot_button.click()
    panel.save_setup_button.click()
    panel.load_setup_button.click()
    joined = " ".join(worker.calls)
    assert "save_screenshot" in joined and "save_setup" in joined and "load_setup" in joined
    assert worker.calls.count("refresh") == 1              # Load setup is the one that programs the meter


def test_power_on_cannot_be_reached_and_says_why(qtbot, library):
    panel, _ = build(qtbot, library)
    action = menu_action(panel, "power on")
    assert not action.isEnabled()
    assert "power button" in action.toolTip()
    assert panel.meter_menu.toolTipsVisible()              # so the reason shows on hover (ruling G2)


def test_keypad_locks_and_unlocks(qtbot, library):
    panel, worker = build(qtbot, library)
    assert panel.keypad_button.text() == "Lock keypad"
    panel.keypad_button.click()
    assert worker.calls == ["set_keypad True"]
    assert panel.keypad_button.text() == "Unlock keypad"
    panel.keypad_button.click()
    assert worker.calls[-1] == "set_keypad False"
    assert panel.keypad_button.text() == "Lock keypad"


def test_meter_menu_is_a_button_of_the_panel(qtbot, library):
    panel, _ = build(qtbot, library)
    assert panel.meter_button.menu() is panel.meter_menu
    assert "Meter" in panel.meter_button.text()
    top_texts = [a.text().replace("&", "") for a in panel.meter_menu.actions()]
    for expected in ("Default setup…", "Store setup", "Recall setup", "Power off…", "Power on",
                     "Reset…", "Clear memories…"):
        assert expected in top_texts
    for moved in ("Screenshot…", "Sync clock", "Save setup to file…", "Load setup from file…", "Lock keypad"):
        assert moved not in top_texts


def test_ask_and_override_go_to_this_meter(qtbot, library):
    panel, worker = build(qtbot, library)
    panel.ask_release()
    panel.override()
    assert worker.calls == ["ask_release", "override"]


# ---- the same panel with a real worker and the in-process service ------------------------------------

@pytest.fixture
def bench_registry(_temp_registry, tmp_path, monkeypatch):
    """The instrument list a real `FlukeWorker` reads for its meter's port: the bench's two meters."""
    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    from metrideck.instruments.registry import instruments_path

    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"},
        {"id": "fluke123-2", "model": "fluke123", "port": "COM7"}]}), encoding="utf-8")


@pytest.fixture
def real_panel(qtbot, bench_registry, rig, library):
    """A `FlukePanel` whose worker really talks to the bench's simulated meter on "COM6"."""
    worker = FlukeWorker("fluke123").start()
    panel = FlukePanel(FLUKE, library, worker)
    qtbot.addWidget(panel)
    try:
        yield panel, worker
    finally:
        assert worker.shutdown(5.0) is True


def test_fluke_panel_recovers_after_error(qtbot, real_panel, rig):
    """Its slot's `open_link` fails, so the panel says so and only Refresh is left. With the port back the
    slot still reports `error`: Refresh itself reopens it, the readings appear and it is free again."""
    panel, _ = real_panel
    rig.bench.failures = [DsoError("no meter on COM6")]
    panel.refresh_button.click()
    until(qtbot, lambda: "no meter on COM6" in panel.status_row.label.text())
    assert "no meter on COM6" in panel.status_row.label.text()
    slot_state = rig.meter_status()
    assert slot_state["state"] == "error"
    panel.set_status(slot_state, ME)
    until(qtbot, lambda: panel.refresh_button.isEnabled(), timeout=5000)
    assert not panel.capture_ab_button.isEnabled()

    rig.bench.failures = []                                # the meter is back; the slot has not noticed
    assert rig.meter_status()["state"] == "error"
    panel.refresh_button.click()
    until(qtbot, lambda: "V02.04" in panel.identity_label.text(), timeout=10000)
    until(qtbot, lambda: panel.reading_values()["A.main"] not in (None, "", "–"))
    until(qtbot, lambda: "not read yet" not in panel.clock_label.text(), timeout=10000)   # its clock too
    after = rig.meter_status()
    assert after["state"] in ("open", "closed") and after["error"] is None, after
    assert rig.port.opens >= 1 and rig.port2.opens == 0     # only its own meter was ever opened
    panel.set_status(after, ME)
    until(qtbot, lambda: panel.capture_ab_button.isEnabled(), timeout=5000)


def test_fluke_capture_through_the_service_enters_the_library_once(qtbot, real_panel, rig, library):
    panel, _ = real_panel
    panel.capture_ab_button.click()
    until(qtbot, lambda: library.list_captures(), timeout=20000)
    until(qtbot, lambda: panel.capture_ab_button.isEnabled(), timeout=5000)
    records = library.list_captures()
    assert len(records) == 1 and records[0].client == "Fluke 123"
    assert rig.port.opens >= 1 and rig.port2.opens == 0   # only its own meter was opened
    shown = panel.setting_values()
    assert shown["A range"] == "500 mV/div" and shown["Timebase"] == "500 µs/div"
    assert ":CHANnel1:COUPling" not in shown and "Fluke identity" not in shown
    left_lo, left_hi = panel.view.plot.getPlotItem().vb.viewRange()[1]
    right_lo, right_hi = panel.view.vb2.viewRange()[1]
    assert -2.2 <= left_lo <= -1.95 and 1.95 <= left_hi <= 2.2
    assert -6.5 <= right_lo <= -5.9 and 9.9 <= right_hi <= 10.4
    assert "Freshness unknown" not in panel.view.title()


def test_shutdown_drains_a_save_that_is_already_on_its_way(qtbot, library):
    from PySide6.QtCore import QCoreApplication

    panel, _ = build(qtbot, library)
    saved: list = []
    panel.capture_saved.connect(saved.append)
    panel.capture_ab_button.click()               # the stub answers at once; the save runs on its own thread
    panel.shutdown()                              # the window is closing: the save still finishes
    QCoreApplication.sendPostedEvents()           # as the window's drain does, so its result is delivered
    assert len(library.list_captures()) == 1 and len(saved) == 1


def test_a_transfer_that_never_finished_saves_nothing(qtbot, real_panel, rig, library):
    """Stopping the worker cuts a 20 s transfer short; the panel then drains and finds nothing to save."""
    panel, worker = real_panel
    rig.port.arm("QW 11")
    panel.capture_ab_button.click()
    assert rig.port.entered.wait(10), "the meter was never reached"
    try:
        assert worker.shutdown(5.0) is True
        panel.shutdown()
        assert library.list_captures() == []
    finally:
        rig.port.gate.set()


# ---- F1: layout, identity short form, and no horizontal scrollbar at 1280x800 -----------------------

def test_identity_shows_short_form_and_keeps_full_text_in_tooltip(qtbot, library):
    panel, worker = build(qtbot, library)
    full = "FLUKE 123;V02.04;2009-01-12;English,French,German,Dutch,Spanish,Portugese,Italian,Japanese"
    worker.identity.emit(full)
    assert panel.identity_label.text() == "Fluke 123 · firmware V02.04 (2009-01-12)"
    assert panel.identity_label.toolTip() == full

    worker.identity.emit("unparsed meter id")
    assert panel.identity_label.text() == "unparsed meter id"
    assert panel.identity_label.toolTip() == "unparsed meter id"


def test_fluke_panel_fits_1280x800_window_without_horizontal_scrollbar(qtbot, library, tmp_path, monkeypatch):
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QApplication, QHeaderView, QScrollArea
    from metrideck.config import DeskConfig
    from metrideck.desk.window import MainWindow
    from .test_window import StubWorker

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    from metrideck.instruments.registry import instruments_path
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")

    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps", reports_dir=tmp_path / "rep")
    win = MainWindow(cfg, StubWorker(), make_fluke_worker=lambda ident: StubFlukeWorker(ident))
    qtbot.addWidget(win)
    win.resize(1280, 800)
    win.show()
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select("fluke123")
    panel = win.meters_page.panels["fluke123"]
    panel.worker.identity.emit(
        "FLUKE 123;V02.04;2009-01-12;English,French,German,Dutch,Spanish,Portugese,Italian,Japanese,Korean,Chinese")
    panel.worker.settings.emit({
        "TrendPlot": "off", "A": "on", "B": "on", "A coupling": "DC", "B coupling": "DC",
        "A probe": "1:1", "B probe": "1:1", "A range": "500 mV/div", "B range": "2 V/div",
        "Timebase": "500 µs/div", "Trigger source": "B", "Trigger slope": "rising",
        "Trigger level": "+0.41 div",
    })
    panel.worker.readings.emit({"A.main": 1.234, "A.sub": 50.0, "B.main": 2.345, "B.sub": 60.0})
    QApplication.processEvents()

    scroll = panel.findChild(QScrollArea)
    assert scroll is not None
    hbar = scroll.horizontalScrollBar()
    assert not hbar.isVisible() or hbar.maximum() == 0
    # Horizontal fit with watch deck expanded, and full vertical+horizontal fit when deck is collapsed
    vp = scroll.viewport().rect()
    for btn in (panel.auto_set_button, panel.arm_button,
                panel.force_trigger_button, panel.screenshot_button, panel.clock_button,
                panel.keypad_button, panel.save_setup_button, panel.load_setup_button,
                panel.meter_button):
        top_left = btn.mapTo(scroll.viewport(), QPoint(0, 0))
        bottom_right = btn.mapTo(scroll.viewport(), QPoint(btn.width() - 1, btn.height() - 1))
        assert top_left.x() >= vp.left() and bottom_right.x() <= vp.right(), (
            f"{btn.text()} clipped horizontally: {top_left}..{bottom_right} vs {vp}"
        )
    win.meters_page.deck.set_collapsed(True)
    QApplication.processEvents()
    assert not hbar.isVisible() or hbar.maximum() == 0
    vp = scroll.viewport().rect()
    for btn in (panel.auto_set_button, panel.arm_button,
                panel.force_trigger_button, panel.screenshot_button, panel.clock_button,
                panel.keypad_button, panel.save_setup_button, panel.load_setup_button,
                panel.meter_button):
        top_left = btn.mapTo(scroll.viewport(), QPoint(0, 0))
        bottom_right = btn.mapTo(scroll.viewport(), QPoint(btn.width() - 1, btn.height() - 1))
        assert vp.contains(top_left) and vp.contains(bottom_right), f"{btn.text()} clipped: {top_left}..{bottom_right} vs {vp}"
    # the capture bar is above the plot, not in the controls: it fits the panel, with no scrolling
    for btn in (panel.capture_a_button, panel.capture_b_button, panel.capture_ab_button, panel.minmax_check,
                panel.trend_log_button):
        top_left = btn.mapTo(panel, QPoint(0, 0))
        bottom_right = btn.mapTo(panel, QPoint(btn.width() - 1, btn.height() - 1))
        assert panel.rect().contains(top_left) and panel.rect().contains(bottom_right), btn.text()

    # Unlock keypad text is wider: panel still fits without horizontal scrollbar or clipping
    panel.keypad_button.click()
    QApplication.processEvents()
    assert not hbar.isVisible() or hbar.maximum() == 0
    vp = scroll.viewport().rect()
    top_left = panel.keypad_button.mapTo(scroll.viewport(), QPoint(0, 0))
    bottom_right = panel.keypad_button.mapTo(scroll.viewport(), QPoint(panel.keypad_button.width() - 1,
                                                                     panel.keypad_button.height() - 1))
    assert vp.contains(top_left) and vp.contains(bottom_right)

    # C3: Readings table shows header + all 5 rows without vertical scrollbar
    vbar = panel.readings_table.verticalScrollBar()
    assert not vbar.isVisible() or vbar.maximum() == 0
    rvp = panel.readings_table.viewport().rect()
    for r in range(panel.readings_table.rowCount()):
        y = panel.readings_table.rowViewportPosition(r)
        h = panel.readings_table.rowHeight(r)
        assert y >= rvp.top() and y + h <= rvp.bottom() + 1

    for table in (panel.settings_table, panel.readings_table):
        hdr = table.horizontalHeader()
        assert hdr.sectionResizeMode(0) == QHeaderView.ResizeToContents
        assert hdr.stretchLastSection() or hdr.sectionResizeMode(table.columnCount() - 1) == QHeaderView.Stretch


# ---- C2 & C4: dated filenames and button enable/disable rules -----------------------------------------

def test_proposed_screenshot_and_setup_names_include_timestamp(qtbot, library, monkeypatch):
    from metrideck.desk.fluke_panel import proposed_screenshot_name, proposed_setup_name

    fixed = datetime(2026, 12, 1, 21, 30, 5)
    assert proposed_screenshot_name("fluke123", fixed) == "fluke123-screen-2026-12-01_21-30-05.png"
    assert proposed_setup_name("fluke123", fixed) == "fluke123-2026-12-01_21-30-05.fluke-setup.json"

    class _FixedDatetime:
        @staticmethod
        def now():
            return fixed

    monkeypatch.setattr("metrideck.desk.fluke_panel.datetime", _FixedDatetime)
    proposed: list[str] = []
    monkeypatch.setattr("metrideck.desk.fluke_panel.QFileDialog.getSaveFileName",
                        staticmethod(lambda _p, _t, path, *_a: (proposed.append(path) or "", "")))
    panel, _ = build(qtbot, library)
    panel.screenshot_button.click()
    panel.save_setup_button.click()
    assert proposed == [
        str(library.dir / "fluke123-screen-2026-12-01_21-30-05.png"),
        str(library.dir / "fluke123-2026-12-01_21-30-05.fluke-setup.json"),
    ]


def test_new_meter_buttons_disabled_when_busy_or_blocked(qtbot, library):
    panel, worker = build(qtbot, library)
    buttons = (panel.screenshot_button, panel.clock_button, panel.keypad_button,
               panel.save_setup_button, panel.load_setup_button, panel.meter_button)
    for btn in buttons:
        assert btn.isEnabled()
        assert btn.toolTip()

    panel.clock_button.click()
    assert "sync_clock" in worker.calls

    worker.busy.emit(True)
    for btn in buttons:
        assert not btn.isEnabled()
    worker.busy.emit(False)
    for btn in buttons:
        assert btn.isEnabled()

    worker.answer_captures = False
    panel.capture_ab_button.click()
    for btn in buttons:
        assert not btn.isEnabled()
    panel._pending.clear()
    panel._paint_controls()

    panel.set_status(slot(state="error", error="no meter on COM6"), ME)
    for btn in buttons:
        assert not btn.isEnabled()
        assert "no meter on COM6" in btn.toolTip()


# ---- F4: off inputs disabled and refused at once -----------------------------------------------------

def test_off_input_disables_buttons_with_tooltip_and_refuses_capture(qtbot, library):
    panel, worker = build(qtbot, library)
    # before settings are read (or when settings don't say A/B), capture buttons stay enabled
    assert panel.capture_a_button.isEnabled() and panel.capture_b_button.isEnabled() and panel.capture_ab_button.isEnabled()

    worker.settings.emit({"A": "on", "B": "off"})
    assert panel.capture_a_button.isEnabled()
    assert not panel.capture_b_button.isEnabled()
    assert not panel.capture_ab_button.isEnabled()
    assert "Input B is off" in panel.capture_b_button.toolTip()
    assert "Input B is off" in panel.capture_ab_button.toolTip()

    panel.capture("B")
    assert worker.calls == []
    assert "Input B is off" in panel.status_row.label.text()
    panel.capture("A+B")
    assert worker.calls == []
    assert library.list_captures() == []

    worker.settings.emit({"A": "off", "B": "on"})
    assert not panel.capture_a_button.isEnabled()
    assert panel.capture_b_button.isEnabled()
    assert not panel.capture_ab_button.isEnabled()
    assert "Input A is off" in panel.capture_a_button.toolTip()
    panel.capture("A")
    assert worker.calls == []
    assert "Input A is off" in panel.status_row.label.text()

    worker.settings.emit({"A": "off", "B": "off"})
    assert not panel.capture_a_button.isEnabled()
    assert not panel.capture_b_button.isEnabled()
    assert not panel.capture_ab_button.isEnabled()
    assert "A and B" in panel.capture_ab_button.toolTip()

    worker.settings.emit({"A": "on", "B": "on"})
    assert panel.capture_a_button.isEnabled() and panel.capture_b_button.isEnabled() and panel.capture_ab_button.isEnabled()


# ---- R1 & Z4: two-channel capture + diff does not squeeze controls; status line does not jump -------

def test_fluke_panel_controls_do_not_scroll_when_showing_ab_capture_and_diff(qtbot, library, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from metrideck.config import DeskConfig
    from metrideck.desk.window import MainWindow
    from .test_window import StubWorker

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    from metrideck.instruments.registry import instruments_path
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")

    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps", reports_dir=tmp_path / "rep")
    win = MainWindow(cfg, StubWorker(), make_fluke_worker=lambda ident: StubFlukeWorker(ident))
    qtbot.addWidget(win)
    win.resize(1280, 800)
    win.show()
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select("fluke123")
    panel = win.meters_page.panels["fluke123"]
    QApplication.processEvents()

    empty_ctrl_w = panel.splitter.sizes()[1]
    hbar = panel.scroll.horizontalScrollBar()
    assert hbar.maximum() == 0

    # Show a two-channel A+B capture
    panel.capture_ab_button.click()
    until(qtbot, lambda: len(panel.view.curves) == 2)
    QApplication.processEvents()
    assert hbar.maximum() == 0
    assert panel.splitter.sizes()[1] >= empty_ctrl_w

    # Turn a math channel (A - B) on
    panel.view.set_math([{"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}])
    QApplication.processEvents()
    assert panel.view._math_curves["M1"].isVisible()
    assert hbar.maximum() == 0
    assert panel.splitter.sizes()[1] >= empty_ctrl_w

    # Cursor readout columns still keep identical geometry when dragging cursors
    panel.view.set_cursors(-0.0002, 0.0002)
    QApplication.processEvents()
    geom_before = [(c.x(), c.width()) for c in panel.view.readout_value_cells()]
    assert geom_before
    panel.view.set_cursors(-0.0001, 0.0001)
    QApplication.processEvents()
    assert [(c.x(), c.width()) for c in panel.view.readout_value_cells()] == geom_before


def test_fluke_panel_status_line_does_not_jump_between_free_and_in_use(qtbot, library, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from metrideck.config import DeskConfig
    from metrideck.desk.window import MainWindow
    from .test_window import StubWorker

    monkeypatch.setenv("METRIDECK_INSTRUMENTS", str(tmp_path / "instruments.json"))
    from metrideck.instruments.registry import instruments_path
    instruments_path().write_text(json.dumps({"format": 1, "instruments": [
        {"id": "fluke123", "model": "fluke123", "port": "COM6"}]}), encoding="utf-8")

    cfg = DeskConfig(path=tmp_path / "cfg.json", captures_dir=tmp_path / "caps", reports_dir=tmp_path / "rep")
    win = MainWindow(cfg, StubWorker(), make_fluke_worker=lambda ident: StubFlukeWorker(ident))
    qtbot.addWidget(win)
    win.resize(1280, 800)
    win.show()
    win.tabs.setCurrentWidget(win.meters_page)
    win.meters_page.select("fluke123")
    panel = win.meters_page.panels["fluke123"]
    free = slot(state="closed")
    held = slot(state="open", holder={"name": "notebook", "pid": 99, "kind": "client"}, since=1_700_000_000.0)

    panel.set_status(free, ME)
    QApplication.processEvents()
    plot_free = panel.view.geometry()
    bar_free = panel.status_row.geometry()

    panel.set_status(held, ME)
    QApplication.processEvents()
    assert "In use by notebook" in panel.status_label.text() and "since" in panel.status_label.text()
    assert panel.view.geometry() == plot_free
    assert panel.status_row.geometry() == bar_free

    panel.set_status(free, ME)
    QApplication.processEvents()
    assert panel.view.geometry() == plot_free
    assert panel.status_row.geometry() == bar_free


# ---- the status row, the read-at header, and no duplicate Free -----------------------------------------

def test_fluke_busy_shows_capturing(qtbot, library):
    panel, worker = build(qtbot, library)
    worker.answer_captures = False                      # a capture the meter has not answered yet
    panel.capture("A+B")
    panel._on_busy(True)
    assert panel.status_row.label.text() == "Capturing…"
    assert panel.status_row.progress.maximum() == 0    # indeterminate while the meter works


def test_fluke_busy_other_work_says_working(qtbot, library):
    panel, _ = build(qtbot, library)
    panel._on_busy(True)
    assert panel.status_row.label.text() == "Working…"
    panel._on_busy(False)
    assert panel.status_row.label.text() == ""


def test_fluke_saving_says_saving(qtbot, library):
    from .conftest import make_capture
    panel, _ = build(qtbot, library)
    panel._on_captured(make_capture(channels=(1, 2)), {"Instrument": "Fluke 123"}, 7)
    assert panel.saves_pending()
    assert panel.status_row.label.text() == "Saving capture…"
    qtbot.waitUntil(lambda: not panel.saves_pending(), timeout=10000)


def test_failure_in_status_row(qtbot, library):
    panel, _ = build(qtbot, library)
    panel._on_failed("meter refused")
    assert "meter refused" in panel.status_row.label.text()
    assert not panel.status_row.progress.isVisible()


def test_status_row_sits_under_the_name_row(qtbot, library):
    panel, _ = build(qtbot, library)
    assert panel.status_row.parentWidget() is panel.meta.parentWidget()
    assert panel.status_row.height() == panel.status_row.minimumHeight() == 44


def test_read_at_label_before_and_after_a_read(qtbot, library):
    panel, _ = build(qtbot, library)
    assert panel.read_at_label.text() == "Not read yet"
    panel._on_settings({"A": "on"})
    assert panel.read_at_label.text().startswith("Read from the meter at ")


def test_read_at_label_wraps_and_does_not_drive_width(qtbot, library):
    from PySide6.QtWidgets import QSizePolicy
    panel, _ = build(qtbot, library)
    assert panel.read_at_label.wordWrap()
    assert panel.read_at_label.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored


def test_free_not_repeated_in_panel(qtbot, library):
    panel, _ = build(qtbot, library)
    panel.set_status(slot(state="closed"), ME)
    assert panel.status_label.isHidden()               # green "Free" lives in the status bar only
    assert not panel.status_label.sizePolicy().retainSizeWhenHidden()     # and takes no room hidden


def test_in_use_still_shown(qtbot, library):
    panel, _ = build(qtbot, library)
    panel.set_status(slot(state="open", holder={"name": "notebook", "pid": 99, "kind": "client"},
                          since=1_700_000_000.0), ME)
    assert not panel.status_label.isHidden()
    assert "In use by notebook" in panel.status_label.text()


def test_override_done_clears_an_idle_failure_from_the_status_row(qtbot, library):
    panel, worker = build(qtbot, library)
    panel._on_failed("x")                               # idle: no busy transition, no pending request
    assert panel.status_row.label.text() == "x"
    worker.done.emit("override")                        # the worker's override answer, with no busy change
    assert panel.last_failure is None
    assert panel.status_row.label.text() == ""
    assert panel.status_label.isHidden()


def test_identity_clears_an_idle_failure_from_the_status_row(qtbot, library):
    panel, worker = build(qtbot, library)
    panel._on_failed("x")
    assert panel.status_row.label.text() == "x"
    worker.identity.emit(panel.identity_label.text())   # a meter that answers again clears its failure
    assert panel.last_failure is None
    assert panel.status_row.label.text() == ""


# ---- math: the page keeps its setup, saves it, and rewrites the capture it shows ---------------------------

MUL = {"id": "M1", "expr": {"op": "mul", "args": [{"ch": 1}, {"ch": 2}]}}
SUB = {"id": "M1", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}


def build_math(qtbot, library, tmp_path, config=FLUKE, math=None):
    from metrideck.config import DeskConfig, DeviceMath

    desk = DeskConfig(path=tmp_path / "cfg.json", math=math or {})
    device_math = DeviceMath(desk)
    worker = StubFlukeWorker(config.id)
    panel = FlukePanel(config, library, worker, device_math=device_math)
    qtbot.addWidget(panel)
    return panel, worker, device_math


def edit_math(panel, new):
    """The person's edit through the math bar: the view takes it, then says so."""
    panel.view.set_math(new)
    panel.view.math_changed.emit(new)


def sidecar_math(record) -> list:
    return json.loads(record.sidecar.read_text(encoding="utf-8")).get("math", [])


def capture_and_wait(qtbot, panel, library, count):
    panel.capture_ab_button.click()
    until(qtbot, lambda: len(library.list_captures()) == count and not panel.saves_pending())
    return sorted(library.list_captures(), key=lambda r: r.npz.name)


def test_math_edit_rewrites_shown_capture(qtbot, library, tmp_path):
    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    assert panel.view.math() == [MUL]
    older, = capture_and_wait(qtbot, panel, library, 1)
    assert sidecar_math(older) == [MUL]                       # the setup is saved with the capture
    panel.meta.name_edit.setText("Second")
    first, second = capture_and_wait(qtbot, panel, library, 2)
    shown = second if second.name == "Second" else first
    other = first if shown is second else second
    edit_math(panel, [SUB])
    assert device_math.get(FLUKE.id) == [SUB]
    assert sidecar_math(shown) == [SUB]
    assert sidecar_math(other) == [MUL]                       # an older capture is never touched


def test_math_edit_during_save_waits(qtbot, library, tmp_path, monkeypatch):
    panel, _, device_math = build_math(qtbot, library, tmp_path)
    release = threading.Event()
    real_save = library.save_capture

    def held_save(*args, **kwargs):
        release.wait(10)
        return real_save(*args, **kwargs)

    monkeypatch.setattr(library, "save_capture", held_save)
    try:
        panel.capture_ab_button.click()
        qtbot.waitUntil(lambda: panel.saves_pending(), timeout=10000)
        edit_math(panel, [SUB])
    finally:
        release.set()
    until(qtbot, lambda: not panel.saves_pending())
    record, = library.list_captures()
    assert device_math.get(FLUKE.id) == [SUB]
    assert sidecar_math(record) == [SUB]


def test_math_rewrite_failure_message(qtbot, library, tmp_path, monkeypatch):
    panel, _, device_math = build_math(qtbot, library, tmp_path)
    capture_and_wait(qtbot, panel, library, 1)

    def locked(*args, **kwargs):
        raise OSError("locked")

    monkeypatch.setattr(library, "set_math", locked)
    edit_math(panel, [SUB])
    shown = panel.status_row.label.text()
    assert shown.startswith("Math not saved to ") and shown.endswith("locked")
    assert device_math.get(FLUKE.id) == [SUB]                 # the device setup still changed


def test_math_setup_is_per_device(qtbot, library, tmp_path):
    from metrideck.config import DeskConfig, DeviceMath

    device_math = DeviceMath(DeskConfig(path=tmp_path / "cfg.json"))
    other = InstrumentConfig("fluke123b", "fluke123", "COM7")
    panels = []
    for config in (FLUKE, other):
        panel = FlukePanel(config, library, StubFlukeWorker(config.id), device_math=device_math)
        qtbot.addWidget(panel)
        panels.append(panel)
    edit_math(panels[0], [SUB])
    assert panels[0].view.math() == [SUB] and panels[1].view.math() == []
    assert device_math.get(FLUKE.id) == [SUB] and device_math.get(other.id) == []


def test_removing_a_math_channel_with_stored_analyses_asks_first(qtbot, library, tmp_path):
    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    capture_and_wait(qtbot, panel, library, 1)
    record = panel.math_keeper.record                         # the record the page shows
    library.set_math(record, [MUL], [{"tool": "stats", "channel": "M1", "params": {}, "result": {}}])
    asked = []
    panel.math_keeper.confirm = lambda text: asked.append(text) or False
    edit_math(panel, [])
    assert asked == ["Remove M1? 1 stored analyses on M1 in this capture will be removed too."]
    assert panel.view.math() == [MUL] and device_math.get(FLUKE.id) == [MUL]
    assert sidecar_math(record) == [MUL] and len(record.analyses) == 1
    panel.math_keeper.confirm = lambda text: True
    edit_math(panel, [])
    assert device_math.get(FLUKE.id) == [] and sidecar_math(record) == []
    assert json.loads(record.sidecar.read_text(encoding="utf-8")).get("analyses") == []


def test_no_during_rollover_keeps_new_capture_math(qtbot, library, tmp_path):
    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    record, = capture_and_wait(qtbot, panel, library, 1)
    library.set_math(record, [MUL], [{"tool": "stats", "channel": "M1", "params": {}, "result": {}}])
    asked = []

    def rollover(text):
        asked.append(text)
        # a new capture rolls over while the removal prompt is open: the page shows it, with its own math
        panel.math_keeper.show(make_capture())
        panel.view.set_math([SUB])
        return False                                     # the person answers No

    panel.math_keeper.confirm = rollover
    edit_math(panel, [])
    assert len(asked) == 1
    assert panel.view.math() == [SUB]                    # the new capture's math stays: No was not its answer
    assert device_math.get(FLUKE.id) == [MUL]            # No removes nothing from the setup
    assert sidecar_math(record) == [MUL]


def test_yes_during_rollover_removes_only_from_the_original_capture(qtbot, library, tmp_path):
    from metrideck.records.library import reload

    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    first, = capture_and_wait(qtbot, panel, library, 1)
    library.set_math(first, [MUL], [{"tool": "stats", "channel": "M1", "params": {}, "result": {}}])
    second = library.save_capture(make_capture(freq=2000), name="Second", settings={}, math=[SUB])
    library.set_math(second, [SUB], [{"tool": "stats", "channel": 1, "params": {}, "result": {}}])
    asked = []

    def rollover(text):
        asked.append(text)
        # the second capture's save completes while the prompt is open: the page shows it, with its own math
        panel.math_keeper.show(second.load_capture(), second)
        panel.view.set_math([SUB])
        return True                                      # the person answers Yes

    panel.math_keeper.confirm = rollover
    edit_math(panel, [])
    assert len(asked) == 1
    assert panel.view.math() == [SUB]                    # the newly shown capture keeps its view and math
    assert sidecar_math(second) == [SUB]                 # ...its math...
    assert [(e["tool"], e["channel"]) for e in reload(second).analyses] == [("stats", 1)]
    assert sidecar_math(first) == [MUL]                  # the stale Yes removed nothing from anywhere
    assert len(reload(first).analyses) == 1
    assert device_math.get(FLUKE.id) == [MUL]


def test_math_edit_while_a_second_capture_saves_rewrites_the_shown_one_and_the_new_one_follows_the_setup(qtbot, library, tmp_path, monkeypatch):
    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    first, = capture_and_wait(qtbot, panel, library, 1)
    release = threading.Event()
    real_save = library.save_capture
    monkeypatch.setattr(library, "save_capture", lambda *a, **k: (release.wait(10), real_save(*a, **k))[1])
    panel.meta.name_edit.setText("Second")
    try:
        panel.capture_ab_button.click()
        qtbot.waitUntil(lambda: panel.saves_pending(), timeout=10000)
        edit_math(panel, [SUB])                 # the plot still shows the first capture
    finally:
        release.set()
    until(qtbot, lambda: not panel.saves_pending())
    by_name = {r.name: r for r in library.list_captures()}
    assert sidecar_math(by_name[first.name]) == [SUB]
    # the new capture is shown with the device's setup, and its file says so (the setup is the page's truth)
    assert sidecar_math(by_name["Second"]) == [SUB]
    assert panel.view.math() == [SUB]
    assert device_math.get(FLUKE.id) == [SUB]


def test_math_rewrite_keeps_an_analysis_added_since_the_page_read_its_record(qtbot, library, tmp_path):
    from metrideck.records.library import reload

    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    capture_and_wait(qtbot, panel, library, 1)
    other = reload(panel.math_keeper.record)                  # another tool's own instance of the record
    entry = {"tool": "stats", "channel": 1, "params": {}, "result": {}}
    library.add_analysis(other, entry)
    assert panel.math_keeper.record.analyses == []            # the page's copy never heard of it
    edit_math(panel, [SUB])
    assert reload(panel.math_keeper.record).analyses == [entry]
    assert sidecar_math(panel.math_keeper.record) == [SUB]
    # and the removal question counts what the sidecar holds now, not what the page remembers
    library.add_analysis(other, {"tool": "stats", "channel": "M1", "params": {}, "result": {}})
    asked = []
    panel.math_keeper.confirm = lambda text: asked.append(text) or False
    edit_math(panel, [])
    assert asked == ["Remove M1? 1 stored analyses on M1 in this capture will be removed too."]


# ---- final review C1: the page's rewrite must not replace math it never saw -----------------------------------------

M2_DEF = {"id": "M2", "expr": {"op": "sub", "args": [{"ch": 1}, {"ch": 2}]}}


def test_page_edit_is_refused_when_analyse_added_math(qtbot, library, tmp_path):
    """Final review C1: with M1 on the page, Analyse adds M2 and stores an analysis on it. The
    page's edit of M1 is refused by the compare-and-swap - it never replaces the whole list with
    the page's setup and drops M2 and its stored analysis."""
    from metrideck.records.library import reload

    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    record, = capture_and_wait(qtbot, panel, library, 1)
    other = reload(record)                                     # Analyse's own instance of the record
    library.set_math(other, [MUL, M2_DEF], expected_math=[MUL])    # Analyse adds M2
    library.add_analysis(other, {"tool": "stats", "channel": "M2", "params": {}, "result": {}})
    edit_math(panel, [SUB])                                    # the page edits M1: mul -> sub
    assert sidecar_math(record) == [MUL, M2_DEF]               # the rewrite was refused: Analyse's math stands
    assert [e["channel"] for e in reload(record).analyses] == ["M2"]
    assert device_math.get(FLUKE.id) == [SUB]                  # the device's setup still changed
    said = panel.status_row.label.text()
    assert said.startswith("Math not saved to ") and "changed in Analyse" in said


def test_a_delayed_save_callback_is_refused_when_analyse_changed_the_disk(qtbot, library, tmp_path, monkeypatch):
    """Final review C1, the delayed path: an edit made while the capture's save is in flight is
    carried by the save's callback. When Analyse changes the disk before the callback lands, the
    rewrite it carries is refused - it never replaces the whole list."""
    import time

    from metrideck.records.library import reload

    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    release = threading.Event()
    real_save = library.save_capture

    def held_save(*args, **kwargs):
        release.wait(10)
        return real_save(*args, **kwargs)

    monkeypatch.setattr(library, "save_capture", held_save)
    panel.capture_ab_button.click()
    qtbot.waitUntil(lambda: panel.saves_pending(), timeout=10000)
    edit_math(panel, [SUB])                                    # held against the save: no record yet
    release.set()
    deadline = time.monotonic() + 10                           # the write half runs; no events are
    while not library.list_captures() and time.monotonic() < deadline:    # processed, so the save's
        time.sleep(0.01)                                       # report stays queued until after Analyse's edit
    listed, = library.list_captures()
    library.set_math(listed, [MUL, M2_DEF], expected_math=[MUL])    # Analyse changes the disk
    library.add_analysis(listed, {"tool": "stats", "channel": "M2", "params": {}, "result": {}})
    until(qtbot, lambda: not panel.saves_pending())            # the report lands: saved() rewrites [SUB]
    assert sidecar_math(listed) == [MUL, M2_DEF]               # refused: Analyse's math stands
    assert [e["channel"] for e in reload(listed).analyses] == ["M2"]
    said = panel.status_row.label.text()
    assert said.startswith("Math not saved to ") and "changed in Analyse" in said


def test_two_page_edits_in_a_row_both_land(qtbot, library, tmp_path):
    """R-A1: `set_math` copies the written math back into the record, so the keeper's baseline
    advances with every write: two page edits in a row (no other writer) both land."""
    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    record, = capture_and_wait(qtbot, panel, library, 1)
    add = {"id": "M3", "expr": {"op": "add", "args": [{"ch": 1}, {"ch": 2}]}}
    edit_math(panel, [SUB])
    assert sidecar_math(record) == [SUB]
    edit_math(panel, [SUB, add])
    assert sidecar_math(record) == [SUB, add]
    assert device_math.get(FLUKE.id) == [SUB, add]


def test_after_a_refusal_the_page_stops_rewriting_until_it_shows_another_capture(qtbot, library, tmp_path, monkeypatch):
    """R-A2 + re-review round 2: on MathChangedError the keeper marks the capture: a further page
    edit still updates the device's setup but leaves the record alone - no second `set_math` call
    at all, not a refused retry (the disk math stays divergent, so a retry would look the same
    from the disk alone). `show()` of another capture clears the mark, and the new capture's math
    is written again."""
    from metrideck.records.library import reload

    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    record, = capture_and_wait(qtbot, panel, library, 1)
    other = reload(record)                                     # Analyse's own instance of the record
    library.set_math(other, [MUL, M2_DEF], expected_math=[MUL])    # Analyse adds M2
    calls = []
    real_set_math = library.set_math

    def counting(rec, math, **kw):
        calls.append(list(math))
        return real_set_math(rec, math, **kw)

    monkeypatch.setattr(library, "set_math", counting)
    edit_math(panel, [SUB])                                    # refused: the disk's math changed in Analyse
    assert calls == [[SUB]]                                    # the refused write was the only call
    assert sidecar_math(record) == [MUL, M2_DEF]
    edit_math(panel, [SUB, M2_DEF])                            # a further edit: the record is left alone...
    assert calls == [[SUB]]                                    # ...and no second call is made at all
    assert sidecar_math(record) == [MUL, M2_DEF]               # ...but the device's setup still updates
    assert device_math.get(FLUKE.id) == [SUB, M2_DEF]
    second = library.save_capture(make_capture(freq=2000), name="Second", settings={})
    panel.math_keeper.show(second.load_capture(), second)      # another capture on show: the mark is gone
    edit_math(panel, [SUB])
    assert calls == [[SUB], [SUB]]                             # the mark is cleared: written again
    assert sidecar_math(second) == [SUB]
    assert device_math.get(FLUKE.id) == [SUB]


def test_a_save_whose_metadata_write_failed_is_not_a_false_conflict(qtbot, library, tmp_path, monkeypatch):
    """Re-review round 2 (R-A7): a Capture-all save whose metadata write warned keeps a record
    whose math was never written. The next page edit compares against what the disk holds ([] - no
    sidecar), not against that unwritten math: the edit lands, and the keeper is not marked."""
    from metrideck.records import library as library_mod

    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    cap = make_capture()
    real_write = library_mod._write_sidecar

    def warn_on_group(rec):
        if rec.group is not None:
            raise OSError("metadata write failed")
        return real_write(rec)

    monkeypatch.setattr(library_mod, "_write_sidecar", warn_on_group)
    warned = library.save_capture(cap, name="warned", settings={}, math=[MUL],
                                  group={"id": "0123456789abcdef", "started": "2026-12-11T09:30:00"})
    monkeypatch.setattr(library_mod, "_write_sidecar", real_write)
    assert warned.warning is not None and not warned.sidecar.exists()

    task = object()
    panel.math_keeper.begin(task, cap)                         # the save's report: the keeper holds it
    panel.math_keeper.saved(task, warned, cap, True)
    edit_math(panel, [SUB])                                    # the next page edit
    assert warned.sidecar.exists() and sidecar_math(warned) == [SUB]   # RED: a false conflict, nothing written
    assert panel.math_keeper._conflicted is None
    assert "Math not saved" not in panel.status_row.label.text()
    assert device_math.get(FLUKE.id) == [SUB]


def test_the_page_keeps_its_own_baseline_when_the_shared_record_moves(qtbot, library, tmp_path, monkeypatch):
    """Re-review round 3 (R-A9): the keeper's baseline is its own deep copy, taken when the page
    shows the record - not the record's math, which any other holder of the record object can
    advance in place. A warned save's record, mutated by Analyse's write and the disk changed
    behind the page: the page's edit is still refused by the compare-and-swap, and the sidecar
    keeps the math and the analysis stored on it since."""
    from metrideck.records import library as library_mod
    from metrideck.records.library import reload

    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: []})
    cap = make_capture()
    real_write = library_mod._write_sidecar

    def warn_on_group(rec):
        if rec.group is not None:
            raise OSError("metadata write failed")
        return real_write(rec)

    monkeypatch.setattr(library_mod, "_write_sidecar", warn_on_group)
    warned = library.save_capture(cap, name="warned", settings={}, math=[],
                                  group={"id": "0123456789abcdef", "started": "2026-12-11T09:30:00"})
    monkeypatch.setattr(library_mod, "_write_sidecar", real_write)
    assert warned.warning is not None and not warned.sidecar.exists()

    task = object()
    panel.math_keeper.begin(task, cap)
    panel.math_keeper.saved(task, warned, cap, True)       # the page shows the record: the baseline is [] (no sidecar)

    # another holder of the record: Analyse writes M2 to the disk and advances the record's math
    # in place - what `Library.set_math` does to the record it writes through (library.py:591).
    library.set_math(warned, [M2_DEF], expected_math=[])
    library.add_analysis(warned, {"tool": "stats", "channel": "M2", "params": {}, "result": {}})
    assert warned.math == [M2_DEF]                         # the record object moved under the page...

    edit_math(panel, [MUL])                                # ...the page adds M1: refused by the keeper's own baseline
    assert sidecar_math(warned) == [M2_DEF]                # the sidecar keeps M2...
    assert [e["channel"] for e in reload(warned).analyses] == ["M2"]   # ...and its analysis
    assert panel.math_keeper._conflicted is warned
    assert panel.status_row.label.text().startswith("Math not saved to ")
    assert device_math.get(FLUKE.id) == [MUL]              # the device's setup still changed


def test_a_later_write_recovers_the_save_settings_and_the_report_shows_them(qtbot, library, tmp_path, monkeypatch):
    """Re-review round 3 (New Breakage, Important): a Capture-all save whose metadata write warned
    keeps its name, settings and client; a later page edit writes them to the sidecar (R-A10), and
    the Report for the capture shows the save's channel labels - not CH1/CH2 - and its setup."""
    from metrideck.records import library as library_mod, report
    from metrideck.records.library import reload

    openpyxl = pytest.importorskip("openpyxl")
    panel, _, device_math = build_math(qtbot, library, tmp_path, math={FLUKE.id: [MUL]})
    cap = make_capture()
    settings = {"Instrument": "Fluke 123", "Channel 1 label": "A", "Channel 2 label": "B",
                "Serial port": "COM6"}
    real_write = library_mod._write_sidecar

    def warn_on_group(rec):
        if rec.group is not None:
            raise OSError("metadata write failed")
        return real_write(rec)

    monkeypatch.setattr(library_mod, "_write_sidecar", warn_on_group)
    warned = library.save_capture(cap, name="warned run", settings=settings, math=[MUL],
                                  group={"id": "0123456789abcdef", "started": "2026-12-11T09:30:00"})
    monkeypatch.setattr(library_mod, "_write_sidecar", real_write)
    assert warned.warning is not None and not warned.sidecar.exists()

    task = object()
    panel.math_keeper.begin(task, cap)
    panel.math_keeper.saved(task, warned, cap, True)
    edit_math(panel, [SUB])                                # the next page edit writes the sidecar
    assert warned.sidecar.exists() and sidecar_math(warned) == [SUB]
    raw = json.loads(warned.sidecar.read_text(encoding="utf-8"))
    assert raw["name"] == "warned run"                     # RED: the file stem; the settings never written
    assert raw["settings"] == settings
    assert raw["client"] == "MetriDeck"
    assert panel.math_keeper._conflicted is None
    assert "Math not saved" not in panel.status_row.label.text()

    rec = reload(warned)                                   # read back through the Report's own path
    out = report.export_report([rec], name="warned", sections=report.selection({}),
                               reports_dir=tmp_path / "rep", now=datetime(2026, 11, 18, 14, 32))
    wb = openpyxl.load_workbook(next(out.glob("*.xlsx")))
    try:
        txt = "\n".join(str(c.value) for ws in wb for row in ws.iter_rows() for c in row if c.value is not None)
        assert "warned run" in txt                         # the save's name
        assert "Meter setup" in txt                        # the save's settings, not "(no settings...)"
        assert "CH1" not in txt and "CH2" not in txt       # the save's channel labels: A and B
    finally:
        wb.close()


# ---- task 7c: the settings form (brief R7-1/R7-2) ------------------------------------------------------------------

FLUKE199C = InstrumentConfig("fluke199c", "fluke199c", "COM9")

# A decoded 199C setup with AUTO off, the probe/range pairings the driver's `choices` accepts.
SETTINGS_199C = {
    "A": "on", "A coupling": "DC", "A probe": "1:1", "A range": "500 mV/div", "A position": "+0.50 div",
    "B": "on", "B coupling": "DC", "B probe": "10:1", "B range": "2 V/div", "B position": "-1.00 div",
    "Timebase": "1 ms/div", "Trigger position": "+2.00 div", "Trigger source": "A",
    "Trigger level": "+1.00 div", "Trigger slope": "rising", "Trigger mode": "free run",
    "Reading 1": "V rms",
}


def writable_choices(**overrides) -> dict:
    """The 199C's writable choices on `SETTINGS_199C` (with `overrides`), from the driver's own table."""
    from metrideck.instruments.fluke.setup_map_199c import WRITABLE_199C
    from metrideck.instruments.fluke.writable import choices
    current = dict(SETTINGS_199C)
    current.update(overrides)
    return {name: choices(setting, current) for name, setting in WRITABLE_199C.items()}


def queued(choices: dict) -> dict:
    """The dict as it crosses the thread queue (the 7b caveat): keys alphabetical, tuples as lists."""
    return {name: list(vals) for name, vals in sorted(choices.items())}


def build_199c(qtbot, library, blocked: str = "") -> tuple[FlukePanel, StubFlukeWorker]:
    """A 199C panel that has been read: settings, then `writable`, then `write_blocked`, as the worker sends them."""
    worker = StubFlukeWorker(FLUKE199C)
    panel, worker = build(qtbot, library, worker, config=FLUKE199C)
    worker.settings.emit(dict(SETTINGS_199C))
    worker.writable.emit(queued(writable_choices()))
    worker.write_blocked.emit(blocked)
    return panel, worker


# The 123's decoded MANUAL setup (bench 2026-12-11, F5c: `18_manual_2026-12-11.bin`) and its verified
# choices from the driver's own table (Task 8).
SETTINGS_123 = {
    "TrendPlot": "off", "A": "on", "B": "on", "A coupling": "DC", "B coupling": "DC",
    "A probe": "1:1", "B probe": "1:1", "A range": "5 mV/div", "B range": "5 mV/div",
    "A position": "0.00 div", "B position": "-0.99 div",
    "A reading": "duty cycle +", "B reading": "crest factor",
    "Timebase": "5 ms/div", "Trigger source": "A", "Trigger slope": "rising",
    "Trigger mode": "free run", "Trigger level": "-0.06 div",
}


def writable_choices_123(**overrides) -> dict:
    """The 123's writable choices on `SETTINGS_123` (with `overrides`), from the driver's own table."""
    from metrideck.instruments.fluke.setup_map_123 import WRITABLE_123
    from metrideck.instruments.fluke.writable import choices
    current = dict(SETTINGS_123)
    current.update(overrides)
    return {name: choices(setting, current) for name, setting in WRITABLE_123.items()}


def build_123(qtbot, library) -> tuple[FlukePanel, StubFlukeWorker]:
    """A 123 panel that has been read with its verified table (Task 8): settings, then `writable`, then `""`."""
    worker = StubFlukeWorker(FLUKE)
    panel, worker = build(qtbot, library, worker, config=FLUKE)
    worker.settings.emit(dict(SETTINGS_123))
    worker.writable.emit(queued(writable_choices_123()))
    worker.write_blocked.emit("")
    return panel, worker


def pick(combo, text: str) -> None:
    """A user's pick from a combo's list: the index is set and `activated` fires, as a click does."""
    i = combo.findText(text)
    assert i >= 0, (text, [combo.itemText(n) for n in range(combo.count())])
    combo.setCurrentIndex(i)
    combo.activated.emit(i)


def type_step(combo, text: str) -> None:
    """A typed value in a StepCombo, sent as Enter would send it."""
    combo.setText(text)
    combo.editingFinished.emit()


def form_rows(box) -> list:
    """(label, control) per row of a form box's QFormLayout, in order."""
    from PySide6.QtWidgets import QFormLayout
    layout = box.layout()
    assert isinstance(layout, QFormLayout)
    rows = []
    for r in range(layout.rowCount()):
        label_item = layout.itemAt(r, QFormLayout.LabelRole)
        label = label_item.widget().text() if label_item is not None and label_item.widget() is not None else ""
        field_item = layout.itemAt(r, QFormLayout.FieldRole)
        rows.append((label, field_item.widget() if field_item is not None else None))
    return rows


def test_form_shows_one_control_per_writable_setting(qtbot, library):
    """One control per writable setting, in the Hantek page's row order; A's On box is shown but not writable."""
    from PySide6.QtWidgets import QCheckBox
    panel, worker = build_199c(qtbot, library)
    form = panel.settings_form
    assert form is not None and form.isEnabled()
    controls = panel.form_controls
    # A's On box: the one control with no write; Acquisition is the Depth combo above the form, not a form row
    assert set(controls) == (set(writable_choices()) - {"Acquisition"}) | {"A"}
    assert isinstance(controls["A"], QCheckBox) and isinstance(controls["B"], QCheckBox)
    assert not controls["A"].isEnabled() and controls["A"].isChecked()
    assert controls["A"].toolTip() == "Input A is always on"
    assert [box.title() for box in panel.form_boxes] == ["A", "B", "Timebase and trigger"]
    input_rows = [label for label, _ in form_rows(panel.form_boxes[0])]
    assert input_rows == [label for label, _ in form_rows(panel.form_boxes[1])] == \
        ["", "V/div", "Position", "Coupling", "Probe"]
    trigger_rows = [label for label, _ in form_rows(panel.form_boxes[2])]
    assert trigger_rows == ["s/div", "Trigger position", "Source", "Level", "Slope", "Sweep"]
    for name, widget in controls.items():
        assert widget.isEnabled() or name == "A"        # greyed only for A: the meter has been read


def test_pick_sends_one_set_and_shows_readback(qtbot, library):
    """One pick is one `set_settings`; the read-back fills every control and flashes green on the taken value."""
    from metrideck.desk import setup_form as sf
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")
    assert worker.calls == ["set_settings [('B coupling', 'AC')]"]
    assert panel.status_row.label.text() == "Sending the setup to the meter…"
    taken = dict(SETTINGS_199C, **{"B coupling": "AC"})
    worker.settings_written.emit(taken, "C:\\backups\\setup.fluke-setup", 1)
    assert panel.form_controls["B coupling"].currentText() == "AC"
    assert panel.form_controls["B coupling"].styleSheet() == sf._OK_STYLE      # green: the meter took it
    assert panel.status_row.label.text() == ""
    assert panel._settings["B coupling"] == "AC"                        # R7-6: the full mapping keeps it;
    assert panel.setting_values() == {"Reading 1": "V rms"}             # the table shows only what the form
                                                                       # does not show (Reading 1)
    assert panel.form_controls["A coupling"].currentText() == "DC"             # and the rest still reads back


def test_quick_picks_coalesce_into_one_followup(qtbot, library):
    """Picks during a running write merge by name (last wins) and leave exactly one follow-up set."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")             # the write that is running
    pick(panel.form_controls["A coupling"], "AC")             # three picks while it runs...
    pick(panel.form_controls["B coupling"], "DC")             # ...the last of each name wins
    pick(panel.form_controls["A probe"], "10")
    assert len([c for c in worker.calls if c.startswith("set_settings")]) == 1
    taken = dict(SETTINGS_199C, **{"B coupling": "DC", "A coupling": "AC", "A probe": "10:1"})
    worker.settings_written.emit(taken, "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2                                     # exactly one follow-up, holding all three
    assert sets[1] == "set_settings [('A coupling', 'AC'), ('A probe', '10:1'), ('B coupling', 'DC')]"
    assert panel.form_controls["A probe"].currentText() == "10"


def test_failed_write_drops_pending_and_shows_meter_state(qtbot, library):
    """A refused write clears `_pending`, shows the error with the backup path, and re-reads the meter."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")             # the write that is running
    pick(panel.form_controls["A coupling"], "AC")             # a pick merged into `_pending`
    worker.settings_write_failed.emit("B coupling (node 20) did not read back as written "
                                      "(backup: C:\\bk\\s.fluke-setup)", 1, None)   # R7-7: the write's own outcome
    assert "backup: C:\\bk\\s.fluke-setup" in panel.status_row.label.text()
    until(qtbot, lambda: "refresh" in worker.calls)           # a fresh read of the meter is asked for
    worker.settings.emit(dict(SETTINGS_199C))                 # the meter's own state answers
    assert panel.form_controls["A coupling"].currentText() == "DC"     # the pending pick is gone, not shown
    pick(panel.form_controls["A coupling"], "AC")             # and the next pick starts a fresh write
    assert worker.calls[-1] == "set_settings [('A coupling', 'AC')]"


def test_pick_while_recording_shows_paused(qtbot, library):
    """While a 199C records, the settings wait: the form is greyed with the existing SETTINGS_PAUSED wording."""
    from metrideck.desk.fluke_worker import SETTINGS_PAUSED
    panel, worker = build_199c(qtbot, library)
    worker.settings_paused.emit(SETTINGS_PAUSED)
    assert panel.settings_paused_label.text() == SETTINGS_PAUSED
    assert not panel.settings_paused_label.isHidden()
    assert not panel.form_controls["B coupling"].isEnabled()
    assert not panel.form_controls["Timebase"].isEnabled()
    worker.settings.emit(dict(SETTINGS_199C))                 # the recording ended: the settings came back
    assert panel.settings_paused_label.isHidden()
    assert panel.form_controls["B coupling"].isEnabled()


def test_range_choices_rescale_after_probe_change(qtbot, library):
    """Changing the probe rescales the V/div steps the same way the Hantek page's do (spec, Probe and V/div)."""
    panel, worker = build_199c(qtbot, library)
    vdiv = panel.form_controls["A range"]
    assert vdiv.itemText(0) == "2 mV"
    pick(panel.form_controls["A probe"], "10")
    taken = dict(SETTINGS_199C, **{"A probe": "10:1", "A range": "5 V/div"})
    worker.settings_written.emit(taken, "backup", 1)
    worker.writable.emit(queued(writable_choices(**{"A probe": "10:1", "A range": "5 V/div"})))
    assert vdiv.itemText(0) == "20 mV"                        # the 1:1 steps times the new probe factor
    assert vdiv.currentText() == "5 V"                        # and the read-back range shows at the new probe


def test_123_panel_keeps_read_only_table(qtbot, library):
    """A 123 with no writable choices (an empty table) keeps the read-only table and grows no form."""
    panel, worker = build(qtbot, library)
    worker.settings.emit({"Input": "A DC coupled", "Timebase": "1 ms/div"})
    worker.writable.emit({})
    worker.write_blocked.emit("")
    assert panel.settings_form is None
    assert panel.setting_values() == {"Input": "A DC coupled", "Timebase": "1 ms/div"}


def test_the_123_sweep_offers_its_verified_modes(qtbot, library):
    """I2: the Sweep control takes its choices from the model's writable table: the 123 offers free run,
    on trigger and single shot in the Hantek's words, and shows a "single shot" read-back as "single"."""
    panel, worker = build_123(qtbot, library)
    sweep = panel.form_controls["Trigger mode"]
    assert [sweep.itemText(i) for i in range(sweep.count())] == ["auto", "normal", "single"]
    assert "single shot" in sweep.toolTip() and "free run" in sweep.toolTip()
    pick(sweep, "single")
    assert worker.calls[-1] == "set_settings [('Trigger mode', 'single shot')]"
    worker.settings_written.emit(dict(SETTINGS_123, **{"Trigger mode": "single shot"}), "backup", 1)
    assert sweep.currentText() == "single"


def test_a_listed_half_division_pick_goes_exactly(qtbot, library):
    """I3 + finding 3: a pick from the step list is sent as the table lists it - never snapped to the
    0.04 grid on the way; a free-typed off-grid value still snaps. The Level pick converts with the
    source's effective V/div and the 123's screen-centre reference: with A at +0.50 div, a 2.5 mV pick
    (half a division above the trace zero) is +1.00 div from screen centre."""
    panel, worker = build_123(qtbot, library)
    position = panel.form_controls["A position"]
    pick(position, "0.5 div")
    assert worker.calls[-1] == "set_settings [('A position', '+0.50 div')]"
    worker.settings_written.emit(dict(SETTINGS_123, **{"A position": "+0.50 div"}), "backup", 1)
    # the Level row: at A's 5 mV/div a half division is 2.5 mV, and with A's zero at +0.50 div the
    # screen-centre divisions are 0.5 + 0.5 = +1.00
    level = panel.form_controls["Trigger level"]
    pick(level, "2.5 mV")
    assert worker.calls[-1] == "set_settings [('Trigger level', '+1.00 div')]"
    worker.settings_written.emit(dict(SETTINGS_123, **{"Trigger level": "+1.00 div"}), "backup", 2)
    # a typed off-grid value still snaps to the grid, as the driver's grid rule does
    type_step(position, "0.51 div")
    assert worker.calls[-1] == "set_settings [('A position', '+0.52 div')]"


def test_bench_lane_has_no_form(qtbot):
    """Bench lanes stay read-only: a lane shows the summary text and holds no settings form of its own."""
    from PySide6.QtWidgets import QCheckBox, QComboBox, QGroupBox, QLineEdit
    from metrideck.desk.bench_view import Lane
    lane = Lane("fluke199c", "Fluke 199C on COM9", True)
    qtbot.addWidget(lane)
    assert not hasattr(lane, "settings_form")
    assert lane.findChildren(QGroupBox) == []
    assert lane.findChildren(QComboBox) == []
    assert lane.findChildren(QCheckBox) == []
    assert lane.findChildren(QLineEdit) == []


def test_form_matches_hantek_layout(qtbot, library, tmp_path):
    """The Fluke form is the Hantek setup panel's structure: same boxes, same QFormLayouts, same rows and
    widget classes - minus the Hantek's own-only rows (Offset, Trigger mode, Other trigger modes, Generator)
    and plus the Fluke's own (Trigger position)."""
    from PySide6.QtWidgets import QFormLayout, QGroupBox, QLineEdit
    from metrideck.desk.capture_tab import CaptureTab
    from metrideck.desk.setup_form import NoWheelCombo, StepCombo
    # the two rows where the pages differ on purpose: the Fluke's Position and Level are step fields
    # (R7-1: grid-snapped divisions, Level in volts over the driver's steps), the Hantek's are plain fields
    DIFFERS = {("Offset", "Position"): (QLineEdit, StepCombo), ("Level", "Level"): (QLineEdit, StepCombo)}

    class StubScopeWorker(QObject):
        """The few signals and slots `CaptureTab` connects to, answered with nothing."""
        settings_read = Signal(dict)
        progress = Signal(int, int)
        captured = Signal(object, dict, object)
        capture_finished = Signal(bool, str)
        failed = Signal(str)
        settings_failed = Signal(str)
        live_state = Signal(object)

        @Slot(object)
        def apply_settings(self, panel):
            pass

        @Slot(bool)
        def set_live(self, on):
            pass

    hantek = CaptureTab(StubScopeWorker(), Library(tmp_path / "library"),
                        lambda _w: None, lambda _w: None)
    qtbot.addWidget(hantek)
    panel, _ = build_199c(qtbot, library)

    hantek_boxes = hantek.settings_box.findChildren(QGroupBox)
    assert [b.title() for b in hantek_boxes][:3] == ["CH1", "CH2", "Timebase and trigger"]
    assert [b.title() for b in panel.form_boxes] == ["A", "B", "Timebase and trigger"]
    for hbox, fbox in zip(hantek_boxes[:3], panel.form_boxes):
        assert isinstance(hbox.layout(), QFormLayout) and isinstance(fbox.layout(), QFormLayout)

    def rows(box):
        return [(label, w) for label, w in form_rows(box) if label]

    def kind(w):
        """The widget family a row's control belongs to, for the class comparison."""
        if isinstance(w, StepCombo):
            return StepCombo
        if isinstance(w, NoWheelCombo):
            return NoWheelCombo
        return type(w)

    # the channel boxes: the Hantek's Offset row stands in the Fluke's Position row's place (Offset ↔ Position)
    for hbox, fbox in zip(hantek_boxes[:2], panel.form_boxes[:2]):
        h_rows, f_rows = rows(hbox), rows(fbox)
        assert [("Position" if label == "Offset" else label) for label, _ in h_rows] == \
            [label for label, _ in f_rows]
        for (h_label, h_w), (f_label, f_w) in zip(h_rows, f_rows):
            expected = DIFFERS.get((h_label, f_label))
            if expected is not None:
                assert isinstance(h_w, expected[0]) and isinstance(f_w, expected[1]), (h_label, h_w, f_w)
            else:
                assert kind(h_w) is kind(f_w), (h_label, h_w, f_w)
    # the trigger box: same rows and widget kinds, the Fluke's own Trigger position added
    h_rows = [(label, w) for label, w in rows(hantek_boxes[2]) if label != "Trigger mode"]
    f_rows = rows(panel.form_boxes[2])
    assert [label for label, _ in f_rows] == ["s/div", "Trigger position", "Source", "Level", "Slope", "Sweep"]
    assert [label for label, _ in h_rows] == ["s/div", "Source", "Level", "Slope", "Sweep"]
    by_label_h = dict(h_rows)
    by_label_f = dict(f_rows)
    for label in ("s/div", "Source", "Level", "Slope", "Sweep"):
        h_w, f_w = by_label_h[label], by_label_f[label]
        expected = DIFFERS.get((label, label))
        if expected is not None:
            assert isinstance(h_w, expected[0]) and isinstance(f_w, expected[1]), label
        else:
            assert kind(h_w) is kind(f_w), label
    # the Generator box is the Hantek's own: the Fluke form has no fourth box
    assert len(panel.form_boxes) == 3


def test_choices_use_hantek_words(qtbot, library):
    """The form's words are the Hantek page's: DC/AC, probe '1'..'1000', rise/fall, auto/normal, A/B/Ext -
    never the meter's own ('rising', 'free run', '10:1'), which the tooltips name instead."""
    panel, worker = build_199c(qtbot, library)
    controls = panel.form_controls
    assert [controls["A coupling"].itemText(i) for i in range(controls["A coupling"].count())] == ["DC", "AC"]
    assert [controls["A probe"].itemText(i) for i in range(controls["A probe"].count())] == \
        ["1", "10", "20", "100", "200", "1000"]
    assert [controls["Trigger slope"].itemText(i) for i in range(controls["Trigger slope"].count())] == \
        ["rise", "fall"]
    assert [controls["Trigger mode"].itemText(i) for i in range(controls["Trigger mode"].count())] == \
        ["auto", "normal"]
    assert [controls["Trigger source"].itemText(i) for i in range(controls["Trigger source"].count())] == \
        ["A", "B", "Ext"]
    # the meter's own words are named in the tooltips, and "single" is not offered (R4-7)
    assert "free run" in controls["Trigger mode"].toolTip() and "on trigger" in controls["Trigger mode"].toolTip()
    assert "single" not in controls["Trigger mode"].toolTip().lower()
    assert "rising" in controls["Trigger slope"].toolTip() and "falling" in controls["Trigger slope"].toolTip()
    # and the words convert on the wire: a pick sends the driver's canonical text
    pick(controls["Trigger slope"], "rise")
    assert worker.calls[-1] == "set_settings [('Trigger slope', 'rising')]"
    worker.settings_written.emit(dict(SETTINGS_199C), "backup", 1)
    pick(controls["Trigger mode"], "auto")
    assert worker.calls[-1] == "set_settings [('Trigger mode', 'free run')]"
    worker.settings_written.emit(dict(SETTINGS_199C), "backup", 2)
    pick(controls["A probe"], "10")
    assert worker.calls[-1] == "set_settings [('A probe', '10:1')]"


def test_readback_flashes_like_hantek(qtbot, library):
    """Green on the value taken, amber on a value the meter chose - the Hantek's styles and timings."""
    from metrideck.desk import setup_form as sf
    panel, worker = build_199c(qtbot, library)
    position = panel.form_controls["A position"]
    pick(position, "1 div")
    assert worker.calls[-1] == "set_settings [('A position', '+1.00 div')]"
    worker.settings_written.emit(dict(SETTINGS_199C, **{"A position": "+1.00 div"}), "backup", 1)
    assert position.lineEdit().styleSheet() == sf._OK_STYLE          # green: taken
    assert position.currentText() == "1 div"
    pick(position, "1.5 div")
    worker.settings_written.emit(dict(SETTINGS_199C, **{"A position": "+2.00 div"}), "backup", 2)
    assert position.lineEdit().styleSheet() == sf._DIFF_STYLE        # amber: the meter chose another
    assert "1.5" in position.toolTip() and position.currentText() == "2 div"   # I1: divisions carry their unit


# ---- fix round 1, Part P: I1 units and sizes, I2 a usable form during a write, I3 dependent choices,
# ---- I5 validated typed input, I7 the table below the form (R7-5, R7-6, R7-7) -------------------------------

def test_a_read_back_shows_its_unit_and_never_a_bare_number(qtbot, library):
    """I1: the read-back is shown in the form's own words - Level in volts with its unit ('500 mV'), the
    division fields with 'div' - and a value that is not on the step list gets the same words, never a bare
    `str(value)`."""
    from metrideck.desk import setup_form as sf
    panel, worker = build_199c(qtbot, library)
    level = panel.form_controls["Trigger level"]
    position = panel.form_controls["A position"]
    trigger_position = panel.form_controls["Trigger position"]
    assert level.currentText() == "500 mV"                    # +1.00 div at A's 500 mV/div
    assert position.currentText() == "0.5 div"
    assert trigger_position.currentText() == "2 div"
    # a read-back off the step list: the same engineering words, not '0.05'
    worker.settings.emit(dict(SETTINGS_199C, **{"Trigger level": "+0.10 div"}))
    assert level.currentText() == "50 mV"
    worker.settings.emit(dict(SETTINGS_199C, **{"A position": "+1.24 div"}))
    assert position.currentText() == "1.24 div"
    # and the listed steps are formatted the same way, through the shared helper
    vdiv = panel.form_controls["A range"]
    assert vdiv.itemText(0) == "2 mV" == sf.show(0.002, "V")


def test_the_two_forms_size_their_fields_alike(qtbot, library, tmp_path):
    """I1: in real windows of the same size with no forced widget widths, the two pages' production setup
    columns and fields are the same width."""
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import QSplitter
    from metrideck.desk import setup_form as sf
    from metrideck.desk.capture_tab import CaptureTab
    app = QApplication.instance()
    prev_font = app.font()
    changed_font = False
    if not QFontDatabase.families():
        fonts = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "Fonts"
        if (fonts / "segoeui.ttf").is_file() and QFontDatabase.addApplicationFont(str(fonts / "segoeui.ttf")) >= 0:
            app.setFont(QFont("Segoe UI", 9))
            changed_font = True
    try:
        hantek = CaptureTab(_HantekStub(), Library(tmp_path / "library"), lambda _w: None, lambda _w: None)
        qtbot.addWidget(hantek)
        panel, _ = build_199c(qtbot, library)
        hantek.resize(1280, 900)
        panel.resize(1280, 900)
        hantek.show()
        panel.show()
        qtbot.waitExposed(hantek)
        qtbot.waitExposed(panel)
        for _ in range(10):
            QApplication.processEvents()

        hantek_splitter = hantek.findChild(QSplitter)
        assert hantek_splitter is not None
        assert hantek_splitter.sizes()[1] == panel.splitter.sizes()[1] == sf.SETUP_COLUMN_W
        assert hantek.settings_box.width() == panel.settings_form.width()
        assert hantek.vdiv_edits[1].width() == panel.form_controls["A range"].width()
    finally:
        if changed_font:
            app.setFont(prev_font)


class _HantekStub(QObject):
    """The few signals and slots `CaptureTab` connects to, answered with nothing."""
    settings_read = Signal(dict)
    progress = Signal(int, int)
    captured = Signal(object, dict, object)
    capture_finished = Signal(bool, str)
    failed = Signal(str)
    settings_failed = Signal(str)
    live_state = Signal(object)

    @Slot(object)
    def apply_settings(self, panel):
        pass

    @Slot(bool)
    def set_live(self, on):
        pass


def test_a_write_keeps_the_form_usable_and_holds_the_other_actions(qtbot, library, tmp_path):
    """I2/R7-5 through the real worker and the sim with the first write held open: the form stays enabled so
    picks merge, every other action on this meter is held until the write ends, and exactly one follow-up
    write goes out."""
    from metrideck.instruments.fluke import sim199c
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    raw = bytes.fromhex(json.loads(
        (Path(__file__).parent.parent / "fluke" / "fixtures" / "199c" /
         "01_Aprobe00_backup.fluke-setup.json").read_text(encoding="utf-8"))["raw_hex"])
    link = sim199c.fake_link(mode="scope")
    link._port.setup = raw
    meter = FlukeScopeMeter(link)
    worker = FlukeWorker(FLUKE199C, connect=lambda *a, **kw: meter, captures_dir=tmp_path).start()
    panel = FlukePanel(FLUKE199C, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    entered, release = threading.Event(), threading.Event()
    real_program = link.program_setup
    sent = []

    def held(program_raw):
        sent.append(program_raw)
        if len(sent) == 1:
            entered.set()
            assert release.wait(20), "the test never released the held write"
        return real_program(program_raw)

    link.program_setup = held
    try:
        panel.refresh()
        until(qtbot, lambda: panel.settings_form is not None
              and panel.form_controls["B coupling"].isEnabled())
        pick(panel.form_controls["B coupling"], "AC")             # the write that is running
        assert entered.wait(20), "the write never reached the meter"
        until(qtbot, lambda: panel._writing)                      # the worker's own word, not the generic busy
        pick(panel.form_controls["A coupling"], "AC")             # picks made meanwhile queue up ...
        pick(panel.form_controls["A probe"], "10")
        assert len(sent) == 1                                     # ... and nothing else went to the meter
        assert panel.form_controls["B coupling"].isEnabled()      # R7-5: the form stays usable through a write
        assert panel.form_controls["A probe"].isEnabled()
        assert not panel.capture_buttons["A"].isEnabled()         # every other meter action is held
        assert not panel.trend_log_button.isEnabled()
        assert not panel.screenshot_button.isEnabled()
        assert not panel.refresh_button.isEnabled()
        release.set()
        until(qtbot, lambda: len(sent) == 2, timeout=30000)       # exactly one follow-up write, holding both
        until(qtbot, lambda: not panel._writing, timeout=30000)
        assert panel.form_controls["A probe"].currentText() == "10"
        assert panel.form_controls["A coupling"].currentText() == "AC"
    finally:
        release.set()
        worker.shutdown(10.0)


def test_a_failed_write_keeps_its_words_through_the_recovery_read(qtbot, library):
    """R7-7: a failed write is answered on `settings_write_failed`, its words stay in the status row while
    the recovery read repaints the panel, and the next pick or write takes them away."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")
    pick(panel.form_controls["A coupling"], "AC")
    worker.settings_write_failed.emit("A coupling (node 10) did not read back as written "
                                      "(backup: C:\\bk\\s.fluke-setup)", 1, None)
    assert panel.status_row.label.text() == ("A coupling (node 10) did not read back as written "
                                             "(backup: C:\\bk\\s.fluke-setup)")
    until(qtbot, lambda: "refresh" in worker.calls)
    worker.identity.emit(worker.identity_text)                   # the recovery read repaints ...
    worker.settings.emit(dict(SETTINGS_199C))
    assert "backup: C:\\bk\\s.fluke-setup" in panel.status_row.label.text()   # ... and the words stay (R7-7)
    assert panel.form_controls["A coupling"].currentText() == "DC"           # the pending pick is gone
    pick(panel.form_controls["A coupling"], "AC")                            # a new pick takes them away
    assert worker.calls[-1] == "set_settings [('A coupling', 'AC')]"
    from metrideck.desk.fluke_panel import SENDING_SETUP
    assert panel.status_row.label.text() == SENDING_SETUP


def test_a_failed_write_flashes_the_touched_field_amber_on_the_recovery_read(qtbot, library):
    """Finding 6: after a failed write the recovery read shows the meter's own value and flashes the
    field the write touched amber where it differs - the spec's success-path mismatch, on the failure
    path - while the failure's words and backup path stay pinned in the status row."""
    from metrideck.desk import setup_form
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["A coupling"], "AC")               # the write that is running
    worker.settings_values = dict(SETTINGS_199C)                # what the recovery read answers with
    worker.settings_write_failed.emit("A coupling (node 10) did not read back as written "
                                      "(backup: C:\\bk\\s.fluke-setup)", 1, None)
    until(qtbot, lambda: "refresh" in worker.calls)
    worker.settings.emit(dict(SETTINGS_199C))                   # the recovery read: the meter kept DC
    assert panel.form_controls["A coupling"].currentText() == "DC"       # the meter's value, not the pick
    assert "backup: C:\\bk\\s.fluke-setup" in panel.status_row.label.text()   # the words stay (R7-7)
    assert panel.status_row._tone == "red"
    # the touched field flashes amber, and says both values
    assert panel.form_controls["A coupling"].styleSheet() == setup_form._DIFF_STYLE
    assert "you asked for AC" in panel.form_controls["A coupling"].toolTip()


def test_edits_wait_for_a_fresh_snapshot_after_a_failed_write(qtbot, library):
    """Finding 5: after a failed or uncertain write the form is disabled - the meter's state between the
    failure and its recovery read is unknown - and a fresh settings snapshot re-enables it. A recovery
    read that fails keeps the form disabled with the failure's words shown."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["A coupling"], "AC")
    worker.settings_write_failed.emit("write outcome uncertain (the link dropped); "
                                      "backup: C:\\bk\\s.fluke-setup", 1, None)
    assert not panel.form_controls["A coupling"].isEnabled()    # edits gated until the fresh read
    worker.failed.emit("Refresh failed (a read timed out)")     # the recovery read itself fails
    assert not panel.form_controls["A coupling"].isEnabled()    # ... and stays disabled
    assert "write outcome uncertain" in panel.status_row.label.text()   # the failure's words stay shown
    worker.settings.emit(dict(SETTINGS_199C))                   # a fresh snapshot arrives
    assert panel.form_controls["A coupling"].isEnabled()


def test_a_missing_key_blanks_its_field_until_the_value_arrives(qtbot, library):
    """Finding 5: a read-back without a key leaves its field blank ('–', and disabled for a choice
    combo) - never a stale value the meter does not have - until a snapshot carries the value again."""
    from metrideck.desk.fluke_panel import MISSING
    panel, worker = build_199c(qtbot, library)
    assert panel.form_controls["A coupling"].currentText() == "DC"
    worker.settings.emit({k: v for k, v in SETTINGS_199C.items() if k != "A coupling"})
    combo = panel.form_controls["A coupling"]
    assert combo.currentText() == MISSING             # the marker, not the stale "DC"
    assert not combo.isEnabled()
    worker.settings.emit({k: v for k, v in SETTINGS_199C.items() if k != "Timebase"})
    tb = panel.form_controls["Timebase"]
    assert tb.currentText() == MISSING                # the step field shows the en dash
    assert not tb.isEnabled()
    worker.settings.emit(dict(SETTINGS_199C))         # the values arrive again
    assert tb.currentText() != MISSING and tb.isEnabled()
    assert combo.currentText() == "DC" and combo.isEnabled()
    assert combo.findText(MISSING) == -1              # the marker item is gone with the value


def test_123_trigger_position_row_is_disabled_with_a_reason(qtbot, library):
    """Finding 4: the 123's writable table names no Trigger position, so its row stays in the layout but
    is disabled with the reason - through every repaint - while the 199C's row stays usable."""
    panel, worker = build_123(qtbot, library)
    row = panel.form_controls["Trigger position"]
    assert not row.isEnabled()
    assert "not settable from here" in row.toolTip()
    panel._paint_controls()
    assert not row.isEnabled()
    panel_199c, _ = build_199c(qtbot, library)
    assert panel_199c.form_controls["Trigger position"].isEnabled()


def test_123_typed_values_resolve_with_the_models_grid(qtbot, library):
    """Finding 4: Position and Level typed values on the 123 resolve with the model's own grid (-3.96..3.96
    div, 0.04 steps) from the WritableSetting, not a hard-coded +-4: 4 div - and the 20 mV at 5 mV/div that
    is 4 div - clamp to +3.96 div, exactly what the driver would accept, never an off-grid or out-of-range
    value sent for it to refuse."""
    panel, worker = build_123(qtbot, library)
    type_step(panel.form_controls["A position"], "4 div")
    assert worker.calls[-1] == "set_settings [('A position', '+3.96 div')]"
    worker.settings_written.emit(dict(SETTINGS_123, **{"A position": "+3.96 div"}), "backup", 1)
    type_step(panel.form_controls["Trigger level"], "20 mV")     # 4 div at 5 mV/div, source A at 0.00 div
    assert worker.calls[-1] == "set_settings [('Trigger level', '+3.96 div')]"


def test_123_level_converts_from_screen_centre_with_the_batchs_position(qtbot, library):
    """Finding 3: on the 123 the Level's volts are divisions from screen centre with the source channel's
    position in the conversion - div = volts / Vdiv + source_position_div, and back. A typed level
    resolves against the position the same batch carries when a Position change is pending."""
    panel, worker = build_123(qtbot, library)
    pick(panel.form_controls["Trigger source"], "B")               # write 1 in flight
    type_step(panel.form_controls["B position"], "-0.52 div")      # merged pending, on the 0.04 grid
    type_step(panel.form_controls["Trigger level"], "5 mV")        # merged pending: 1.00 div above B's zero
    worker.settings_written.emit(dict(SETTINGS_123, **{"Trigger source": "B", "B position": "-0.52 div"}),
                                 "backup", 1)
    # the batch's own B position (-0.52 div) is in the conversion: 1.00 - 0.52 = +0.48 div
    assert worker.calls[0] == "set_settings [('Trigger source', 'B')]"     # the write that was in flight
    assert worker.calls[-1] == ("set_settings [('B position', '-0.52 div'), "
                                "('Trigger level', '+0.48 div')]")


def test_123_level_dropdown_labels_use_the_screen_centre_rule(qtbot, library):
    """Finding 3: the Level's dropdown labels follow the same rule - the picks' divisions from screen
    centre, in volts at the source's V/div with its position taken out: -3.96 div at 5 mV/div from 0.00 div
    is -19.8 mV, and +3.96 div is +19.8 mV."""
    panel, worker = build_123(qtbot, library)
    level = panel.form_controls["Trigger level"]
    assert level.itemText(0) == "-19.8 mV"
    assert level.itemText(level.count() - 1) == "19.8 mV"


def test_a_probe_change_rescales_the_choices_from_the_readback(qtbot, library):
    """I3: a probe write rebuilds its V/div steps from the read-back before any pending pick goes - no
    manual Refresh, and no `writable` signal injected."""
    panel, worker = build_199c(qtbot, library)
    vdiv = panel.form_controls["A range"]
    assert vdiv.itemText(0) == "2 mV"
    pick(panel.form_controls["A probe"], "10")
    worker.settings_written.emit(dict(SETTINGS_199C, **{"A probe": "10:1", "A range": "5 V/div"}), "backup", 1)
    assert vdiv.itemText(0) == "20 mV"                        # the 1:1 steps times the new probe factor
    assert vdiv.currentText() == "5 V"
    assert "refresh" not in worker.calls                      # and no Refresh was asked for


def test_a_source_or_range_change_rescales_level_and_blanks_it_on_ext(qtbot, library):
    """I3: the Level's volts come from the read-back's own source and range, and the field is blank and
    greyed while the source is Ext - a pick merged meanwhile resolves against the new source."""
    panel, worker = build_199c(qtbot, library)
    level = panel.form_controls["Trigger level"]
    assert level.currentText() == "500 mV"                    # +1.00 div at A's 500 mV/div
    pick(panel.form_controls["Trigger source"], "B")
    worker.settings_written.emit(dict(SETTINGS_199C, **{"Trigger source": "B", "B range": "20 V/div"}),
                                 "backup", 1)
    assert level.currentText() == "20 V"                      # +1.00 div at B's new 20 V/div
    assert level.isEnabled()
    pick(panel.form_controls["Trigger source"], "Ext")
    worker.settings_written.emit(dict(SETTINGS_199C, **{"Trigger source": "Ext"}), "backup", 2)
    assert level.currentText() == ""                          # no source input: nothing to show
    assert not level.isEnabled()
    assert "refresh" not in worker.calls


def test_a_pending_pick_resolves_against_the_readback_it_writes_over(qtbot, library):
    """I3: a pick merged while a probe write ran is sent against the meter's new probe, range and source,
    and the dependent choices are already rebuilt when it goes."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["A probe"], "10")                # the write that is running
    pick(panel.form_controls["A range"], "2 V")               # a pick merged while it runs
    worker.settings_written.emit(dict(SETTINGS_199C, **{"A probe": "10:1", "A range": "20 V/div"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2                                     # exactly one follow-up, and it is the pick
    assert sets[1] == "set_settings [('A range', '2 V/div')]"
    assert panel.form_controls["A range"].itemText(0) == "20 mV"    # rebuilt from the read-back's probe


def test_typed_steps_snap_to_the_nearest_verified_choice(qtbot, library):
    """I5: a V/div or s/div value that is not one of the meter's steps snaps to the nearest one it verifies,
    and goes through `_pick` and the normal write path."""
    panel, worker = build_199c(qtbot, library)
    type_step(panel.form_controls["A range"], "3 mV")         # between 2 mV and 5 mV: the nearer one
    assert worker.calls[-1] == "set_settings [('A range', '2 mV/div')]"
    worker.settings_written.emit(dict(SETTINGS_199C), "backup", 1)
    type_step(panel.form_controls["Timebase"], "7 ns")
    assert worker.calls[-1] == "set_settings [('Timebase', '5 ns/div')]"
    worker.settings_written.emit(dict(SETTINGS_199C), "backup", 2)
    type_step(panel.form_controls["A range"], "1 kV")         # above the last step: the last one
    assert worker.calls[-1] == "set_settings [('A range', '100 V/div')]"


def test_typed_divisions_snap_to_the_grid(qtbot, library):
    """I5: a division field snaps to the meter's 0.04-div grid and is sent as canonical div text."""
    panel, worker = build_199c(qtbot, library)
    type_step(panel.form_controls["A position"], "1.23")
    assert worker.calls[-1] == "set_settings [('A position', '+1.24 div')]"
    worker.settings_written.emit(dict(SETTINGS_199C, **{"A position": "+1.24 div"}), "backup", 1)
    assert panel.form_controls["A position"].currentText() == "1.24 div"
    type_step(panel.form_controls["Trigger position"], "-9.999")
    assert worker.calls[-1] == "set_settings [('Trigger position', '-10.00 div')]"


def test_a_typed_level_converts_with_decimal_arithmetic(qtbot, library):
    """I5: a typed Level in volts converts to divisions exactly, snaps, and is sent as canonical div text."""
    panel, worker = build_199c(qtbot, library)
    type_step(panel.form_controls["Trigger level"], "0.03 V")  # at 500 mV/div: 0.06 div -> the 0.04 grid
    assert worker.calls[-1] == "set_settings [('Trigger level', '+0.08 div')]"
    worker.settings_written.emit(dict(SETTINGS_199C), "backup", 1)
    type_step(panel.form_controls["Trigger level"], "1.25")
    assert worker.calls[-1] == "set_settings [('Trigger level', '+2.52 div')]"   # 2.5 div, on the 0.04 grid


def test_malformed_typed_text_is_refused_in_the_form(qtbot, library):
    """I5/R7-10: text the form cannot use is refused here - a status message, no write, and no raise out of the
    Qt callback. Wrong units, NaN, inf, 'abc', and '1 div' in Level never reach the meter."""
    panel, worker = build_199c(qtbot, library)
    for name, text in (("A range", "abc"), ("A range", "1 s"), ("Timebase", "abc"), ("Timebase", "inf"),
                       ("A position", "abc"), ("A position", "NaN"),
                       ("Trigger level", "1 div"), ("Trigger level", "abc"), ("Trigger level", "inf")):
        type_step(panel.form_controls[name], text)
        assert worker.calls == [], (name, text, worker.calls)   # no write, and no refresh either
        assert panel.status_row.label.text(), (name, text)      # and the reason is in the status row
    assert panel.form_controls["Trigger level"].text() == "inf"  # the field keeps what was typed
    pick(panel.form_controls["B coupling"], "AC")               # a real pick still works afterwards
    assert worker.calls[-1] == "set_settings [('B coupling', 'AC')]"


# ---- fix round 2, Part P2: R7-8 write ids, R7-9 intents resolved at send, R7-10 parser, I4 recovery -------

def _real_199c_panel(qtbot, library, tmp_path):
    """A real FlukePanel on a real FlukeWorker over sim199c with the manual AUTO-off setup."""
    from metrideck.instruments.fluke import sim199c
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
    raw = bytes.fromhex(json.loads(
        (Path(__file__).parent.parent / "fluke" / "fixtures" / "199c" /
         "01_Aprobe00_backup.fluke-setup.json").read_text(encoding="utf-8"))["raw_hex"])
    link = sim199c.fake_link(mode="scope")
    link._port.setup = raw
    meter = FlukeScopeMeter(link)
    worker = FlukeWorker(FLUKE199C, connect=lambda *a, **kw: meter, captures_dir=tmp_path).start()
    panel = FlukePanel(FLUKE199C, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    return panel, worker, link, meter


def test_followup_write_queues_picks_and_gates_actions_until_it_ends(qtbot, library, tmp_path):
    """R7-8 through the real worker and sim: a pick during the follow-up write queues and does not dispatch
    a third write until the second finishes, and meter actions (including bench Capture all) stay gated
    during both the first and the follow-up write."""
    panel, worker, link, _meter = _real_199c_panel(qtbot, library, tmp_path)
    real_program = link.program_setup
    entered = [threading.Event(), threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event(), threading.Event()]
    sent = []

    def held(program_raw):
        idx = len(sent)
        sent.append(program_raw)
        if idx < len(entered):
            entered[idx].set()
            assert release[idx].wait(20), f"the test never released write {idx + 1}"
        return real_program(program_raw)

    link.program_setup = held
    try:
        panel.refresh()
        until(qtbot, lambda: panel.settings_form is not None
              and panel.form_controls["B coupling"].isEnabled())
        pick(panel.form_controls["B coupling"], "AC")             # write 1
        until(qtbot, entered[0].is_set, timeout=20000)
        until(qtbot, lambda: panel._inflight == 1)
        pick(panel.form_controls["A coupling"], "AC")             # queued for write 2 (follow-up)
        # Bench Capture all is refused while write 1 is inflight
        bench_done = []
        panel.bench_capture_done.connect(lambda *a: bench_done.append(a))
        panel.request_bench_capture("b1")
        assert len(bench_done) == 1 and bench_done[0][1] is None

        release[0].set()
        until(qtbot, entered[1].is_set, timeout=20000)            # write 2 (follow-up) is now running
        until(qtbot, lambda: panel._inflight == 2)
        assert not panel.capture_buttons["A"].isEnabled()         # actions stay gated during follow-up
        assert not panel.refresh_button.isEnabled()
        panel.request_bench_capture("b2")                         # bench Capture all still gated
        assert len(bench_done) == 2 and bench_done[1][1] is None

        pick(panel.form_controls["A probe"], "10")                # pick during follow-up queues for write 3
        QApplication.processEvents()
        assert len(sent) == 2                                     # does NOT dispatch a third write yet
        assert panel._inflight == 2

        release[1].set()
        until(qtbot, entered[2].is_set, timeout=20000)            # write 3 runs after write 2 ends
        release[2].set()
        until(qtbot, lambda: panel._inflight is None, timeout=30000)
        assert len(sent) == 3
        assert panel.form_controls["A probe"].currentText() == "10"
        assert panel.capture_buttons["A"].isEnabled()
    finally:
        for ev in release:
            ev.set()
        worker.shutdown(10.0)


def test_stale_and_duplicate_write_outcomes_are_ignored(qtbot, library):
    """R7-8: a stale or duplicate outcome with another write id is ignored."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write id 1 inflight
    pick(panel.form_controls["A coupling"], "AC")                 # pending
    assert panel._inflight == 1
    # Stale/wrong id outcomes are ignored
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 99)
    worker.settings_write_failed.emit("stale failure", 99, None)
    assert panel._inflight == 1
    assert len([c for c in worker.calls if c.startswith("set_settings")]) == 1
    assert panel.status_row.label.text() != "stale failure"
    # Real id 1 completes and dispatches id 2; duplicate id 1 is ignored
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    assert panel._inflight == 2
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    assert panel._inflight == 2
    assert len([c for c in worker.calls if c.startswith("set_settings")]) == 2


def test_aborted_write_drops_pending_and_later_write_never_sends_them(qtbot, library, tmp_path):
    """R7-8 through the real worker and sim: an aborted write drops its pending edits, and a later unrelated
    write never sends them."""
    panel, worker, link, _meter = _real_199c_panel(qtbot, library, tmp_path)
    real_program = link.program_setup
    entered = threading.Event()
    release = threading.Event()
    fail_first = True

    def flaky_program(program_raw):
        nonlocal fail_first
        if fail_first:
            fail_first = False
            entered.set()
            assert release.wait(20)
            raise OSError("aborted write")
        return real_program(program_raw)

    link.program_setup = flaky_program
    try:
        panel.refresh()
        until(qtbot, lambda: panel.settings_form is not None
              and panel.form_controls["B coupling"].isEnabled())
        pick(panel.form_controls["B coupling"], "AC")             # write 1 (will fail/abort)
        until(qtbot, entered.is_set, timeout=20000)
        pick(panel.form_controls["A probe"], "10")                # pending edit during write 1
        release.set()
        until(qtbot, lambda: panel._inflight is None, timeout=30000)
        until(qtbot, lambda: not panel._busy, timeout=30000)      # recovery refresh finished
        # Later unrelated write
        pick(panel.form_controls["A coupling"], "AC")
        until(qtbot, lambda: panel._inflight is None, timeout=30000)
        # Pending 'A probe' = 10 from the aborted write was dropped and never sent
        assert panel.form_controls["A probe"].currentText() == "1"
        assert panel.form_controls["A coupling"].currentText() == "AC"
    finally:
        release.set()
        worker.shutdown(10.0)


def test_pending_level_resolves_against_pending_range_at_dispatch(qtbot, library):
    """R7-9: Level '200 mV' (or '100 mV') picked at 500 mV/div, while a pending range change makes it 1 V/div,
    resolves against the batch's resulting 1 V/div at dispatch."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    pick(panel.form_controls["A range"], "1 V")                   # pending range -> 1 V/div
    type_step(panel.form_controls["Trigger level"], "100 mV")     # picked/typed while A is still 500 mV/div
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2
    # At 1 V/div, 100 mV = 0.10 div -> +0.12 div on the 0.04-div grid (at 500 mV/div it would be +0.20 div)
    assert "('A range', '1 V/div')" in sets[1]
    assert "('Trigger level', '+0.12 div')" in sets[1]


def test_a_pending_level_dropdown_pick_snaps_when_the_new_vdiv_makes_it_no_pick(qtbot, library):
    """Fix round 2: a Level dropdown pick resolved at dispatch against a different (queued) V/div goes
    unchanged only while its converted divisions are still one of the setting's verified picks. The 199C's
    listed 250 mV at 500 mV/div is +0.50 div; with 1 V/div queued it converts to +0.25 div - not a verified
    pick and off the 0.04 grid - so it snaps to +0.24 div and the queued range change is not rejected."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    pick(panel.form_controls["A range"], "1 V")                   # pending range -> 1 V/div
    pick(panel.form_controls["Trigger level"], "250 mV")          # a dropdown pick: +0.50 div at 500 mV/div
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2
    assert "('A range', '1 V/div')" in sets[1]
    assert "('Trigger level', '+0.24 div')" in sets[1]            # snapped, never '+0.25 div'


def test_pending_range_invalid_at_pending_probe_is_dropped_with_message(qtbot, library):
    """R7-9: an A range picked at 1:1 that is invalid at a pending 10:1 is dropped with a message; the rest
    of the batch is sent."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    pick(panel.form_controls["A range"], "2 mV")                  # valid at 1:1, invalid at 10:1
    pick(panel.form_controls["A probe"], "10")                    # pending probe -> 10:1
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2
    assert sets[1] == "set_settings [('A probe', '10:1')]"        # A range dropped; probe still sent
    worker.settings_written.emit(dict(SETTINGS_199C, **{"A probe": "10:1", "A range": "20 mV/div"}), "backup", 2)
    assert "A range" in panel.status_row.label.text()


def test_typed_0_36m_at_2mv_div_gives_plus_0_20_div(qtbot, library):
    """R7-10: 0.36m at 2 mV/div is 0.18 div, halfway between 0.16 and 0.20; Decimal ROUND_HALF_UP gives
    +0.20 div."""
    panel, worker = build_199c(qtbot, library)
    worker.settings.emit(dict(SETTINGS_199C, **{"A range": "2 mV/div"}))
    type_step(panel.form_controls["Trigger level"], "0.36m")
    assert worker.calls[-1] == "set_settings [('Trigger level', '+0.20 div')]"


def test_failed_write_keeps_message_over_working_during_real_recovery_refresh(qtbot, library, tmp_path):
    """I4 through the real worker and sim: a pinned write-failure message takes precedence over the busy
    'Working…' text during the recovery refresh, and stays until the next pick or write."""
    panel, worker, link, meter = _real_199c_panel(qtbot, library, tmp_path)
    real_program = link.program_setup
    real_setup = meter.setup
    refresh_entered = threading.Event()
    refresh_release = threading.Event()
    fail_write = True
    gate_next_setup = False

    def failing_program(program_raw):
        nonlocal fail_write, gate_next_setup
        if fail_write:
            fail_write = False
            gate_next_setup = True
            raise OSError("disk full")
        return real_program(program_raw)

    def gated_setup():
        nonlocal gate_next_setup
        if gate_next_setup:
            gate_next_setup = False
            refresh_entered.set()
            assert refresh_release.wait(20), "test never released recovery refresh"
        return real_setup()

    link.program_setup = failing_program
    meter.setup = gated_setup
    try:
        panel.refresh()
        until(qtbot, lambda: panel.settings_form is not None
              and panel.form_controls["B coupling"].isEnabled())
        pick(panel.form_controls["B coupling"], "AC")
        until(qtbot, refresh_entered.is_set, timeout=20000)
        until(qtbot, lambda: panel._busy, timeout=10000)
        # During the recovery refresh while worker is busy, the failure message beats "Working…"
        assert "disk full" in panel.status_row.label.text()
        assert panel.status_row.label.text() != "Working…"
        refresh_release.set()
        until(qtbot, lambda: not panel._busy, timeout=30000)
        assert "disk full" in panel.status_row.label.text()
        # Next pick clears it
        pick(panel.form_controls["B coupling"], "AC")
        until(qtbot, lambda: panel._inflight is None, timeout=30000)
        assert "disk full" not in panel.status_row.label.text()
    finally:
        refresh_release.set()
        worker.shutdown(10.0)


def test_the_table_shows_only_what_the_form_does_not(qtbot, library):
    """I7/R7-6: on a panel with a form the read-only table lists only the decoded settings the form does not
    show - the 199C's `Reading 1` - while the full decoded mapping stays with the panel for the bench."""
    panel, worker = build_199c(qtbot, library)
    assert panel.setting_values() == {"Reading 1": "V rms"}
    assert set(panel._settings) == set(SETTINGS_199C)           # the full mapping is still here
    assert "Timebase 1 ms/div" in panel.bench_summary()         # and the bench summary reads all of it
    worker.settings.emit(dict(SETTINGS_199C, **{"Reading 1": "V dc"}))
    assert panel.setting_values() == {"Reading 1": "V dc"}


def test_pending_probe_scales_vdiv_for_pending_level_n5(qtbot, library):
    """R7-12 (N5): at 500 mV/div and 1:1, queue A probe 10:1 and Level 1 V behind another write.
    The resulting V/div is 5 V/div, so the write sends '+0.20 div'."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    pick(panel.form_controls["A probe"], "10")                    # pending probe -> 10:1 (500 mV * 10 = 5 V/div)
    type_step(panel.form_controls["Trigger level"], "1 V")        # Level 1 V at resulting 5 V/div -> +0.20 div
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2
    assert "('A probe', '10:1')" in sets[1]
    assert "('Trigger level', '+0.20 div')" in sets[1]


def test_typed_range_snaps_to_pending_probe_choices_n6(qtbot, library):
    """R7-12 (N6): typing 30 mV in A range with 10:1 probe pending snaps to the 10:1 list, giving 20 mV/div."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    pick(panel.form_controls["A probe"], "10")                    # pending probe -> 10:1
    type_step(panel.form_controls["A range"], "30 mV")            # typed (picked=False) -> snaps to 20 mV/div
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2
    assert "('A probe', '10:1')" in sets[1]
    assert "('A range', '20 mV/div')" in sets[1]


def test_extreme_position_is_refused_without_exception(qtbot, library):
    """R7-13 (N7): '1e999999 div' in Position is refused with a status message, no write, no exception."""
    panel, worker = build_199c(qtbot, library)
    before = [c for c in worker.calls if c.startswith("set_settings")]
    type_step(panel.form_controls["A position"], "1e999999 div")
    after = [c for c in worker.calls if c.startswith("set_settings")]
    assert after == before
    assert panel.status_row.label.text() != ""


def test_huge_level_queued_behind_write_is_dropped_at_dispatch(qtbot, library):
    """R7-13 (N7): a huge Level value queued behind a write is dropped with a status message at dispatch,
    and the rest of the batch is still sent."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    pick(panel.form_controls["A coupling"], "AC")
    panel._pick("Trigger level", "1e999999 V", panel.form_controls["Trigger level"], picked=False)
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2
    assert sets[1] == "set_settings [('A coupling', 'AC')]"
    worker.settings_written.emit(dict(SETTINGS_199C, **{"A coupling": "AC"}), "backup", 2)
    assert "Trigger level" in panel.status_row.label.text()


def test_cleared_vdiv_field_is_refused_and_restored(qtbot, library):
    """R7-13: clearing V/div is refused, nothing is sent, the status row says why, and the field shows
    the last read-back value again."""
    panel, worker = build_199c(qtbot, library)
    vdiv = panel.form_controls["A range"]
    assert vdiv.text() == "500 mV"
    before = [c for c in worker.calls if c.startswith("set_settings")]
    type_step(vdiv, "")
    after = [c for c in worker.calls if c.startswith("set_settings")]
    assert after == before
    assert vdiv.text() == "500 mV"
    assert panel.status_row.label.text() != ""


def test_rejected_range_pick_leaves_probe_scaled_baseline_for_level_n5(qtbot, library):
    """I3/N5: start at 500 mV/div, 1:1. Queue A probe 10:1, the A range list choice 2 mV, and Level 1 V.
    The invalid range pick is dropped, A probe and '+0.20 div' are sent, and the status row says why."""
    panel, worker = build_199c(qtbot, library)
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    pick(panel.form_controls["A probe"], "10")                    # pending probe -> 10:1 (500 mV * 10 = 5 V/div)
    pick(panel.form_controls["A range"], "2 mV")                  # list pick invalid at 10:1 -> dropped
    type_step(panel.form_controls["Trigger level"], "1 V")        # Level 1 V at scaled baseline 5 V/div -> +0.20 div
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 2
    assert "('A probe', '10:1')" in sets[1]
    assert "('Trigger level', '+0.20 div')" in sets[1]
    assert "A range" not in sets[1]
    assert "A range" in panel.status_row.label.text()
    worker.settings_written.emit(
        dict(SETTINGS_199C, **{"B coupling": "AC", "A probe": "10:1", "A range": "5 V/div",
                             "Trigger level": "+0.20 div"}),
        "backup", 2,
    )
    assert "A range" in panel.status_row.label.text()


def test_cleared_vdiv_during_write_restores_readback_drops_pending_and_shows_refusal(qtbot, library):
    """I5: queue A V/div 1 V behind a B coupling write, then clear A V/div. The field restores the last
    read-back (500 mV), the refusal is visible in the status row while the write runs, and no A range
    change is sent when the first write finishes."""
    panel, worker = build_199c(qtbot, library)
    vdiv = panel.form_controls["A range"]
    assert vdiv.text() == "500 mV"
    pick(panel.form_controls["B coupling"], "AC")                 # write 1 inflight
    type_step(vdiv, "1 V")                                        # queue A range 1 V
    type_step(vdiv, "")                                           # clear A range during write
    assert vdiv.text() == "500 mV"
    assert "Enter a number" in panel.status_row.label.text()
    worker.settings_written.emit(dict(SETTINGS_199C, **{"B coupling": "AC"}), "backup", 1)
    sets = [c for c in worker.calls if c.startswith("set_settings")]
    assert len(sets) == 1
    assert vdiv.text() == "500 mV"
    assert "Enter a number" in panel.status_row.label.text()


def test_unoffered_value_stays_visible_after_write_blocked(qtbot, library):
    """F5: a read-back value the form does not offer (a 199C's single shot) is the combo's current text,
    display-only - not a pick - and the write_blocked repaint that follows every Refresh keeps it."""
    panel, worker = build_199c(qtbot, library)
    worker.settings.emit({**SETTINGS_199C, "Trigger mode": "single shot"})
    worker.writable.emit(queued(writable_choices(**{"Trigger mode": "single shot"})))
    worker.write_blocked.emit("")
    sweep = panel.form_controls["Trigger mode"]
    assert sweep.currentText() == "single shot"
    assert "does not offer" in sweep.toolTip()
    row = sweep.findText("single shot")
    assert not (sweep.model().item(row).flags() & Qt.ItemFlag.ItemIsEnabled)    # not selectable: never a pick
    worker.write_blocked.emit("")                                  # the repaint that used to blank it
    assert sweep.currentText() == "single shot"
    assert "does not offer" in sweep.toolTip()
    worker.settings.emit(dict(SETTINGS_199C))                      # the meter is back on a choice
    assert sweep.currentText() == "auto"
    assert sweep.findText("single shot") == -1                    # the display-only item is gone again


def test_unknown_numeric_replaces_old_text(qtbot, library):
    """F5: a numeric field whose read-back decodes as 'unknown (...)' shows that text, not the value it had."""
    panel, worker = build_199c(qtbot, library)
    position = panel.form_controls["A position"]
    assert position.currentText() == "0.5 div"
    worker.settings.emit({**SETTINGS_199C, "A position": "unknown (0x01)"})
    assert position.currentText() == "unknown (0x01)"
    worker.settings.emit({**SETTINGS_199C, "Timebase": "unknown (0x07)"})
    assert panel.form_controls["Timebase"].currentText() == "unknown (0x07)"


def _write_that_fails_its_readback(qtbot, library, tmp_path, recovery_fails: bool):
    """A real panel and worker on a simulated 199C that accepts the PS and keeps its own A coupling (DC);
    with `recovery_fails` the refresh after the failure cannot read the setup."""
    from metrideck.instruments.fluke import sim199c
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    raw = bytes.fromhex(json.loads(
        (Path(__file__).parent.parent / "fluke" / "fixtures" / "199c" /
         "01_Aprobe00_backup.fluke-setup.json").read_text(encoding="utf-8"))["raw_hex"])
    link = sim199c.fake_link(mode="scope")
    link._port.setup = raw
    meter = FlukeScopeMeter(link)
    port = link._port
    orig_receive = port._receive_block
    state = {"programmed": False, "reads_after": 0}

    def accept_but_keep(data):
        orig_receive(data)
        if port._block is None:
            port.setup = raw                  # the PS is acknowledged; the meter keeps its own setup
            state["programmed"] = True

    port._receive_block = accept_but_keep
    if recovery_fails:
        real_setup = meter.setup

        def setup():
            if state["programmed"]:
                state["reads_after"] += 1
                if state["reads_after"] > 1:      # the first read is the write's own verification
                    raise OSError("the recovery read failed")
            return real_setup()

        meter.setup = setup
    worker = FlukeWorker(FLUKE199C, connect=lambda *a, **kw: meter, captures_dir=tmp_path).start()
    panel = FlukePanel(FLUKE199C, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    panel.refresh()
    until(qtbot, lambda: panel.settings_form is not None and panel.form_controls["A coupling"].isEnabled())
    return panel, worker


@pytest.mark.parametrize("name, ask", [("Timebase", "200us"), ("A coupling", "AC")])
def test_readback_mismatch_flashes_amber_without_refresh(qtbot, library, tmp_path, name, ask):
    """F6: the amber flash comes from the failed write's own read-back. The recovery refresh fails, yet the
    field still shows the meter's value and flashes amber, and the failure text and backup path stay."""
    from metrideck.desk import setup_form
    panel, worker = _write_that_fails_its_readback(qtbot, library, tmp_path, recovery_fails=True)
    try:
        widget = panel.form_controls[name]
        before = widget.currentText()
        if name == "Timebase":
            widget.setEditText(ask)
            widget.lineEdit().editingFinished.emit()
        else:
            pick(widget, ask)
        until(qtbot, lambda: "the recovery read failed" in panel.status_row.label.text() + (panel._failure or ""),
              timeout=30000)
        backups = list((tmp_path / "setup-backups" / "fluke199c").glob("*.fluke-setup.json"))
        assert len(backups) == 1
        text = panel.status_row.label.text()
        assert "did not read back" in (panel._write_failure or "")
        assert str(backups[0]) in (panel._write_failure or "") and str(backups[0]) in text
        assert widget.currentText() == before                          # the meter's value, not the ask
        flashed = widget.lineEdit() if widget.isEditable() else widget    # a step field flashes its line
        assert flashed.styleSheet() == setup_form._DIFF_STYLE
    finally:
        worker.shutdown(10.0)


def test_a_mismatch_without_a_decoded_value_does_not_flash_green_later(qtbot, library):
    """Review I2: a mismatch that names its setting but carries no decoded value settles that field; a later
    recovery snapshot equal to the value asked for flashes nothing."""
    panel, worker = build_199c(qtbot, library)
    combo = panel.form_controls["A coupling"]
    pick(combo, "AC")
    worker.settings_write_failed.emit("A coupling (node 10) did not read back as written "
                                      "(backup: C:\\bk\\s.fluke-setup)", 1,
                                      {"settings": ["A coupling"], "readback": {}})
    assert "did not read back" in panel.status_row.label.text()      # the terminal slot took the failure
    assert panel._sent_settings == {}                               # the mismatched field is settled
    until(qtbot, lambda: "refresh" in worker.calls)
    worker.settings.emit({**SETTINGS_199C, "A coupling": "AC"})
    assert combo.currentText() == "AC"
    assert combo.styleSheet() == ""


def test_trigger_level_unknown_shows_even_without_a_usable_source(qtbot, library):
    """Review I3: a decoded 'unknown (...)' Trigger level is shown whatever the source is (Ext has no volts
    per division), and the field stays gated by the existing rules."""
    panel, worker = build_199c(qtbot, library)
    level = panel.form_controls["Trigger level"]
    worker.settings.emit({**SETTINGS_199C, "Trigger source": "Ext", "Trigger level": "unknown (0x01)"})
    assert level.currentText() == "unknown (0x01)"
    assert not level.isEnabled()


def test_a_missing_trigger_mode_shows_the_unavailable_marker(qtbot, library):
    """Review I4: a choice the read-back has no value for shows the en dash marker and stays disabled."""
    from metrideck.desk.fluke_panel import MISSING
    panel, worker = build_199c(qtbot, library)
    worker.settings.emit({k: v for k, v in SETTINGS_199C.items() if k != "Trigger mode"})
    sweep = panel.form_controls["Trigger mode"]
    assert sweep.currentText() == MISSING and not sweep.isEnabled()


def test_later_matching_snapshot_does_not_flash_green(qtbot, library):
    """F6: after a mismatch the field is settled; a later snapshot that equals the value asked for flashes
    nothing (it would be a green 'the meter took it' for a verified mismatch)."""
    from metrideck.desk import setup_form
    panel, worker = build_199c(qtbot, library)
    combo = panel.form_controls["A coupling"]
    pick(combo, "AC")
    worker.settings_write_failed.emit("A coupling (node 10) did not read back as written "
                                      "(backup: C:\\bk\\s.fluke-setup)", 1,
                                      {"settings": ["A coupling"], "readback": {"A coupling": "DC"}})
    assert combo.styleSheet() == setup_form._DIFF_STYLE
    combo.setStyleSheet("")                                         # the amber has run its course
    until(qtbot, lambda: "refresh" in worker.calls)
    worker.settings.emit({**SETTINGS_199C, "A coupling": "AC"})     # a later snapshot now equal to the ask
    assert combo.currentText() == "AC"
    assert combo.styleSheet() == ""                                 # nothing flashes, green or amber


# ---- readings that did not come: stale, never fresh (Task 9 fix round 1) ------------------------------------

def _stale_colour(panel: FlukePanel):
    item = next(panel.readings_table.item(row, column)
                for row in range(panel.readings_table.rowCount())
                for column in range(1, panel.readings_table.columnCount())
                if panel.readings_table.item(row, column) is not None
                and panel.readings_table.item(row, column).text())
    return item.data(Qt.ForegroundRole)


def test_a_stale_event_dims_the_readings_and_the_next_good_read_clears_it(qtbot, library):
    """M1: the display changed during a read - the numbers stay, marked stale, with the reason shown - and the next
    successful read clears both."""
    panel, worker = build(qtbot, library)
    worker.readings.emit({"A.main": 1.5, "A.sub": 0.5, "B.main": 2.5, "B.sub": 0.25})
    shown = panel.reading_values()
    assert _stale_colour(panel) is None
    worker.readings_stale.emit("The meter's display changed during the read; Refresh again")
    assert panel.reading_values() == shown                           # kept
    assert _stale_colour(panel) is not None                          # and marked
    assert panel.paused_label.text() == "The meter's display changed during the read; Refresh again"
    assert not panel.paused_label.isHidden()
    worker.readings.emit({"A.main": 9.0, "A.sub": 0.5, "B.main": 2.5, "B.sub": 0.25})
    assert _stale_colour(panel) is None and panel.paused_label.isHidden()
    assert panel.reading_values() != shown


def test_a_malformed_123_reading_leaves_no_old_numbers_under_a_fresh_time(qtbot, library, tmp_path):
    """I2, end to end: the 123 simulator answers a good Refresh, then a reading it cannot parse. Settings come
    first in a Refresh and stamp the header; the error is shown, the old numbers are marked stale, and the header
    says when they were really read."""
    from metrideck.instruments.fluke import sim123
    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

    link = sim123.fake_link(mode="scope")
    port = link._port
    meter = FlukeScopeMeter(link)
    worker = FlukeWorker(FLUKE, connect=lambda *a, **kw: meter, captures_dir=tmp_path).start()
    panel = FlukePanel(FLUKE, library, worker, logs_dir=tmp_path / "logs")
    qtbot.addWidget(panel)
    try:
        with qtbot.waitSignal(worker.done, timeout=20000):
            panel.refresh_button.click()
        until(qtbot, lambda: not panel._busy)
        good = panel.reading_values()
        good_time = panel._read_at              # the last thing a Refresh reads is the numbers
        assert any(good.values()) and good_time is not None and panel.last_failure is None
        assert _stale_colour(panel) is None
        port.replies["QM 11"] = b"not a reading\r"
        with qtbot.waitSignal(worker.failed, timeout=20000):
            panel.refresh_button.click()
        until(qtbot, lambda: panel.last_failure is not None and not panel._busy)
        assert "unreadable reading" in panel.last_failure
        assert panel.reading_values() == good                        # nothing new was published
        assert _stale_colour(panel) is not None                      # and the old numbers say they are old
        assert f"{good_time:%H:%M:%S}" in panel.read_at_label.text() and "failed" in panel.read_at_label.text()
    finally:
        assert worker.shutdown(5.0) is True
        panel.shutdown()


def test_a_settings_only_readback_after_a_failed_read_keeps_the_stale_marker_and_the_old_time(qtbot, library):
    """Round 2 (c): the readings' freshness is its own state. Settings that read back after the readings failed
    neither clear the marker nor give the numbers a new time."""
    panel, worker = build(qtbot, library)
    worker.readings.emit({"A.main": 1.5, "A.sub": 0.5, "B.main": 2.5, "B.sub": 0.25})
    good_time, good_text = panel._read_at, None
    worker.readings_failed.emit()
    assert _stale_colour(panel) is not None
    stale_text = panel.read_at_label.text()
    assert "failed" in stale_text
    worker.settings.emit({"Input": "A DC coupled"})              # a settings-only readback
    assert _stale_colour(panel) is not None
    assert panel.read_at_label.text() == stale_text and panel._read_at == good_time


def test_a_clock_failure_after_a_good_read_does_not_mark_the_readings_stale(qtbot, library):
    panel, worker = build(qtbot, library)
    worker.readings.emit({"A.main": 1.5, "A.sub": 0.5, "B.main": 2.5, "B.sub": 0.25})
    fresh = panel.read_at_label.text()
    worker.failed.emit("Fluke RT rejected (acknowledge 1)")      # the clock, which a Refresh reads after the numbers
    assert _stale_colour(panel) is None and panel.read_at_label.text() == fresh


def test_a_save_setup_failure_does_not_mark_the_readings_stale(qtbot, library):
    panel, worker = build(qtbot, library)
    worker.readings.emit({"A.main": 1.5, "A.sub": 0.5, "B.main": 2.5, "B.sub": 0.25})
    fresh = panel.read_at_label.text()
    worker.failed.emit("could not save the setup: disk full")
    assert _stale_colour(panel) is None and panel.read_at_label.text() == fresh


def test_a_settings_read_keeps_what_is_being_typed(qtbot, library):
    panel, worker = build_199c(qtbot, library)
    field = panel.form_controls["A range"]
    field.hasFocus = lambda: True                    # offscreen grants no real focus
    was = field.currentText()
    field.setEditText("2 V")
    worker.settings.emit(dict(panel._settings))
    assert field.currentText() == "2 V" and field.shown == was
    worker.writable.emit(queued(writable_choices()))
    assert field.currentText() == "2 V"
    field.lineEdit().editingFinished.emit()          # Enter: it is sent
    assert "set_settings [('A range', '2 V/div')]" in worker.calls


def test_a_settings_read_updates_a_focused_field_that_was_not_typed_in(qtbot, library):
    panel, worker = build_199c(qtbot, library)
    field = panel.form_controls["A range"]
    field.hasFocus = lambda: True
    worker.settings.emit({**panel._settings, "A range": "5 V/div"})
    assert field.currentText() == "5 V"
