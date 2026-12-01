"""The logic of the hardware setup round trip (tests/hardware/test_fluke123_hw.py), run against the simulator.

The hardware test sends the owner's setup block to the real meter, and every PS changes the meter's nodes 17
and 27, so it must not send the block again when the first load already worked. Here the hardware test's own
function runs on a simulated meter; nothing here touches a serial port."""
import importlib.util
import time
from importlib.resources import files
from pathlib import Path

import pytest

from freescope.instruments.fluke import Fluke123

SIM = files("freescope.instruments.fluke") / "sim_data/123"
OTHER = (SIM / "qs_trend.bin").read_bytes()
HARDWARE_TESTS = Path(__file__).resolve().parents[1] / "hardware" / "test_fluke123_hw.py"


class SimClock:
    def __init__(self):
        self.now = 1000.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    sim = SimClock()
    monkeypatch.setattr(time, "sleep", sim.sleep)
    monkeypatch.setattr(time, "monotonic", sim.monotonic)


@pytest.fixture
def hardware(monkeypatch):
    monkeypatch.setenv("FREESCOPE_FLUKE_PORT", "FAKE")      # only so that the module does not skip itself
    spec = importlib.util.spec_from_file_location("fluke123_hardware_tests", HARDWARE_TESTS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def meter():
    with Fluke123.open(None, fake=True) as model:
        port = model._link._port
        default_setup = model.default_setup

        def go_to_defaults():
            default_setup()
            port.setup = OTHER                              # what the meter's own defaults look like

        model.default_setup = go_to_defaults
        yield model


def block_loads(meter):
    return meter._link._port.log.count("PS")


def run_roundtrip(hardware, meter, tmp_path):
    notes = []
    hardware.test_hw_setup_save_restore_roundtrip(meter, tmp_path, notes.append)
    return notes


def test_a_verified_load_is_not_sent_again(hardware, meter, tmp_path):
    run_roundtrip(hardware, meter, tmp_path)
    assert block_loads(meter) == 1


def test_a_load_whose_outcome_is_unknown_is_not_repeated_when_the_meter_has_the_setup(hardware, meter, tmp_path,
                                                                                     monkeypatch):
    real = meter.load_setup

    def lost_answer(path):
        real(path)                                          # the meter took it ...
        raise RuntimeError("the cable was pulled")          # ... but the host did not hear

    monkeypatch.setattr(meter, "load_setup", lost_answer)
    with pytest.raises(RuntimeError, match="cable"):
        run_roundtrip(hardware, meter, tmp_path)
    assert block_loads(meter) == 1


def test_a_load_that_did_not_happen_is_made_once_more(hardware, meter, tmp_path, monkeypatch):
    real, calls = meter.load_setup, []

    def first_fails(path):
        calls.append(path)
        if len(calls) == 1:
            raise ValueError("refused before anything was sent")
        real(path)

    monkeypatch.setattr(meter, "load_setup", first_fails)
    with pytest.raises(ValueError, match="refused"):
        run_roundtrip(hardware, meter, tmp_path)
    assert len(calls) == 2 and block_loads(meter) == 1
    assert meter._link._port.setup != OTHER                 # the owner's setup is back


@pytest.mark.parametrize("first_load", ["worked", "unheard", "never sent"])
def test_an_unreadable_meter_is_not_sent_the_block_again(hardware, meter, tmp_path, monkeypatch, first_load):
    """With QS unanswered nobody knows whether the meter holds the owner's setup, and every PS changes nodes 17
    and 27: the block stays unsent, and the saved file is named for a manual load. (The first load: accepted and
    answered, accepted but the answer was lost, or refused before anything was sent.)"""
    real_setup, real_load = meter.setup, meter.load_setup
    state = {"loads": 0}

    def load(path):
        state["loads"] += 1
        if first_load == "never sent" and state["loads"] == 1:
            raise ValueError("refused before anything was sent")
        real_load(path)
        if first_load == "unheard" and state["loads"] == 1:
            raise RuntimeError("the cable was pulled")

    def setup(*args):
        if state["loads"] >= 1:
            raise RuntimeError("QS unanswered")
        return real_setup(*args)

    monkeypatch.setattr(meter, "load_setup", load)
    monkeypatch.setattr(meter, "setup", setup)
    notes = []
    with pytest.raises((RuntimeError, ValueError)):
        hardware.test_hw_setup_save_restore_roundtrip(meter, tmp_path, notes.append)
    assert state["loads"] == 1 and block_loads(meter) == (0 if first_load == "never sent" else 1)
    saved = next(path for path in tmp_path.iterdir() if path.name.startswith("fluke123-owner-setup"))
    assert any("MAY NOT BE RESTORED" in note and "setup load" in note and str(saved) in note for note in notes)


def test_a_failed_restore_says_how_to_do_it_by_hand(hardware, meter, tmp_path, monkeypatch):
    notes = []

    def never(path):
        raise RuntimeError("the meter is gone")

    monkeypatch.setattr(meter, "load_setup", never)
    with pytest.raises(RuntimeError):
        hardware.test_hw_setup_save_restore_roundtrip(meter, tmp_path, notes.append)
    assert any("MAY NOT BE RESTORED" in note and "setup load" in note for note in notes)


def test_the_meter_at_its_defaults_skips_without_a_second_load(hardware, meter, tmp_path, monkeypatch):
    meter.default_setup = lambda: None                      # DS changes nothing: already at the defaults
    with pytest.raises(pytest.skip.Exception):
        run_roundtrip(hardware, meter, tmp_path)
    assert block_loads(meter) == 0
