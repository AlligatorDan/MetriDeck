"""`sync_clock` must land the meter's clock on the second, not behind it by the time WD took."""
import math
from datetime import datetime

import pytest

from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke import scopemeter


class FakeTime:
    def __init__(self, start):
        self.now = start

    def time(self):
        return self.now

    def sleep(self, seconds):
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        self.now += seconds


@pytest.fixture
def meter():
    with Fluke123.open(None, fake=True) as model:
        yield model


def install_link(meter, monkeypatch, fake, wd_seconds=1.5):
    """Record every command at the link; WD takes `wd_seconds` of fake time."""
    sent = []

    def exchange(command, reply, **kwargs):
        sent.append((command, fake.now))
        if command.startswith("WD"):
            fake.now += wd_seconds
        return b""

    monkeypatch.setattr(meter._link, "exchange", exchange)
    monkeypatch.setattr(meter, "clock", lambda: datetime(2000, 1, 1))
    monkeypatch.setattr(scopemeter, "_wall_time", fake.time)
    monkeypatch.setattr(scopemeter, "_sleep", fake.sleep)
    return sent


def test_sync_clock_sends_wt_for_the_coming_second(meter, monkeypatch):
    fake = FakeTime(1_800_000_000.20)
    sent = install_link(meter, monkeypatch, fake)

    meter.sync_clock()

    assert [c.split()[0] for c, _ in sent] == ["WD", "WT"]
    command, at = sent[-1]
    coming = math.floor(at) + 1
    assert 0.85 <= coming - at <= 0.95
    expected = datetime.fromtimestamp(coming)
    assert command == f"WT {expected.hour},{expected.minute},{expected.second}"
    start = datetime.fromtimestamp(1_800_000_000.20)
    assert sent[0][0] == f"WD {start.year},{start.month},{start.day}"


def test_sync_clock_corrects_the_date_when_midnight_passes_during_wd(meter, monkeypatch):
    midnight = datetime(2027, 1, 15).timestamp()
    fake = FakeTime(midnight - 1.8)             # 23:59:58.2; WD takes 1.5 s and ends after midnight
    sent = install_link(meter, monkeypatch, fake)

    meter.sync_clock()

    commands = [c for c, _ in sent]
    assert commands[0] == "WD 2027,1,14"
    assert commands[-1].startswith("WT ")
    assert "WD 2027,1,15" in commands
    last_wd = max(i for i, c in enumerate(commands) if c.startswith("WD"))
    assert last_wd < len(commands) - 1
    assert commands[last_wd] == "WD 2027,1,15"
    at = sent[-1][1]
    coming = datetime.fromtimestamp(math.floor(at) + 1)
    assert coming.date() == datetime(2027, 1, 15).date()
    assert commands[-1] == f"WT {coming.hour},{coming.minute},{coming.second}"
    assert 0.85 <= math.floor(at) + 1 - at <= 0.95


def test_sync_clock_never_sleeps_a_negative_time(meter, monkeypatch):
    class Drifting(FakeTime):
        """The clock jumps 0.5 s on its third read: past the send deadline between two reads."""
        reads = 0

        def time(self):
            self.reads += 1
            if self.reads == 3:
                self.now += 0.5
            return self.now

    fake = Drifting(1_800_000_000.00)
    sent = install_link(meter, monkeypatch, fake, wd_seconds=0.05)

    meter.sync_clock()

    assert [c.split()[0] for c, _ in sent] == ["WD", "WT"]
    command, at = sent[-1]
    coming = datetime.fromtimestamp(math.floor(at) + 1)
    assert command == f"WT {coming.hour},{coming.minute},{coming.second}"
    assert 0.85 <= math.floor(at) + 1 - at <= 0.95


def test_sync_clock_explicit_now_is_sent_as_given_without_waiting(meter, monkeypatch):
    slept = []
    monkeypatch.setattr(scopemeter, "_sleep", slept.append)
    sent = []
    monkeypatch.setattr(meter, "clock", lambda: datetime(2000, 1, 1))
    monkeypatch.setattr(meter, "_do", sent.append)

    meter.sync_clock(datetime(2026, 12, 11, 10, 20, 30))

    assert sent == ["WD 2026,12,11", "WT 10,20,30"]
    assert slept == []
