"""Binary scope files: what was renumbered, left out or not known is said."""
from __future__ import annotations

import struct

import pytest

from metrideck.importers import ImportFormatError, build_rigol_rg01_bin, build_tek_wfm003, import_capture

from test_binary_import_no_silent_errors import _siglent, _x_units_at
from test_binary_import_real_layouts import RAMP, _write

_SECOND = 140 + 16 + 4 * len(RAMP)                          # from one waveform header to the next


def _two(tmp_path, *put):
    raw = bytearray(build_rigol_rg01_bin({1: RAMP, 2: RAMP * 2}, srate=1e6))
    for fmt, at, value in put:
        struct.pack_into(fmt, raw, at, value)
    return import_capture(_write(tmp_path, bytes(raw)))


def test_a_clean_file_has_no_notes(tmp_path):
    got = _two(tmp_path)
    assert got.notes == () and "Import notes" not in got.settings and sorted(got.capture.traces) == [1, 2]


def test_a_rigol_channel_that_is_there_twice(tmp_path):
    got = _two(tmp_path, ("4s", 16 + _SECOND + 112, b"CH1\0"))
    assert sorted(got.capture.traces) == [1, 2] and got.capture.traces[2].volts[-1] == pytest.approx(RAMP[-1] * 2)
    assert "more than once" in got.settings["Import notes"]


def test_a_rigol_buffer_without_analog_samples(tmp_path):
    got = _two(tmp_path, ("<H", 16 + _SECOND + 140 + 4, 6))
    assert sorted(got.capture.traces) == [1]
    assert [n for n in got.notes if "left out" in n and "CH2" in n]


def test_a_rigol_unit_that_is_not_known(tmp_path):
    got = _two(tmp_path, ("<I", _x_units_at(b"") + 4, 77))
    assert [n for n in got.notes if "CH1" in n and "77" in n]


def test_a_tektronix_unit_that_is_not_known(tmp_path):
    got = import_capture(_write(tmp_path, build_tek_wfm003(RAMP, srate=1e6, unit="furlong"), "scope.wfm"))
    assert got.capture.ch1.unit == "furlong" and "furlong" in got.settings["Import notes"]


def test_a_siglent_file_with_fewer_samples_than_points(tmp_path):
    """The length of the block and the number of points contradict each other."""
    with pytest.raises(ImportFormatError):
        import_capture(_write(tmp_path, _short()))


def _short() -> bytes:
    raw = bytearray(_siglent())
    struct.pack_into("<i", raw, 60, 1000)                   # 500 samples of two bytes; the header says 1000
    return bytes(raw)


# ---- numbers of the header that place the samples ------------------------------------------------------------------------
def test_the_tektronix_offset_is_added(tmp_path):
    """A signal that is nowhere near 0 V: its offset is most of it."""
    got = import_capture(_write(tmp_path, build_tek_wfm003(RAMP + 5, srate=1e6, data_type=0), "scope.wfm"))
    assert got.capture.ch1.volts == pytest.approx(RAMP + 5, abs=1e-3)


def test_a_rigol_file_with_only_minimum_and_maximum(tmp_path):
    """Buffer type 2 holds the maximum, 3 the minimum; the line is drawn between them."""
    raw = bytearray(build_rigol_rg01_bin({1: RAMP}, srate=1e6))
    struct.pack_into("<I", raw, 16 + 8, 2)                                  # two buffers
    body, header = bytes(raw[16 + 140 + 16:]), bytearray(raw[16 + 140:16 + 140 + 16])
    struct.pack_into("<H", header, 4, 2)
    maximum = bytes(header) + (RAMP + 0.5).astype("<f4").tobytes()
    struct.pack_into("<H", header, 4, 3)
    minimum = bytes(header) + (RAMP - 0.1).astype("<f4").tobytes()
    assert len(body) == 4 * len(RAMP)
    whole = bytearray(bytes(raw[:16 + 140]) + maximum + minimum)
    struct.pack_into("<Q", whole, 4, len(whole))
    trace = import_capture(_write(tmp_path, bytes(whole))).capture.ch1
    low, high = trace.envelope
    assert low == pytest.approx(RAMP - 0.1, abs=1e-6) and high == pytest.approx(RAMP + 0.5, abs=1e-6)
    assert trace.volts == pytest.approx(RAMP + 0.2, abs=1e-6)
