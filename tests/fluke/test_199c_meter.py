"""The Fluke 199C at the meter layer: the recording guard (a `QM` or `QW` while TrendPlot records would end the
recording on the real meter), TrendPlot records named by reading slot (R1 and R2), the first-step stamp, and the
probe that says whether a recording is on. Every test drives the simulated 199C (`sim199c`), and the 123 and 190
tests count what their ports were sent, which must be the same as before the 199C had its rules."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from metrideck.errors import DisplayChanged, FlukeRejected, ProtocolError, RecordingWouldStop
from metrideck.instruments.fluke import sim123, sim190, sim199c
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.setup_map_199c import decode_settings

_FIXTURES = Path(__file__).parent / "fixtures" / "199c"


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    """The link paces its characters and waits out a meter's settling with `time.sleep`: no test needs the wait."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


def recording_meter():
    """A 199C whose TrendPlot is recording, and the simulated port it talks to."""
    link = sim199c.fake_link(mode="trend")
    return FlukeScopeMeter(link), link._port


def asked(port) -> list[str]:
    """Every command the port was sent that is a `QM` or `QW` request."""
    return [line for line in port.log if line.startswith(("QM", "QW"))]


# ---- the recording guard -------------------------------------------------------------------------------------

@pytest.mark.parametrize("request_", [
    pytest.param(lambda m: m.readings(), id="readings"),
    pytest.param(lambda m: m.readings_with_sources(), id="readings_with_sources"),
    pytest.param(lambda m: m.reading("R1"), id="reading"),
    pytest.param(lambda m: m.capture("AB"), id="capture"),
    pytest.param(lambda m: m.trend("R1"), id="trend"),
])
def test_a_query_while_the_trendplot_records_is_refused_and_the_recording_survives(request_):
    meter, port = recording_meter()
    with pytest.raises(RecordingWouldStop):
        request_(meter)
    assert port.stopped_by is None
    assert port.recording is True


def test_the_refusal_names_the_command_and_the_way_out():
    meter, port = recording_meter()
    with pytest.raises(RecordingWouldStop) as refused:
        meter.reading("R1")
    assert str(refused.value) == (
        "Fluke 199C is recording a TrendPlot, and QM 11 would stop that recording (the meter goes to HOLD). "
        "Stop the recording on the meter first, or download the recording with stop_recording=True")
    assert isinstance(refused.value, ProtocolError)


def test_a_refused_trend_names_its_qw_command():
    meter, port = recording_meter()
    with pytest.raises(RecordingWouldStop, match=r"QW 11 would stop that recording"):
        meter.trend("R1")
    assert port.stopped_by is None and port.recording is True


def test_trend_with_stop_recording_downloads_r1_and_ends_the_recording():
    meter, port = recording_meter()
    record = meter.trend("R1", stop_recording=True)
    assert len(record.minimum) == 1825
    assert record.step_s == 0.2
    assert record.unit == "V"
    assert np.nanmin(record.minimum) >= 0.69 and np.nanmax(record.maximum) <= 0.71
    assert record.meter_start == record.meter_stamp == datetime(1995, 1, 1, 0, 27, 26)
    assert port.recording is False
    assert port.stopped_by.startswith("QW 11")


def _with_escapes_logged(port):
    """The port's log, with each ESC it hears put in order among the commands."""
    stop = port._stop

    def logged_stop():
        port.log.append("ESC")
        stop()

    port._stop = logged_stop


def _qw_and_escapes(port):
    return [line for line in port.log if line.startswith("QW") or line == "ESC"]


def test_stop_recording_download_retries_once():
    """The one download the caller authorised to end the recording gets one resend, after ESC, when the meter
    refuses it (acknowledge 1). The first QW ended the recording already, so nothing more is put at risk."""
    meter, port = recording_meter()
    _with_escapes_logged(port)
    port.reject_next = [1]                           # the first QW of the download is refused
    record = meter.trend("R1", stop_recording=True)
    assert len(record.minimum) == 1825
    assert _qw_and_escapes(port) == ["QW 11", "ESC", "QW 11"]      # exactly two QWs, ESC before the resend
    assert port.stopped_by.startswith("QW 11")


