"""Binary captures as real instruments write them. The layouts were checked against files of a DHO824, DHO1074,
MSO5000, MSO5074 and of LeCroy scopes (the RigolWFM project's test files)."""
from __future__ import annotations

import struct

import numpy as np
import pytest

from metrideck.importers import ImportFormatError, build_rigol_rg01_bin, detect_import_format, import_capture
from metrideck.instruments.scpi_scopes.siglent_hd import WaveDesc, pack_wavedesc


def _write(tmp_path, data: bytes, name: str = "scope.bin"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


RAMP = np.linspace(-1, 1, 1000)


def test_rigol_dho_files_start_with_rg03(tmp_path):
    path = _write(tmp_path, build_rigol_rg01_bin({1: RAMP, 3: -RAMP}, srate=1e6, version=b"03"))
    assert path.read_bytes()[:4] == b"RG03" and detect_import_format(path) == "rigol-wfm"
    capture = import_capture(path).capture
    assert set(capture.traces) == {1, 3}
    np.testing.assert_allclose(capture.ch1.volts, RAMP, atol=1e-6)


def _mso5000(channels: int, header: int = 140) -> bytes:
    """12-byte file and data headers with 32-bit sizes, and no channel names."""
    body = b""
    for i in range(channels):
        wave = bytearray(header)
        struct.pack_into("<IIIIIfdddII", wave, 0, header, 1, 1, len(RAMP), 0, 5e-3, 2.5e-3, 5e-6, 2.5e-3, 2, 1)
        wave[88:99] = b"MSO5XXX:MSX"
        body += bytes(wave) + struct.pack("<IHHI", 12, 1, 4, 4 * len(RAMP)) + (RAMP * (i + 1)).astype("<f4").tobytes()
    return b"RG01" + struct.pack("<II", 12 + len(body), channels) + body


@pytest.mark.parametrize("header", [140, 144])
def test_rigol_mso5000_files_have_shorter_headers(tmp_path, header):
    imported = import_capture(_write(tmp_path, _mso5000(2, header)))
    assert imported.settings["Model"] == "MSO5XXX"
    assert {ch: round(tr.volts[-1], 3) for ch, tr in imported.capture.traces.items()} == {1: 1.0, 2: 2.0}
    assert imported.capture.ch1.trigger_index == 500 and imported.capture.ch1.srate == pytest.approx(2e5)


def test_a_truncated_rigol_mso5000_file_is_refused(tmp_path):
    with pytest.raises(ImportFormatError, match="truncated|out of bounds"):
        import_capture(_write(tmp_path, _mso5000(1)[:-100]))


def test_a_rigol_memory_dump_behind_a_waveform_header_is_refused(tmp_path):
    """A real MSO5074 file: the header describes 1000 voltages, then come 400,000 bytes of raw 8-bit samples."""
    with pytest.raises(ImportFormatError, match="more data than its headers describe"):
        import_capture(_write(tmp_path, _mso5000(1) + b"v" * 4000))


def test_rigols_x_origin_is_the_time_before_the_trigger(tmp_path):
    """A DHO824 with the trigger in the middle of 4 ms writes +0.002."""
    path = _write(tmp_path, build_rigol_rg01_bin({1: RAMP}, srate=1e6, x_origin=2e-4))
    assert import_capture(path).capture.ch1.trigger_index == 200


def _lecroy(codes, *, gain=1.25e-4, offset=-1.0, dt=1e-9, t_first=-3e-9, segments=1, source=1, user_text=b"",
            endian="<", record=0, template=b"LECROY_2_3", prefix=b"") -> bytes:
    head = bytearray(346)
    head[0:8], head[16:16 + len(template)], head[76:92] = b"WAVEDESC", template, b"LECROYWR64Xi-A\0\0"
    head[196:197], head[244:245] = b"V", b"S"
    put = lambda fmt, at, value: struct.pack_into(endian + fmt, head, at, value)  # noqa: E731
    for fmt, at, value in (("H", 32, 1), ("H", 34, 1 if endian == "<" else 0), ("i", 36, 346), ("i", 40, len(user_text)),
                           ("i", 60, 2 * len(codes)), ("i", 116, len(codes)), ("i", 136, 1), ("i", 144, segments),
                           ("f", 156, gain), ("f", 160, offset), ("f", 176, dt), ("d", 180, t_first), ("H", 316, record),
                           ("f", 328, 1.0), ("H", 344, source)):
        put(fmt, at, value)
    return prefix + bytes(head) + user_text + np.asarray(codes, f"{endian}i2").tobytes()


@pytest.mark.parametrize("options", [{}, {"prefix": b"#9000001350"}, {"user_text": b"notes"}, {"endian": ">"}])
def test_lecroy_files_are_not_siglents(tmp_path, options):
    path = _write(tmp_path, _lecroy([-8000, 0, 8000, 16000], **options), "scope.trc")
    imported = import_capture(path)
    trace = imported.capture.ch2
    np.testing.assert_allclose(trace.volts, [0, 1, 2, 3], atol=1e-6)
    assert (trace.trigger_index, trace.srate, trace.unit) == (3, pytest.approx(1e9), "V")
    assert (imported.format, imported.settings["Vendor"]) == ("lecroy-trc", "LeCroy")


@pytest.mark.parametrize("options,why", [({"segments": 20}, "20 segments"), ({"record": 5}, "plain waveform"),
                                         ({"template": b"LECROY_1_0"}, "LECROY_1_0")])
def test_lecroy_files_that_are_not_one_waveform_are_refused(tmp_path, options, why):
    with pytest.raises(ImportFormatError, match=why):
        import_capture(_write(tmp_path, _lecroy([0, 1, 2], **options), "scope.trc"))


def test_a_lecroy_file_is_refused_as_a_siglent_one(tmp_path):
    with pytest.raises(ImportFormatError, match="LeCroy"):
        import_capture(_write(tmp_path, _lecroy([0, 1, 2]), "scope.trc"), format="siglent-bin")


@pytest.mark.parametrize("order,dtype", [(0, "<i2"), (1, ">i2")])
def test_siglent_byte_order_and_delay(tmp_path, order, dtype):
    """The programming guide: 0 is LSB first; the first sample is at delay - half the screen."""
    desc = WaveDesc(1, order, 1000, 0, 1, 1.0, 0.0, 7680.0, 12, 1e-6, 1e-4, 1.0)
    data = np.round(RAMP * 7680).astype(dtype).tobytes()
    trace = import_capture(_write(tmp_path, pack_wavedesc(desc) + data)).capture.ch1
    np.testing.assert_allclose(trace.volts, RAMP, atol=1e-3)
    assert trace.trigger_index == 400
