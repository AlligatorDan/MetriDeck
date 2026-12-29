"""Scope files and stored captures that would have been read wrong are read right or refused."""
from __future__ import annotations

import struct

import numpy as np
import pytest

from metrideck.importers import ImportFormatError, build_rigol_rg01_bin, build_tek_wfm003, import_capture
from metrideck.instruments.scpi_scopes.siglent_hd import WAVEDESC_LEN, WaveDesc, pack_wavedesc
from metrideck.storage import load_capture_data, save_capture_data
from metrideck.waveform import Capture, Trace

from test_binary_import_real_layouts import RAMP, _lecroy, _write


# ---- Siglent -------------------------------------------------------------------------------------------------------
def _siglent(*, blocks=None, between=b"", unit=b"", after=b"", points=1000) -> bytes:
    desc = WaveDesc(1, 0, points, 0, 1, 1.0, 0.0, 7680.0, 12, 1e-6, 0.0, 1.0)
    head = bytearray(pack_wavedesc(desc))
    assert len(head) == WAVEDESC_LEN
    if blocks is not None:
        struct.pack_into("<6i", head, 36, *blocks)
    if unit:
        head[196:196 + len(unit)] = unit
    return bytes(head) + between + np.round(RAMP * 7680).astype("<i2").tobytes() + after


def test_what_stands_before_siglents_samples_is_no_sample(tmp_path):
    raw = _siglent(blocks=(346, 10, 0, 0, 0, 0), between=b"user notes")
    np.testing.assert_allclose(import_capture(_write(tmp_path, raw)).capture.ch1.volts, RAMP, atol=1e-3)


def test_a_line_end_after_the_samples(tmp_path):
    np.testing.assert_allclose(import_capture(_write(tmp_path, _siglent(after=b"\n"))).capture.ch1.volts, RAMP, atol=1e-3)


@pytest.mark.parametrize("blocks", [(346, -10, 0, 0, 0, 0), (100, 0, 0, 0, 0, 0), (346, 9_999_999, 0, 0, 0, 0)])
def test_block_sizes_that_do_not_fit_the_file(tmp_path, blocks):
    with pytest.raises(ImportFormatError, match="block sizes"):
        import_capture(_write(tmp_path, _siglent(blocks=blocks)))


def test_amperes_are_not_volts(tmp_path):
    assert import_capture(_write(tmp_path, _siglent(unit=b"A"))).capture.ch1.unit == "A"
    with pytest.raises(ImportFormatError, match="vertical unit"):
        import_capture(_write(tmp_path, _siglent(unit=b"mV")))


# ---- LeCroy --------------------------------------------------------------------------------------------------------
def _patched(raw: bytes, fmt: str, at: int, value) -> bytes:
    out = bytearray(raw)
    struct.pack_into(fmt, out, at, value)
    return bytes(out)


def test_an_unknown_lecroy_sample_type_is_refused(tmp_path):
    with pytest.raises(ImportFormatError, match="sample type 2"):
        import_capture(_write(tmp_path, _patched(_lecroy([0, 1, 2, 3]), "<H", 32, 2), "scope.trc"))


def test_a_lecroy_block_that_is_shorter_than_its_points(tmp_path):
    """The rest would be read from whatever follows."""
    with pytest.raises(ImportFormatError, match="too short"):
        import_capture(_write(tmp_path, _patched(_lecroy([0, 1, 2, 3]), "<i", 60, 4), "scope.trc"))


# ---- Rigol and Tektronix ------------------------------------------------------------------------------------------------
def _rigol(tmp_path, **changes):
    raw = bytearray(build_rigol_rg01_bin({1: RAMP}, srate=1e6))
    for fmt, at, value in changes.get("put", ()):
        struct.pack_into(fmt, raw, at, value)
    if label := changes.get("label"):
        raw[16 + 112:16 + 128] = label.ljust(16, b"\0")
    return _write(tmp_path, bytes(raw))


def _x_units_at(raw: bytes) -> int:
    """After the file header (16 bytes): <IIIIIfddd, then the X and the Y unit."""
    return 16 + struct.calcsize("<IIIIIfddd")


@pytest.mark.parametrize("unit, word", [(1, "V"), (6, "Hz")])
def test_a_rigol_spectrum_or_xy_plot_is_no_waveform(tmp_path, unit, word):
    path = _rigol(tmp_path, put=[("<I", _x_units_at(b""), unit)])
    with pytest.raises(ImportFormatError, match=f"not over time.*{word}"):
        import_capture(path)


def test_a_rigol_waveform_with_fewer_samples_than_it_says(tmp_path):
    points = 16 + 12                                    # the fourth number of the header
    raw = _rigol(tmp_path).read_bytes()
    assert struct.unpack_from("<I", raw, points)[0] == 1000
    with pytest.raises(ImportFormatError, match="1000 of 2000 samples"):
        import_capture(_rigol(tmp_path, put=[("<I", points, 2000)]))


@pytest.mark.parametrize("label, channel", [(b"CHAN2", 2), (b"CH0", 1), (b"MATH1", 1), (b"Arch3", 1)])
def test_a_channel_number_is_only_taken_from_a_channel(tmp_path, label, channel):
    assert set(import_capture(_rigol(tmp_path, label=label)).capture.traces) == {channel}


@pytest.mark.parametrize("label, channel", [("CH2", 2), ("CH8", 8), ("CH12", 12)])
def test_a_tektronix_scope_with_more_than_four_channels(tmp_path, label, channel):
    """CH12 used to be channel 1."""
    path = _write(tmp_path, build_tek_wfm003(RAMP, srate=1e6, label=label), "scope.wfm")
    assert set(import_capture(path).capture.traces) == {channel}


# ---- stored captures ------------------------------------------------------------------------------------------------
@pytest.fixture(params=["npz", "parquet", "hdf5"])
def stored(request, tmp_path):
    pytest.importorskip({"npz": "numpy", "parquet": "pyarrow", "hdf5": "h5py"}[request.param])
    capture = Capture(traces={1: Trace(1, np.arange(100.0), 1e6, 1.0, 0.0)}, triggered=True)
    return save_capture_data(capture, tmp_path / f"c.{request.param}", fmt=request.param)[0]


@pytest.mark.parametrize("part", [{"start": -10}, {"stop": -1}, {"start": -5, "stop": 10}])
def test_a_part_from_the_end_is_refused_and_not_another_part(stored, part):
    with pytest.raises(ValueError, match="from the beginning"):
        load_capture_data(stored, **part)


def test_a_part_and_an_empty_part(stored):
    assert list(load_capture_data(stored, start=10, stop=13).ch1.volts) == [10, 11, 12]
    assert len(load_capture_data(stored, start=100, stop=200).ch1.volts) == 0


def test_a_parquet_capture_without_one_of_its_columns_is_damaged(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    traces = {n: Trace(n, np.arange(10.0), 1e6, 1.0, 0.0) for n in (1, 2)}
    path = save_capture_data(Capture(traces=traces, triggered=True), tmp_path / "c.parquet", fmt="parquet")[0]
    table = pq.read_table(path)
    pq.write_table(table.drop_columns(["ch2_volts"]), path)
    with pytest.raises(ValueError, match="channel 2 lacks ch2_volts.*damaged"):
        load_capture_data(path)


def test_an_unknown_unit_of_a_siglent_file_is_said(tmp_path):
    path = tmp_path / "unit.bin"
    path.write_bytes(_siglent(unit=b"furlong"))
    got = import_capture(path)
    assert next(iter(got.capture.traces.values())).unit == "furlong" and any("furlong" in n for n in got.notes)
