"""Whoever looks at the service sees which script has an instrument."""
from __future__ import annotations

import sys

import pytest

import metrideck
from metrideck import open_instrument
from metrideck.auxio.driver import open_io_driver

from .test_bench_safe import Bench


@pytest.fixture
def bench(make_io, monkeypatch):
    monkeypatch.setattr(sys, "argv", [r"C:\bench\ripple_test.py"])
    b = Bench(make_io)
    yield b
    b.close()


def names(bench: Bench) -> dict[str, str]:
    return {c["instrument"]: c["name"] for c in bench.rig.service.status_v2()["clients"]}


def test_a_script_is_seen_under_its_file_name(bench):
    with open_instrument("psu1"), open_instrument("fixture"):
        assert names(bench) == {"psu1": "ripple_test.py", "fixture": "ripple_test.py"}


def test_a_name_that_is_given_is_kept(bench):
    with open_io_driver(bench.rig.io.profile, "COM7", instrument_id="fixture", name="soak"):
        assert names(bench) == {"fixture": "soak"}


def test_a_safe_state_says_which_script_it_was(bench):
    metrideck.bench_safe_state()
    assert "ripple_test.py" in bench.rig.io.view().note
