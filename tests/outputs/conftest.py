from __future__ import annotations

import pytest

from .rig import LOAD, Bench, Raw


def _open(cls, *model):
    b = cls(*model)
    yield b
    b.engine.close()


@pytest.fixture
def bench():
    """A supply whose programs acknowledge every ON that a call returns."""
    yield from _open(Bench)


@pytest.fixture
def load():
    yield from _open(Bench, LOAD)


@pytest.fixture
def raw():
    """A supply and the engine alone: nobody acknowledges an ON unless the test does."""
    yield from _open(Raw)


@pytest.fixture
def raw_load():
    yield from _open(Raw, LOAD)