def test_stop_recording_download_retries_once_after_silence():
    meter, port = recording_meter()
    _with_escapes_logged(port)
    port._deaf = True                                # the meter hears the QW and says nothing until ESC
    record = meter.trend("R1", stop_recording=True)
    assert len(record.minimum) == 1825
    assert _qw_and_escapes(port) == ["QW 11", "ESC", "QW 11"]


@pytest.mark.parametrize("failures", [[1, 1], ["silent", 1]], ids=["refused-twice", "silent-then-refused"])
def test_a_second_failure_ends_the_stop_download_with_an_error(failures):
    meter, port = recording_meter()
    _with_escapes_logged(port)
    port._deaf = failures[0] == "silent"
    port.reject_next = [1, 1] if failures[0] == 1 else [1]
    with pytest.raises(FlukeRejected):
        meter.trend("R1", stop_recording=True)
    assert _qw_and_escapes(port) == ["QW 11", "ESC", "QW 11"]      # never a third QW


def test_trend_with_stop_recording_downloads_r2_in_hertz():
    meter, port = recording_meter()
    record = meter.trend("R2", stop_recording=True)
    assert record.unit == "Hz"
    assert port.recording is False
    assert port.stopped_by.startswith("QW 21")


def test_trend_active_in_a_recording_sends_no_query_and_ends_nothing():
    meter, port = recording_meter()
    assert meter.trend_active() is True
    assert asked(port) == []
    assert port.recording is True and port.stopped_by is None


def test_trend_active_is_true_only_while_recording_and_false_for_a_stopped_record_and_off_trendplot():
    # Ruling P18 (final review C1/I5): the 199C's probe is IS bit 4 alone. A stopped record is found by the download,
    # not by a QW header probe, so a stopped record reads False here (this test used to pin True).
    assert FlukeScopeMeter(sim199c.fake_link(mode="trend")).trend_active() is True
    assert FlukeScopeMeter(sim199c.fake_link(mode="trend_stopped")).trend_active() is False
    assert FlukeScopeMeter(sim199c.fake_link(mode="scope")).trend_active() is False
    assert FlukeScopeMeter(sim199c.fake_link(mode="meter")).trend_active() is False


def test_trend_refuses_a_channel_that_is_not_a_trend_channel():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    with pytest.raises(ValueError, match=r'"R1" or "R2"'):
        meter.trend("A")


# ---- the meter's own answers, as the simulator recorded them -------------------------------------------------

def test_a_scope_capture_of_both_inputs_keeps_its_scales_and_settings():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    capture, settings = meter.capture("AB")
    assert len(capture.traces[1].volts) == 300
    assert len(capture.traces[2].volts) == 300
    assert settings[":CHANnel1:SCALe"] == "0.5"
    assert settings[":CHANnel2:SCALe"] == "2"
    for key, value in {"A range": "500 mV/div", "B range": "2 V/div", "Timebase": "200 µs/div",
                       "Trigger source": "B", "Reading 1": "V rms"}.items():
        assert settings[key] == value


def test_scope_readings_name_input_a_for_both_slots():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    readings = meter.readings_with_sources()
    assert readings["R1"].value == pytest.approx(0.699)
    assert readings["R1"].source == "A"
    assert readings["R2"].value == pytest.approx(1000.0)
    assert readings["R2"].source == "A"


def test_scope_settings_are_the_decoded_qs_block():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    assert meter.settings() == decode_settings(fixture("qs_scope_200us.bin"))


def test_meter_mode_reads_the_meter_input_and_has_no_second_reading():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="meter"))
    readings = meter.readings_with_sources()
    assert readings["R1"].value == pytest.approx(727.0)
    assert readings["R1"].source == "Meter"
    assert "R2" not in readings


def test_the_link_switches_to_19200_and_back_to_1200():
    link = sim199c.fake_link(mode="scope")
    port = link._port
    assert port.baudrate == 19200 and port.meter_baud == 19200
    link.close()
    assert port.baudrate == 1200 and port.meter_baud == 1200


