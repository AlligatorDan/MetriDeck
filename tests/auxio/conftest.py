from __future__ import annotations

import threading

import pytest

from metrideck.auxio.controller import IoController
from metrideck.auxio.sim import SimBoard
from metrideck.auxio.textlink import TextLink

from .rig import RealClock, Rig, profile


@pytest.fixture
def make_rig():
    return Rig


@pytest.fixture
def rig():
    return Rig()


class SlowDisk:
    """`written` is what is on it. A write waits for `go_on`, and says that it does (`writing`)."""

    def __init__(self) -> None:
        self.written: list[tuple[list[dict], dict | None]] = []
        self.writing, self.go_on = threading.Event(), threading.Event()
        self.go_on.set()

    def write(self, records: list[dict], latch: dict | None) -> None:
        if not self.go_on.is_set():
            self.writing.set()
        self.go_on.wait(10)
        self.written.append((records, latch))


@pytest.fixture
def threaded_with_disk(threaded):
    """The same as `threaded`, and the disk its note is on."""
    def make(**changes) -> tuple[IoController, SimBoard, SlowDisk]:
        disk = SlowDisk()
        return *threaded(on_state=disk.write, **changes), disk
    return make


@pytest.fixture
def threaded():
    """`threaded(**changes)`: a controller with a thread of its own, in real time, and its board."""
    made: list[IoController] = []

    def make(*, timer: bool | None = None, on_state=None, **changes) -> tuple[IoController, SimBoard]:
        described = profile(**changes)
        clock = RealClock()
        board = SimBoard(described, clock=clock, timer=timer)
        made.append(IoController(described, lambda: TextLink(described, board.connect), instrument_id="fixture",
                                 on_state=on_state))
        return made[-1], board
    yield make
    for io in made:
        io.close()
