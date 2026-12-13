"""A Fluke 199C's TrendPlot download when only one of its two readings holds a record (review I2).

The 199C's trend channels are R1 and R2, and a download asks for both. A meter whose TrendPlot holds a record for
only one of them refuses the other with acknowledge 2 (there is no such record), which must not throw the good one
away: the download keeps the channels that answered, and only a meter with no record at all is a failure. The
simulator is the one `test_199c_meter.py` uses, with its record slots changed: `SingleSlotPort` refuses one
reading's `QW`, as a meter with only one record would. The 123 and the 190 keep their behaviour and their tests."""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from metrideck.datalog.trend import save_trend_log
from metrideck.errors import FlukeRejected, ProtocolError
from metrideck.instruments.fluke import sim199c
from metrideck.instruments.fluke.link import SerialLink
from metrideck.instruments.fluke.profiles import PROFILE_199C
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.sim123 import _Rejected


class SingleSlotPort(sim199c.FakeFluke199CPort):
    """A simulated 199C whose TrendPlot holds a record for every reading except `refused` (a QW number: 11 for
    R1, 21 for R2, or both for a meter with no record at all)."""

    def __init__(self, *, refused: tuple[int, ...], **kwargs):
        super().__init__(**kwargs)
        self.refused = refused

    def _waveform(self, argument: str) -> bytes:
        if argument.partition(",")[0].isdigit() and int(argument.partition(",")[0]) in self.refused:
            raise _Rejected(2, 0)                 # no such record: acknowledge 2
        return super()._waveform(argument)


def single_slot_meter(mode: str, refused: tuple[int, ...]) -> FlukeScopeMeter:
    port = SingleSlotPort(mode=mode, refused=refused)
    link = SerialLink(port.port, profile=PROFILE_199C, open_port=lambda *a, **k: port)
    link.open(identify=True)
    return FlukeScopeMeter(link)


def header_of(path) -> str:
    return path.read_text(encoding="utf-8").splitlines()[0]


def test_an_r1_only_record_downloads_with_r1_alone(tmp_path):
    """R2 is refused: the log keeps R1, and its header and rows name no R2."""
    meter = single_slot_meter("trend_stopped", refused=(21,))
    path = save_trend_log(meter, "R1R2", tmp_path, pc_now=lambda: datetime(1995, 1, 1, 6))
    header = header_of(path)
    assert "fluke199c.R1" in header
    assert "fluke199c.R2" not in header


def test_an_r2_only_record_downloads_with_r2_alone(tmp_path):
    """R1 is refused: the log keeps R2 and not the other way round - the record that exists is not missed."""
    meter = single_slot_meter("trend_stopped", refused=(11,))
    path = save_trend_log(meter, "R1R2", tmp_path, pc_now=lambda: datetime(1995, 1, 1, 6))
    header = header_of(path)
    assert "fluke199c.R2" in header
    assert "fluke199c.R1" not in header


def test_a_meter_with_no_record_at_all_is_a_plain_protocol_error(tmp_path):
    """Scope mode: neither reading holds a record. Nothing is written, and the error says so in plain words."""
    meter = single_slot_meter("scope", refused=(11, 21))
    with pytest.raises(ProtocolError, match="the meter holds no TrendPlot record"):
        save_trend_log(meter, "R1R2", tmp_path, pc_now=lambda: datetime(1995, 1, 1, 6))
    assert list(tmp_path.iterdir()) == []


# ---- what a left-out slot says, and which refusals still fail (final review I4, ruling P19) -------------------

class ErrorWordPort(sim199c.FakeFluke199CPort):
    """A simulated 199C whose TrendPlot refuses one reading's `QW` with acknowledge 2 and a given error word, as the
    meter does for a refusal that is not "no such record" (the word 4, "parameter out of range", is the bench's)."""

    def __init__(self, *, refused: int, word: int, **kwargs):
        super().__init__(**kwargs)
        self.refused, self.word = refused, word

    def _waveform(self, argument: str) -> bytes:
        if argument.partition(",")[0].isdigit() and int(argument.partition(",")[0]) == self.refused:
            raise _Rejected(2, self.word)
        return super()._waveform(argument)


def refusing_meter(mode: str, refused: int, word: int) -> FlukeScopeMeter:
    port = ErrorWordPort(mode=mode, refused=refused, word=word)
    link = SerialLink(port.port, profile=PROFILE_199C, open_port=lambda *a, **k: port)
    link.open(identify=True)
    return FlukeScopeMeter(link)


def test_a_missing_slot_is_left_out_and_said_in_the_notice_the_journal_and_the_sidecar(tmp_path):
    """R2 has no record (acknowledge 2, error word 0): the log keeps R1, and says that R2 was left out, in the notice
    the caller is told, in the journal and in the sidecar. The sidecar's `channels` list only the saved one."""
    meter = single_slot_meter("trend_stopped", refused=(21,))
    notices: list[str] = []
    path = save_trend_log(meter, "R1R2", tmp_path, pc_now=lambda: datetime(1995, 1, 1, 6), on_notice=notices.append)
    sidecar = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert list(sidecar["channels"]) == ["R1"]
    assert "R2" in sidecar["left_out"] and "no TrendPlot record" in sidecar["left_out"]["R2"]
    assert any("R2 left out" in notice for notice in notices), notices
    journal = path.with_suffix(".events.jsonl").read_text(encoding="utf-8")
    assert "R2 left out" in journal


def test_a_refusal_with_a_specific_error_word_fails_the_download_and_writes_nothing(tmp_path):
    """R2 is refused with acknowledge 2 and error word 4 ("parameter out of range"), which is not a missing record:
    the download fails with the meter's own refusal, instead of saving R1 and calling it the whole recording."""
    meter = refusing_meter("trend_stopped", refused=21, word=4)
    with pytest.raises(FlukeRejected) as refused:
        save_trend_log(meter, "R1R2", tmp_path, pc_now=lambda: datetime(1995, 1, 1, 6))
    assert refused.value.ack == 2 and refused.value.error_word == 4
    assert list(tmp_path.iterdir()) == []


def test_a_log_whose_clock_disagrees_and_whose_records_are_unstamped_does_not_say_the_times_are_the_meters(tmp_path,
                                                                                                          monkeypatch):
    """Review M1: with no readable record stamp the rows are elapsed time from each record's first step, which claims
    no clock. The clock mismatch stays as the diagnostic it is, but the notice must not say the times are the
    meter's."""
    import dataclasses

    from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter as Meter

    real = Meter.trend
    monkeypatch.setattr(Meter, "trend", lambda self, channel, **kw: dataclasses.replace(
        real(self, channel, **kw), meter_start=None, meter_stamp=None))
    meter = single_slot_meter("trend_stopped", refused=())
    notices: list[str] = []
    path = save_trend_log(meter, "R1R2", tmp_path, pc_now=lambda: datetime(2026, 12, 6, 12), on_notice=notices.append)
    assert notices, "a clock that is off by years is said"
    assert "times are the meter's" not in " ".join(notices)
    assert "elapsed time from each record's first step" in " ".join(notices)
    sidecar = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert sidecar["time_source"] == "relative"