def test_the_interface_version_is_1993():
    assert FlukeScopeMeter(sim199c.fake_link(mode="scope")).interface_version() == "1993.0"


def test_the_screenshot_is_the_320_by_240_picture():
    shot = FlukeScopeMeter(sim199c.fake_link(mode="scope")).screenshot()
    assert shot.shape == (240, 320)


def test_setup_registers_1_to_15_work_and_16_is_refused():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    meter.store_setup(15)
    meter.recall_setup(15)
    with pytest.raises(ValueError, match="setup register must be 1 to 15"):
        meter.store_setup(16)


def test_freeze_is_seen_as_a_held_display():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    meter.freeze()
    assert meter.status().display_held is True


def test_a_refused_trend_probe_reply_means_no_recording_and_is_not_an_error():
    # a meter in the scope mode refuses QW 11,S (acknowledge 2): the answer is no TrendPlot, not a failure
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope"))
    with pytest.raises(FlukeRejected):
        meter._admin_block(11)
    assert meter.trend_active() is False


# ---- the 123 and the 190 send nothing new --------------------------------------------------------------------

def test_a_123_in_trendplot_sends_no_status_query_before_its_qm():
    link = sim123.fake_link(mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    meter.reading("A.main")
    assert port.log[0].startswith("QM")
    assert "IS" not in port.log


def test_a_190_in_trendplot_sends_no_status_query_before_its_qm():
    # 4-ch Series II simulator has `queries_stop_recording=False` (not yet bench-verified)
    link = sim190.fake_link(model="fluke190", mode="trend")
    port = link._port
    meter = FlukeScopeMeter(link)
    port.log.clear()
    meter.reading("R1")
    assert port.log[0].startswith("QM")
    assert "IS" not in port.log


# ---- a refused or unanswered query is not resent without a fresh check -------------------------------------

def test_a_refused_guarded_query_is_not_resent_after_the_recording_starts_between_the_attempts(monkeypatch):
    """The link would resend a refused query after a pause. The guard checked the meter once, before the first
    send, so a recording that starts during the pause would be ended by the resend: no resend is made, and the
    recording the user started survives."""
    link = sim199c.fake_link(mode="scope")
    port = link._port
    meter = FlukeScopeMeter(link)

    checked = meter._check_not_recording

    def check_then_refuse(command: str) -> None:
        checked(command)                         # the guard passes: the meter is not recording
        port.reject_next = [1]                   # the first send of the query is refused (acknowledge 1)

    monkeypatch.setattr(meter, "_check_not_recording", check_then_refuse)
    # The pause the link takes before a retry: the user starts TrendPlot during it. The refused send is the only
    # one the port has heard by then, and its acknowledge has been read, so only that pause starts the recording.
    def start_recording_once_refused(seconds: float) -> None:
        if not port.reject_next and port.log[-1:] == ["QM 11"]:
            port.recording = True

    monkeypatch.setattr(time, "sleep", start_recording_once_refused)

    with pytest.raises(FlukeRejected) as refused:
        meter.reading("R1")
    assert refused.value.ack == 1
    assert port.log.count("QM 11") == 1
    assert port.stopped_by is None
    assert port.recording is True


# ---- a display that changes twice during one read ------------------------------------------------------------

def test_a_display_that_changes_twice_mid_read_is_a_display_changed_error():
    """The 199C names its readings by display slot. Its slot table disagreeing with itself on both passes is
    `DisplayChanged`, a `ProtocolError` that only that case raises, so a caller can tell it from a garbled reply."""
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope", table_changes=3))
    with pytest.raises(DisplayChanged, match="changed while they were being read") as raised:
        meter.readings_with_sources()
    assert isinstance(raised.value, ProtocolError)
    assert "slot 21: A then B" in str(raised.value)


def test_a_display_that_changes_once_mid_read_is_read_again():
    meter = FlukeScopeMeter(sim199c.fake_link(mode="scope", table_changes=1))
    readings = meter.readings_with_sources()
    assert {name: reading.source for name, reading in readings.items()} == {"R1": "A", "R2": "B"}
