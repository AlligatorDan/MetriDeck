"""Masks: a waveform against a known good one."""
import json
import math
import xml.etree.ElementTree as ET

import numpy as np
import pytest
from click.testing import CliRunner

from metrideck import CheckFailed
from metrideck.cli import main
from metrideck.fake import FakeTransport
from metrideck.mask import _most, compare, load_reference
from metrideck.scope import Scope
from metrideck.waveform import Capture, Trace

RATE = 1e6                                          # 1 µs for each sample
N = 4000


def trace(volts, *, srate=RATE, **kw):
    return Trace(1, np.asarray(volts, dtype=float), srate, kw.pop("vdiv", 1.0), 0.0, **kw)


def square(shift=0.0, *, n=N, edge=1.0, per=1000.0):
    """±2.5 V. `shift` and the edges in samples."""
    at = np.arange(n) - n // 2 + shift
    return 2.5 * np.tanh(np.sin(2 * np.pi * at / per) * per / (2 * np.pi) / edge)


def capture(volts, **kw):
    return Capture({1: trace(volts, **kw)}, True)


# ---- the band
@pytest.mark.parametrize("reach", [1.0, 1.4, 2.0, 2.5, 3.0, 7.3, 20.0])
@pytest.mark.parametrize("rate", [1.0, 0.5, 0.37])              # samples of the reference for each of the capture
def test_the_band_is_the_highest_within_reach(reach, rate):
    values = np.random.default_rng(3).normal(size=300)
    at = np.arange(math.ceil(reach / rate), math.floor((299 - reach) / rate)) * rate
    fine = np.arange(-1, 1.00001, 0.01) * reach
    slow = np.interp(at[:, None] + fine, np.arange(300), values).max(axis=1)
    inside = [max((values[i] for i in range(math.ceil(a - reach), math.floor(a + reach) + 1)), default=-9) for a in at]
    found = _most(values, at, reach)
    assert np.allclose(found, np.maximum(slow, inside))


def test_the_same_waveform_passes_with_all_of_the_tolerance_left():
    result = compare(trace(np.zeros(N)), trace(np.zeros(N)), tol_v=0.1)
    assert result.passed and result.margin == pytest.approx(0.1) and result.reason == "" and result.outside == ()
    assert (result.tol_t, result.start, result.stop) == (1e-6, pytest.approx(-1999e-6), pytest.approx(1998e-6))
    assert result.samples == 3998 and result.samples_outside == 0


def test_the_margin_is_what_is_left_or_missing():
    assert compare(trace(np.full(N, 0.06)), trace(np.zeros(N)), tol_v=0.1).margin == pytest.approx(0.04)
    low = compare(trace(np.full(N, -0.35)), trace(np.zeros(N)), tol_v=0.1)
    assert not low.passed and low.margin == pytest.approx(-0.25) and low.samples_outside == low.samples and low.parts_outside == 1


def test_exactly_at_the_edge_passes():
    assert compare(trace(np.full(N, 0.5)), trace(np.zeros(N)), tol_v=0.5).passed


def test_one_sample_outside_fails_and_is_named():
    volts = square()
    volts[2300] -= 0.5
    result = compare(trace(volts), trace(square()), tol_v=0.15)
    assert not result.passed and result.margin == pytest.approx(-0.35, abs=0.001)
    assert (result.samples_outside, result.parts_outside) == (1, 1)
    part = result.outside[0]
    assert (part.start, part.stop, part.at, part.by) == (pytest.approx(3e-4), pytest.approx(3e-4), pytest.approx(3e-4),
                                                         pytest.approx(0.35, abs=0.001))
    assert result.reason == "outside by up to 350 mV (at 300 us from the trigger): 300 us"


def test_a_trigger_that_differs_by_a_sample_fails_nobody():
    rng = np.random.default_rng(1)
    for _ in range(200):
        new, good = (np.round((square(rng.uniform(0, 1)) + rng.normal(0, 0.02, N)) / 0.04) * 0.04 for _ in range(2))
        assert compare(trace(new, vdiv=10), trace(good, vdiv=10), tol_v=0.15).passed


def test_an_edge_that_comes_late_fails_unless_the_time_allows_it():
    late, good = trace(square(-5)), trace(square())
    assert not compare(late, good, tol_v=0.1, tol_t=3e-6).passed
    assert compare(late, good, tol_v=0.1, tol_t=6e-6).passed


