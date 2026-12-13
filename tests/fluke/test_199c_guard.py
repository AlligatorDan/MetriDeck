"""The Fluke 199C's recording guard as one operation (final review C1, rulings P16-P18).

The guard's status check (`IS`) and the guarded request go out inside one reserved operation, `hold()`, with nothing
between them, so through the service no other program's command can come between them. The simulated 199C's port
records the order of what it heard, so these tests read the wire itself. Nothing here opens a real port or a service.

The final review's finding 1 extends the same rule to every user-initiated `PS`: the edited set, its one ack-2
retry, and `load_setup` (which includes the backups this feature writes) each check `IS` immediately before the
`PS` goes out, so a recording - already active, or started while the backup was being written - is refused with
`RecordingWouldStop` and nothing is sent.
"""
from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path

import pytest

from metrideck.errors import RecordingWouldStop
from metrideck.instruments.fluke import sim199c
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

FIXTURES = Path(__file__).parent / "fixtures" / "199c"
# The AUTO-off setup the writable tests write to: the sim's default scope setup has AUTO on and would be
# refused by the write blocker before any PS.
MANUAL_199C_RAW = bytes.fromhex(
    json.loads((FIXTURES / "01_Aprobe00_backup.fluke-setup.json").read_text(encoding="utf-8"))["raw_hex"])


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    """The link paces its characters and waits out a meter's settling with `time.sleep`: no test needs the wait."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def recording_hold_spy(meter: FlukeScopeMeter, port) -> list[tuple[str, list[str]]]:
    """Wrap the meter's `hold()` so each reserved operation records what the port heard inside it. Returns the list
    the operations are appended to: (command-log slice, one entry per operation)."""
    operations: list[tuple[str, list[str]]] = []
    real_hold = meter.hold

    @contextlib.contextmanager
    def spy(wait_s=None):
        start = len(port.log)
        with real_hold(wait_s):
            yield
        operations.append(("hold", port.log[start:]))

    meter.hold = spy            # an instance attribute: the meter's own calls go through it
    return operations


# ---- the guard's check and its request are one operation ------------------------------------------------------

def test_a_guarded_reading_is_checked_and_sent_inside_one_reserved_operation():
    link = sim199c.fake_link(mode="scope")
    port = link._port
    meter = FlukeScopeMeter(link)
    operations = recording_hold_spy(meter, port)
    port.log.clear()
    meter.reading("R1")
    assert ["IS", "QM 11"] in [slice_ for _, slice_ in operations]
    assert port.log == ["IS", "QM 11"]


def test_the_status_check_comes_straight_before_the_guarded_command_with_nothing_between():
    link = sim199c.fake_link(mode="trend_stopped")
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    meter.trend("R1")
    assert port.log[0] == "IS"
    assert port.log[1].startswith("QW 11")


def test_a_refused_guard_sends_nothing_after_its_check():
    link = sim199c.fake_link(mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    with pytest.raises(RecordingWouldStop):
        meter.reading("R1")
    assert port.log == ["IS"]                        # the check is sent, the refused QM is not


# ---- trend_active() on a 199C asks IS and nothing else (ruling P18) -------------------------------------------

@pytest.mark.parametrize("mode, expected", [("trend", True), ("trend_stopped", False), ("scope", False),
                                            ("meter", False)])
def test_trend_active_on_a_199c_sends_only_is_and_reports_the_recording_flag(mode, expected):
    link = sim199c.fake_link(mode=mode)
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    assert meter.trend_active() is expected
    assert port.log == ["IS"]
    assert port.recording is (mode == "trend") and port.stopped_by is None


# ---- QS and QP are guarded like QM and QW (ruling P17) ---------------------------------------------------------

def test_settings_while_the_199c_records_is_refused_and_sends_no_qs():
    link = sim199c.fake_link(mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    with pytest.raises(RecordingWouldStop, match=r"QS would stop that recording"):
        meter.settings()
    assert port.log == ["IS"]
    assert port.recording is True and port.stopped_by is None


def test_screenshot_while_the_199c_records_is_refused_and_sends_no_qp():
    link = sim199c.fake_link(mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    with pytest.raises(RecordingWouldStop, match=r"QP 0,0 would stop that recording"):
        meter.screenshot()
    assert port.log == ["IS"]
    assert port.recording is True


def test_settings_and_screenshot_work_when_the_199c_is_not_recording():
    scope = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    assert scope.settings()["Timebase"] == "200 µs/div"
    assert scope.screenshot().shape == (240, 320)
    stopped = FlukeScopeMeter(sim199c.fake_link(mode="trend_stopped"))
    assert stopped.settings()["Timebase"] == "200 µs/div"


# ---- finding 1: every user-initiated PS checks IS immediately before it goes out -------------------------------

def test_load_setup_during_an_active_recording_sends_no_ps(tmp_path):
    saved = FlukeScopeMeter(sim199c.fake_link(mode="scope")).save_setup(tmp_path / "setup")
    link = sim199c.fake_link(mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    with pytest.raises(RecordingWouldStop, match="PS would stop that recording"):
        meter.load_setup(saved)
    assert "PS" not in port.log
    assert port.recording is True and port.stopped_by is None


def test_a_recording_started_during_the_backup_stops_the_write_before_its_ps(tmp_path):
    link = sim199c.fake_link(mode="scope")
    port = link._port
    port.setup = MANUAL_199C_RAW
    meter = FlukeScopeMeter(link)
    real_backup = meter._write_backup

    def backup_then_record(block, backup_dir):
        path = real_backup(block, backup_dir)
        port.recording = True            # the recording starts while the backup is being written
        return path

    meter._write_backup = backup_then_record
    port.log.clear()
    with pytest.raises(RecordingWouldStop, match="PS would stop that recording") as exc_info:
        meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
    assert "PS" not in port.log          # the pre-write QS and the backup happened; the PS did not
    assert port.recording is True and port.stopped_by is None
    # The phase fix: a guard refusal sent nothing, so its phase is still "before PS" - the uncertain
    # phase belongs to a block that is going out or has gone.
    assert exc_info.value.phase == "before PS"


def test_a_recording_started_after_the_retry_comparison_qs_stops_the_retry(tmp_path):
    link = sim199c.fake_link(mode="scope")
    port = link._port
    port.setup = MANUAL_199C_RAW
    meter = FlukeScopeMeter(link)
    port.log.clear()
    orig_receive = port._receive_block
    rejected_once = False

    def reject_first_ps(data):
        nonlocal rejected_once
        orig_receive(data)
        if not rejected_once and port._block is None:
            rejected_once = True
            port.setup = MANUAL_199C_RAW          # unchanged: the retry's comparison sees no change
            port._output = port._output[:-2] + b"2\r"

    port._receive_block = reject_first_ps
    real_setup = meter.setup
    reads = []

    def setup_then_record():
        block = real_setup()
        reads.append(block)
        if len(reads) == 2:                      # the retry's comparison read: the recording starts after it
            port.recording = True
        return block

    meter.setup = setup_then_record
    with pytest.raises(RecordingWouldStop, match="PS would stop that recording"):
        meter.set_settings({"Timebase": "200us"}, backup_dir=tmp_path)
    assert port.log.count("PS") == 1             # the refused first PS only; the retry never went out
    assert port.recording is True and port.stopped_by is None
