"""An import that has to guess, or leaves something out, says so; one that cannot know refuses."""
from __future__ import annotations

from datetime import datetime

import numpy as np
import pytest
import yaml

from metrideck.cli_fluke import write_fluke_csv
from metrideck.importers import ImportFormatError, import_capture
from metrideck.waveform import Capture, Trace
from metrideck.yamlio import UniqueKeyLoader


def _csv(tmp_path, text, name="a.csv"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return import_capture(path)


def _rows(header, *columns, n=5):
    return "\n".join([header, *(",".join([f"{i * 1e-3:.6f}", *(str(c + i) for c in columns)]) for i in range(n))]) + "\n"


def test_a_repeated_channel_is_renumbered_and_said(tmp_path):
    got = _csv(tmp_path, _rows("Time (s),CH1 (V),CH1 (V)", 1, 10))
    assert sorted(got.capture.traces) == [1, 2]
    assert any("CH1" in n and "more than once" in n and "CH2" in n for n in got.notes)
    assert "more than once" in got.settings["Import notes"]


@pytest.mark.parametrize("header", ["Time (s),CH1 (furlong),CH2 (V)", "Time (s),CH1 [furlong],CH2 [V]"])
def test_an_unknown_unit_is_kept_as_written(tmp_path, header):
    got = _csv(tmp_path, _rows(header, 1, 2))
    assert got.capture.traces[1].unit == "furlong" and got.capture.traces[1].volts[0] == 1.0
    assert got.capture.traces[2].unit == "V"
    assert [n for n in got.notes if "furlong" in n]


@pytest.mark.parametrize("remark", ["raw", "avg", "10x", "filtered", "probe 1"])
def test_a_remark_is_no_unit(tmp_path, remark):
    got = _csv(tmp_path, _rows(f"Time (s),CH1 ({remark})", 1))
    assert got.capture.traces[1].unit == "V" and not got.notes


@pytest.mark.parametrize("unit, factor, base", [("Vpp", 1, "V"), ("mVdc", 1e-3, "V"), ("mV rms", 1e-3, "V"), ("Aac", 1, "A")])
def test_a_coupling_behind_the_unit_is_understood(tmp_path, unit, factor, base):
    trace = _csv(tmp_path, _rows(f"Time (s),CH1 ({unit})", 4)).capture.traces[1]
    assert trace.unit == base and trace.volts[0] == pytest.approx(4 * factor)


def test_letters_are_names_of_channels(tmp_path):
    got = _csv(tmp_path, _rows("Time (s),A,B", 1, 2))
    assert {t.unit for t in got.capture.traces.values()} == {"V"}
    lone = _csv(tmp_path, _rows("Time (s),A", 1), "lone.csv")
    assert lone.capture.traces[1].unit == "A" and any("amperes" in n for n in lone.notes)


def test_a_first_row_without_a_time_is_refused(tmp_path):
    with pytest.raises(ImportFormatError, match="time"):
        _csv(tmp_path, "Time (s),CH1 (V)\n,5\n0.001,1\n0.002,2\n0.003,3\n")


def test_the_time_of_the_file_is_said_to_be_that(tmp_path):
    assert "file" in _csv(tmp_path, _rows("Time (s),CH1 (V)", 1)).settings["Capture time"]


@pytest.mark.parametrize("letters, envelope", [("A", False), ("AB", False), ("AB", True), ("ABCD", True)])
def test_the_fluke_csv_comes_back_as_it_was(tmp_path, letters, envelope):
    traces = {}
    for i, _ in enumerate(letters, 1):
        n = 40 + 10 * i                                     # every input has its own length and its own rate
        volts = np.round(np.sin(np.arange(n) / 5) * i, 4)
        traces[i] = Trace(channel=i, volts=volts, srate=1e4 * i, vdiv=1.0, offset=0.0, trigger_offset=7,
                          unit="A" if i == 2 else "V", envelope=(volts - 0.5, volts + 0.5) if envelope else None)
    path = tmp_path / "fluke.csv"
    write_fluke_csv(Capture(traces=traces, triggered=True, timestamp=datetime.now().astimezone(), fresh=None), path,
                    tuple("ABCD"))
    got = import_capture(path).capture.traces
    assert sorted(got) == sorted(traces)
    for ch, trace in traces.items():
        assert got[ch].unit == trace.unit
        np.testing.assert_allclose(got[ch].volts, trace.volts, atol=1e-6)
        np.testing.assert_allclose(got[ch].time_from_trigger, trace.time_from_trigger, atol=1e-9)
        assert (got[ch].envelope is not None) == envelope
        if envelope:
            np.testing.assert_allclose(got[ch].envelope[0], trace.envelope[0], atol=1e-5)
            np.testing.assert_allclose(got[ch].envelope[1], trace.envelope[1], atol=1e-5)


def test_the_command_prints_the_notes(tmp_path):
    from click.testing import CliRunner

    from metrideck.cli import main
    path = tmp_path / "twice.csv"
    path.write_text(_rows("Time (s),CH1 (V),CH1 (V)", 1, 10), encoding="utf-8")
    got = CliRunner().invoke(main, ["import", str(path), "--captures-dir", str(tmp_path / "lib")])
    assert got.exit_code == 0 and "note: " in got.output and "more than once" in got.output


@pytest.mark.parametrize("text", ["a: {<<: {x: 1, x: 2}, y: 3}", "a: {<<: [{x: 1}, {z: 1, z: 2}]}", "a: 1\na: 2"])
def test_a_repeated_key_is_refused_also_in_a_merge(text):
    with pytest.raises(yaml.YAMLError, match="twice"):
        yaml.load(text, Loader=UniqueKeyLoader)
