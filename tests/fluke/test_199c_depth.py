"""A 199C capture with glitch detect off (up to 3,000 samples per input), and partial sweeps: from about 100 ms/div
the meter sends the sweep it is drawing (hardware-notes 199C-7). A partial trace is kept and labelled; held inputs
of different lengths are cut to the shorter; running inputs of different lengths are refused with the reason.
Every test drives the simulated 199C with the replies recorded on the 2026-12-17 bench."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from metrideck.errors import ProtocolError
from metrideck.instruments.fluke import sim199c
from metrideck.instruments.fluke.codec import decode_admin, decode_samples, edit_setup, parse_setup, split_waveform
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter
from metrideck.instruments.fluke.setup_map_199c import WRITABLE_199C

_FIXTURES = Path(__file__).parent / "fixtures" / "199c"
_SIM_190 = Path(__file__).parents[2] / "src" / "metrideck" / "instruments" / "fluke" / "sim_data" / "190-2ch"


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    """The link paces its characters and waits out a meter's settling with `time.sleep`: no test needs the wait."""
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def fixture(name: str) -> bytes:
    return (_FIXTURES / name).read_bytes()


@pytest.fixture
def link():
    return sim199c.fake_link(mode="scope")


@pytest.fixture
def port(link):
    return link._port


@pytest.fixture
def meter(link):
    return FlukeScopeMeter(link)


def test_a_glitch_off_capture_is_2400_plain_samples_per_input(meter, port):
    port.setup = edit_setup(port.setup, {35: b"\x00"})
    capture, settings = meter.capture("AB")
    assert [len(capture.traces[ch].volts) for ch in (1, 2)] == [2400, 2400]
    assert capture.traces[1].envelope is None and settings["Acquisition"] == "normal"
    assert "Fluke partial sweep" not in settings


def test_a_partial_sweep_of_one_input_is_kept_and_labelled(meter, port):
    port.setup, port.traces = fixture("qs_normal_100ms.bin"), {10: fixture("qw10_partial_100ms.bin")}
    capture, settings = meter.capture("A")
    assert len(capture.traces[1].volts) == 813
    assert settings["Fluke partial sweep"] == "813 of 2400 samples (406.5 ms of 1.2 s)"


def test_held_inputs_of_different_lengths_are_cut_to_the_shorter(meter, port):
    port.setup = fixture("qs_ontrigger_100ms.bin")
    port.traces = {10: fixture("qw10_held_100ms.bin"), 20: fixture("qw20_held_100ms.bin")}
    port.in_hold = True
    capture, settings = meter.capture("AB")
    assert [len(capture.traces[ch].volts) for ch in (1, 2)] == [645, 645]
    assert settings["Fluke partial sweep"] == "645 of 2400 samples (322.5 ms of 1.2 s)"


def test_running_inputs_of_different_lengths_are_refused_with_the_reason(meter, port):
    port.setup = fixture("qs_ontrigger_100ms.bin")
    port.traces = {10: fixture("qw10_held_100ms.bin"), 20: fixture("qw20_held_100ms.bin")}
    with pytest.raises(ProtocolError, match="came from different sweeps"):
        meter.capture("AB")


@pytest.mark.parametrize("setup, trace", [                       # Review Focus 4
    ("qs_scope_200us.bin", "qw10_scope.bin"),                    # 300 pairs
    ("qs_normal_200us.bin", "qw10_normal_200us.bin"),            # 2,400
])
def test_a_whole_trace_is_never_labelled_partial(meter, port, setup, trace):
    port.setup, port.traces = fixture(setup), {10: fixture(trace)}
    assert "Fluke partial sweep" not in meter.capture("A")[1]


@pytest.mark.parametrize("timebase, trace", [                    # Review Focus 4: the other recorded counts
    ("100 ns/div", "qw10_normal_100ns.bin"),                     # 3,000
    ("200 ns/div", "qw10_normal_200ns.bin"),                     # 1,200
    ("10 µs/div", "qw10_normal_10us.bin"),                       # 2,400
])
def test_whole_traces_at_other_timebases_are_not_partial(meter, port, timebase, trace):
    setup = fixture("qs_normal_200us.bin")
    nodes = {node.id: node.data for node in parse_setup(setup)}
    port.setup = edit_setup(setup, WRITABLE_199C["Timebase"].encode(timebase, nodes))
    port.traces = {10: fixture(trace)}
    capture, settings = meter.capture("A")
    assert settings["Timebase"] == timebase
    assert "Fluke partial sweep" not in settings


def test_a_replayed_screen_is_a_whole_300_pair_trace(meter, port):
    port.setup = edit_setup(port.setup, {35: b"\x00"})
    meter.replay(-1)
    capture, settings = meter.capture("A")
    assert len(capture.traces[1].volts) == 300 and capture.traces[1].envelope is not None
    assert "Fluke partial sweep" not in settings


def test_the_recorded_190_2ch_scope_trace_is_a_whole_sweep():
    """The 190-2ch shares the partial-sweep rule only if its own recorded scope trace reads as a whole sweep."""
    from metrideck.instruments.fluke.setup_map_190 import screen_seconds_190
    admin_raw, sample_raw = split_waveform((_SIM_190 / "qw10_scope.bin").read_bytes(), framing="190",
                                           parts=("administration", "sample"))
    admin, block = decode_admin(admin_raw, framing="190"), decode_samples(sample_raw, framing="190")
    steps = block.values.size // (2 if block.minmax else 1)
    screen_s = screen_seconds_190((_SIM_190 / "qs_scope.bin").read_bytes())
    assert screen_s is not None
    assert round(screen_s / admin.x_resolution) == steps
