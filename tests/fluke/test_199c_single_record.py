"""A Fluke 199C's TrendPlot download when only one of its two readings holds a record (review I2).

The 199C's trend channels are R1 and R2, and a download asks for both. A meter whose TrendPlot holds a record for
only one of them refuses the other with acknowledge 2 (there is no such record), which must not throw the good one
away: the download keeps the channels that answered, and only a meter with no record at all is a failure. The
simulator is the one `test_199c_meter.py` uses, with its record slots changed: `SingleSlotPort` refuses one
reading's `QW`, as a meter with only one record would. The 123 and the 190 keep their behaviour and their tests."""
from __future__ import annotations

from datetime import datetime

import pytest

from freescope.datalog.trend import save_trend_log
from freescope.errors import ProtocolError
from freescope.instruments.fluke import sim199c
from freescope.instruments.fluke.link import SerialLink
from freescope.instruments.fluke.profiles import PROFILE_199C
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter
from freescope.instruments.fluke.sim123 import _Rejected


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