def test_a_missing_pulse_fails():
    volts = square()
    volts[N // 2 + 1000:N // 2 + 1500] = -2.5
    result = compare(trace(volts), trace(square()), tol_v=0.2, tol_t=2e-6)
    assert not result.passed and result.parts_outside == 1 and result.outside[0].start == pytest.approx(1.002e-3, abs=3e-6)


def test_only_so_many_parts_are_listed_and_all_are_counted():
    volts = np.zeros(N)
    volts[1::4] = 1.0
    result = compare(trace(volts), trace(np.zeros(N)), tol_v=0.1)
    assert len(result.outside) == 100 and result.parts_outside == 1000 == result.samples_outside
    assert result.reason.endswith("and 997 more")


# ---- laid over each other at the trigger
def test_the_trigger_is_what_counts_and_not_the_first_sample():
    good, new = square(), square()[500:]
    assert compare(trace(new, trigger_offset=N // 2 - 500), trace(good), tol_v=0.1, start=-1e-3, stop=1.9e-3).passed
    assert not compare(trace(new, trigger_offset=N // 2 - 400), trace(good), tol_v=0.1, start=-1e-3, stop=1.8e-3).passed


def test_a_capture_with_more_samples_for_the_same_time():
    fine = trace(square(n=4 * N, per=4000.0, edge=4.0), srate=4 * RATE)
    result = compare(fine, trace(square()), tol_v=0.1)
    assert result.passed and result.tol_t == 1e-6
    fine.volts[9001] += 1
    assert compare(fine, trace(square()), tol_v=0.1).outside[0].at == pytest.approx(1001 / (4 * RATE))


def test_a_part_can_be_judged_alone():
    volts = square()
    volts[2300] += 1
    assert compare(trace(volts), trace(square()), tol_v=0.1, start=-1e-3, stop=2.5e-4).passed
    result = compare(trace(volts), trace(square()), tol_v=0.1, start=3e-4, stop=3e-4)
    assert not result.passed and result.samples == 1


def test_what_is_beyond_the_reference_is_not_judged_and_the_result_says_so():
    volts = np.zeros(3 * N)
    volts[100] = 5
    result = compare(trace(volts), trace(np.zeros(N)), tol_v=0.1)
    assert result.passed and (result.start, result.stop) == (pytest.approx(-1999e-6), pytest.approx(1998e-6))


# ---- no verdict, or none that is good
@pytest.mark.parametrize("kw, said", [
    (dict(tol_v=-0.1), "tol_v has to be a number from 0"), (dict(tol_v=math.nan), "tol_v"), (dict(tol_v=math.inf), "tol_v"),
    (dict(tol_v=0.1, tol_t=0.9e-6), "at least one sample"), (dict(tol_v=0.1, tol_t=math.nan), "tol_t"),
    (dict(tol_v=0.1, start=-1), "start is -1 s"), (dict(tol_v=0.1, stop=1), "stop is 1 s"), (dict(tol_v=0.1, stop=math.nan), "stop is nan"),
    (dict(tol_v=0.1, start=1e-4, stop=-1e-4), "is after stop"), (dict(tol_v=0.1, tol_t=1), "too short"),
    (dict(tol_v=0.1, start=1.2e-6, stop=1.8e-6), "no sample between")])
def test_what_makes_no_sense_is_refused(kw, said):
    with pytest.raises(ValueError, match=said):
        compare(trace(square()), trace(square()), **kw)


def test_a_capture_that_does_not_cover_the_reference_is_no_pass():
    with pytest.raises(ValueError, match="does not cover"):
        compare(trace(square()[500:3500]), trace(square()), tol_v=0.1)


def test_a_capture_with_fewer_samples_could_miss_something():
    with pytest.raises(ValueError, match="could miss what the reference shows"):
        compare(trace(square(), srate=RATE / 2), trace(square()), tol_v=0.1)


def test_another_unit():
    with pytest.raises(ValueError, match="in A and the reference in V"):
        compare(trace(square(), unit="A"), trace(square()), tol_v=0.1)


def test_a_reference_has_to_be_beyond_doubt():
    gap = square()
    gap[1000:1003] = np.nan
    for volts, said in ((gap, "gap at -1 ms"), (np.full(N, np.nan), "no valid samples"), (np.clip(square() * 9, -5.12, 5.08), "clipped")):
        with pytest.raises(ValueError, match=said):
            compare(trace(square()), trace(volts), tol_v=0.1)


def test_a_reference_without_values_at_its_ends_judges_what_it_has():
    good = square()
    good[:100] = good[-50:] = np.nan
    result = compare(trace(square()), trace(good), tol_v=0.1)
    assert result.passed and (result.start, result.stop) == (pytest.approx(-1899e-6), pytest.approx(1948e-6))


def test_a_clipped_waveform_never_passes():
    volts = np.zeros(N)
    volts[5] = 127 / 25
    result = compare(trace(volts), trace(np.zeros(N)), tol_v=100)
    assert not result.passed and result.margin is None and "clipped" in result.reason


def test_samples_without_a_value_never_pass():
    volts = square()
    volts[2500] = np.nan
    result = compare(trace(volts), trace(square()), tol_v=0.1)
    assert not result.passed and result.margin is None and "no valid samples at 500 us" in result.reason
    assert result.samples_outside == 1 and "nan" not in result.svg().lower()


def test_a_min_max_capture_is_judged_by_its_extremes_and_not_by_their_middle():
    zero = np.zeros(N)
    good = trace(zero, envelope=(zero - 0.1, zero + 0.1))
    assert compare(good, good, tol_v=0.05).margin == pytest.approx(0.05)
    high = zero + 0.1
    high[700] = 0.4
    result = compare(trace(zero, envelope=(zero - 0.1, high)), good, tol_v=0.05)
    assert not result.passed and result.margin == pytest.approx(-0.25) and result.samples_outside == 1


# ---- the reference
def test_a_reference_is_a_trace_a_capture_or_a_file(tmp_path):
    good = capture(square())
    good.save(tmp_path / "golden.npz")
    for reference in (good.ch1, good, tmp_path / "golden.npz", str(tmp_path / "golden.npz")):
        assert trace(square()).mask(reference, tol_v=0.1).passed


def test_a_reference_that_is_not_there(tmp_path):
    (tmp_path / "bad.npz").write_bytes(b"PK nothing")
    for reference, said in ((tmp_path / "no.npz", "there is no reference"), (tmp_path / "bad.npz", "cannot be read"),
                            (capture(square()), "CH2 was not captured")):
        with pytest.raises(ValueError, match=said):
            load_reference(reference, 2)


# ---- the picture
def test_the_picture_is_a_file_of_its_own_and_marks_what_is_outside():
    volts = square()
    volts[2300] -= 0.5
    root = ET.fromstring(compare(trace(volts), trace(square()), tol_v=0.15).svg("board <7>"))
    texts = ["".join(t.itertext()) for t in root.iter("{http://www.w3.org/2000/svg}text")]
    assert texts[0].startswith("board <7>: FAIL, outside by up to 350 mV") and \
        texts[1] == "Mask: ± 150 mV, ± 1 µs. Outside: 1 of 3998 samples, in 1 part"
    crosses = [p for p in root.iter("{http://www.w3.org/2000/svg}path") if "l10 10m0 -10l-10 10" in p.get("d")]
    assert len(crosses) == 1
    assert "PASS, margin 150 mV" in compare(trace(square()), trace(square()), tol_v=0.15).svg()


def test_a_deep_capture_makes_a_small_picture_with_its_glitch():
    volts = np.zeros(1_000_000)
    volts[654_321] = 2
    svg = compare(trace(volts), trace(np.zeros(1_000_000)), tol_v=0.1).svg()
    assert len(svg) < 150_000 and svg.count("l10 10m0 -10l-10 10") == 1


# ---- on a scope
@pytest.fixture
def scope():
    s = Scope(FakeTransport())
    s.timebase.scale = 500e-6
    s.ch1.set(enabled=True, scale=2, offset=0)
    s.ch2.set(enabled=True, scale=0.5, offset=0)
    return s


def test_a_scope_checks_a_fresh_capture(scope, tmp_path):
    scope.capture().save(tmp_path / "golden.npz")
    result = scope.check_mask(1, tmp_path / "golden.npz", tol_v=0.5)
    assert result.passed and (result.channel, result.item) == (1, "mask margin") and 0 < result.value <= 0.5
    scope.transport.glitches = [(1.25e-3, 10e-6)]
    with pytest.raises(CheckFailed, match="outside by up to") as e:
        scope.check_mask(1, tmp_path / "golden.npz", tol_v=0.5)
    assert e.value.value == scope.last_mask.margin < 0 and scope.last_mask.outside[0].at == pytest.approx(1.25e-3, abs=1e-5)
    assert ("trigger is on auto" in e.value.reason) is (scope.trigger.sweep == "auto")


def test_a_scope_without_a_signal_or_reference(scope, tmp_path, monkeypatch):
    scope.capture().save(tmp_path / "golden.npz")
    with pytest.raises(ValueError, match="there is no reference"):
        scope.check_mask(1, tmp_path / "silver.npz", tol_v=0.5)
    with pytest.raises(ValueError, match="does not cover|could miss"):
        scope.timebase.scale = 200e-6
        scope.check_mask(1, tmp_path / "golden.npz", tol_v=0.5)
    scope.timebase.scale = 500e-6
    scope.trigger.sweep = "normal"
    monkeypatch.setattr(scope.transport, "channel_has_signal", lambda _ch: False)
    with pytest.raises(CheckFailed, match="no trigger") as e:
        scope.check_mask(1, tmp_path / "golden.npz", tol_v=0.5, timeout_s=0.1)
    assert e.value.value is None and scope.last_mask is None


# ---- the command
def run(*args):
    return CliRunner().invoke(main, [str(a) for a in args])


@pytest.fixture
def files(tmp_path):
    bad = square()
    bad[2300] -= 0.5
    for name, volts in (("golden", square()), ("good", square(0.5)), ("bad", bad)):
        capture(volts).save(tmp_path / f"{name}.npz")
    Capture({1: trace(square()), 2: trace(bad)}, True).save(tmp_path / "two.npz")
    return tmp_path


def test_the_command_says_pass_and_fail(files):
    good = run("mask", files / "good.npz", "--reference", files / "golden.npz", "--tol-v", "150m")
    assert good.exit_code == 0 and good.output.startswith("PASS  CH1: margin "), good.output
    bad = run("mask", files / "bad.npz", "--reference", files / "golden.npz", "--tol-v", "150m", "--tol-t", "1u", "--svg", files / "bad.svg")
    assert bad.exit_code == 1 and bad.output.startswith("FAIL  CH1: outside by up to 350 mV (at 300 us"), bad.output
    ET.parse(files / "bad.svg")


def test_the_command_in_json(files):
    done = run("--json", "mask", files / "bad.npz", "--reference", files / "golden.npz", "--tol-v", "150m")
    data = json.loads(done.output)
    assert done.exit_code == 1 and data["passed"] is False and data["margin"] == pytest.approx(-0.35, abs=0.001)
    assert data["outside"] == [{"start": pytest.approx(3e-4), "stop": pytest.approx(3e-4), "by": pytest.approx(0.35, abs=0.001),
                                "at": pytest.approx(3e-4)}]


def test_the_command_judges_a_part_and_another_channel(files):
    args = ("mask", files / "two.npz", "--reference", files / "golden.npz", "--tol-v", "0.1", "--ch", "ch2", "--reference-ch", "A")
    assert run(*args).exit_code == 1
    assert run(*args, "--from", "-1m", "--to", "200u").exit_code == 0


@pytest.mark.parametrize("args, said", [
    (("two.npz",), "say which with --ch"), (("two.npz", "--ch", "3"), "no channel 3"), (("good.npz", "--ch", "x"), "not 'x'"),
    (("no.npz",), "no saved record"), (("good.npz", "--tol-t", "1n"), "at least one sample"), (("good.npz", "--to", "soon"), "not a number"),
    (("good.npz", "--reference-ch", "2"), "CH2 was not captured")])
def test_what_the_command_cannot_compare_is_an_error_and_no_verdict(files, args, said):
    done = run("mask", files / args[0], *args[1:], "--reference", files / "golden.npz", "--tol-v", "0.1", "--captures-dir", files)
    assert done.exit_code == 2 and said in done.output and "PASS" not in done.output and "FAIL" not in done.output, done.output


def test_the_command_finds_captures_of_the_library_by_name(files):
    assert run("mask", "GOOD", "--reference", "golden", "--tol-v", "0.2", "--captures-dir", files).exit_code == 0
