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
        self.now += seconds


@pytest.fixture
def meter():
    with Fluke123.open(None, fake=True) as model:
        yield model


def test_sync_clock_sends_wt_for_the_coming_second(meter, monkeypatch):
    fake = FakeTime(1_800_000_000.20)
    monkeypatch.setattr(scopemeter, "_wall_time", fake.time)
    monkeypatch.setattr(scopemeter, "_sleep", fake.sleep)
    sent = []

    def do(command):
        sent.append((command, fake.now))
        if command.startswith("WD"):
            fake.now += 1.5             # a slow date command

    monkeypatch.setattr(meter, "clock", lambda: datetime(2000, 1, 1))
    monkeypatch.setattr(meter, "_do", do)

    meter.sync_clock()

    command, at = sent[-1]
    assert command.startswith("WT ")
    coming = math.floor(at) + 1
    assert 0.85 <= coming - at <= 0.95
    expected = datetime.fromtimestamp(coming)
    assert command == f"WT {expected.hour},{expected.minute},{expected.second}"


def test_sync_clock_explicit_now_is_sent_as_given_without_waiting(meter, monkeypatch):
    slept = []
    monkeypatch.setattr(scopemeter, "_sleep", slept.append)
    sent = []
    monkeypatch.setattr(meter, "clock", lambda: datetime(2000, 1, 1))
    monkeypatch.setattr(meter, "_do", sent.append)

    meter.sync_clock(datetime(2026, 12, 11, 10, 20, 30))

    assert sent == ["WD 2026,12,11", "WT 10,20,30"]
    assert slept == []
