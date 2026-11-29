import json

import numpy as np
import pytest
from click.testing import CliRunner

from hantek_dso2000.cli import main
from hantek_dso2000.waveform import Capture, Trace


def run(*args, fake=True):
    return CliRunner().invoke(main, (["--fake"] if fake else []) + list(args))


def _square(n=400_000, sr=50e6, glitch_at=None):
    i = np.arange(n)
    v = np.where((i % 50_000) < 25_000, 5.0, 0.0)
    if glitch_at is not None:
        k = n // 2 + int(glitch_at * sr)
        v[k:k + 250] = 5.0 - v[k]          # 5 us opposite pulse
    return Capture({1: Trace(1, v, sr, 2.0, 0.0)}, True)


@pytest.fixture
def clean_npz(tmp_path):
    p = tmp_path / "clean.npz"
    _square().save(p)
    return p


@pytest.fixture
def glitch_npz(tmp_path):
    p = tmp_path / "glitch.npz"
    _square(glitch_at=1.2e-3).save(p)
    return p


def test_capture_points_writes_deep_npz(tmp_path):
    p = tmp_path / "rec.npz"
    r = run("capture", "--points", "400k", "--npz", str(p))
    assert r.exit_code == 0, r.output
    assert Capture.load(p).points == 400_000
    assert "400000 pts" in r.stdout


def test_capture_points_progress_on_stderr():
    r = run("capture", "--points", "40k")
    assert r.exit_code == 0, r.output
    assert "100%" in r.stderr and "%" not in r.stdout


def test_capture_json_has_no_progress():
    r = run("--json", "capture", "--points", "40k")
    assert r.exit_code == 0
    assert "%" not in r.stderr
    assert json.loads(r.stdout)["channels"]["ch1"]["points"] == 40_000


@pytest.mark.parametrize("bad", ["5k", "abc", "16M"])
def test_capture_bad_points_exit_2(bad):
    assert run("capture", "--points", bad).exit_code == 2


def test_capture_csv_refuses_deep(tmp_path):
    r = run("capture", "--points", "4M", "--csv", str(tmp_path / "x.csv"))
    assert r.exit_code == 2
    assert "1000000" in r.output


def test_find_clean_live_exit_0():
    r = run("find", "ch1", "pulses", "width_lt=50u")
    assert r.exit_code == 0, r.output
    assert "no pulses" in r.stdout.lower() or "0 events" in r.stdout


def test_find_from_file_with_glitch_exit_1(glitch_npz):
    r = run("find", "ch1", "pulses", "width_lt=50u", "polarity=either", "--from", str(glitch_npz), fake=False)
    assert r.exit_code == 1, r.output
    assert "1.2 ms" in r.stdout and "1 event" in r.stdout


def test_find_from_file_clean_exit_0(clean_npz):
    r = run("find", "ch1", "pulses", "width_lt=50u", "--from", str(clean_npz), fake=False)
    assert r.exit_code == 0, r.output


def test_find_json(glitch_npz):
    r = run("--json", "find", "ch1", "pulses", "width_lt=50u", "polarity=either", "--from", str(glitch_npz),
            fake=False)
    assert r.exit_code == 1
    d = json.loads(r.stdout)
    assert d["count"] == 1 and d["passed"] is False
    assert d["events"][0]["time"] == pytest.approx(1.2e-3, abs=1e-6)


def test_find_gaps_and_captures():
    r = run("find", "ch1", "gaps", "longer_than=2m", "--captures", "2")
    assert r.exit_code == 0, r.output


@pytest.mark.parametrize("argv", [
    ["find", "ch1", "wobbles"],
    ["find", "ch1", "pulses", "colour=red"],
    ["find", "ch1", "pulses"],                       # needs a width limit
    ["find", "ch1", "pulses", "width_lt"],
    ["find", "ch3", "pulses", "width_lt=1m"],
    ["find", "ch2", "pulses", "width_lt=1m", "--from", "nope.npz"],
])
def test_find_errors_exit_2(argv):
    assert run(*argv).exit_code == 2


def test_find_unusable_level_is_a_failure_exit_1():
    r = run("find", "ch1", "pulses", "width_lt=1m", "level=50")
    assert r.exit_code == 1, r.output
    assert "FAIL" in r.stdout


def test_find_disabled_channel_exit_2():
    assert run("find", "ch2", "pulses", "width_lt=1m").exit_code == 2      # fake CH2 starts off


def test_find_from_file_missing_channel_exit_2(clean_npz):
    assert run("find", "ch2", "pulses", "width_lt=1m", "--from", str(clean_npz), fake=False).exit_code == 2


def test_spectrum_peaks_1khz_first():
    r = run("spectrum", "ch1", "--peaks", "3")
    assert r.exit_code == 0, r.output
    first = r.stdout.splitlines()[1]                    # line 0 is the header
    assert "1 kHz" in first or "1.000 kHz" in first or "1e+03" in first
    assert "THD" in r.stdout


def test_spectrum_json_and_csv(tmp_path, clean_npz):
    out = tmp_path / "spec.csv"
    r = run("--json", "spectrum", "ch1", "--window", "flattop", "--unit", "Vrms", "--csv", str(out),
            "--from", str(clean_npz), fake=False)
    assert r.exit_code == 0, r.output
    d = json.loads(r.stdout)
    assert d["unit"] == "Vrms" and d["window"] == "flattop"
    assert d["peaks"][0][0] == pytest.approx(1000, rel=0.01)
    assert d["thd"] > 30
    lines = out.read_text().splitlines()
    assert lines[0] == "freq,Vrms" and len(lines) > 1000


def test_spectrum_bad_window_exit_2():
    assert run("spectrum", "ch1", "--window", "kaiser").exit_code == 2


def test_stats_periods():
    r = run("stats", "ch1", "periods")
    assert r.exit_code == 0, r.output
    assert "mean=1ms" in r.stdout.replace(" ", "") or "mean=1.000ms" in r.stdout.replace(" ", "")


def test_stats_json_all_kinds(clean_npz):
    for what, key in [("periods", "mean"), ("widths", "mean"), ("duty", "mean")]:
        r = run("--json", "stats", "ch1", what, "--from", str(clean_npz), fake=False)
        assert r.exit_code == 0, r.output
        assert key in json.loads(r.stdout)
    r = run("--json", "stats", "ch1", "histogram", "--from", str(clean_npz), fake=False)
    d = json.loads(r.stdout)
    assert sum(d["counts"]) == 400_000


def test_stats_bad_kind_exit_2():
    assert run("stats", "ch1", "wobble").exit_code == 2


def test_from_never_opens_the_scope(clean_npz, monkeypatch):
    from hantek_dso2000 import cli

    def boom(*a, **kw):
        raise AssertionError("opened the scope")

    monkeypatch.setattr(cli.Scope, "open", boom)
    assert run("stats", "ch1", "--from", str(clean_npz), fake=False).exit_code == 0
    assert run("spectrum", "ch1", "--from", str(clean_npz), fake=False).exit_code == 0
    assert run("find", "ch1", "gaps", "longer_than=2m", "--from", str(clean_npz), fake=False).exit_code == 0
