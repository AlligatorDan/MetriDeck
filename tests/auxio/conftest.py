from __future__ import annotations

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


@pytest.fixture
def threaded():
    """`threaded(**changes)`: a controller with a thread of its own, in real time, and its board."""
    made: list[IoController] = []

    def make(*, timer: bool | None = None, **changes) -> tuple[IoController, SimBoard]:
        described = profile(**changes)
        clock = RealClock()
        board = SimBoard(described, clock=clock, timer=timer)
        made.append(IoController(described, lambda: TextLink(described, board.connect), instrument_id="fixture"))
        return made[-1], board
    yield make
    for io in made:
        io.close()
