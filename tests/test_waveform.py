import struct

import numpy as np
import pytest

from hantek_dso2000.errors import NoTrigger, ProtocolError
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.waveform import (Capture, Trace, build_capture, counts_to_volts, deinterleave,
                                     parse_header, read_transfer)


def _meta(vdiv=("2.0e+00", "5.0e-01", "1.0e+00", "1.0e+00"), enable=b"1100", srate=b"5.000e+05"):
    return struct.pack("cc16x7s7s7s7scccc9s6s9x9s6s10x", b"0", b"0", *[v.encode() for v in vdiv],
                       *[bytes([c]) for c in enable], srate, b"000001", b"+0.00e+00", b"000013")


def test_parse_header_meta():
    pkt = b"#9000004128000008000000000000" + _meta() + bytes(4000)
    h = parse_header(pkt)
    assert (h.length, h.total, h.offset) == (4128, 8000, 0)
    assert h.meta.vdiv[:2] == (2.0, 0.5)
    assert h.meta.enabled == (True, True, False, False)
    assert h.meta.srate == 5e5


def test_parse_header_empty_packet():
    h = parse_header(b"#9000000000")
    assert h.empty


def test_parse_header_garbage():
    with pytest.raises(ProtocolError):
        parse_header(b"hello world, not a packet")


def test_deinterleave_two_channels():
    ch1 = np.array([1] * 2000 + [2] * 2000, np.int8)
    ch2 = np.array([3] * 2000 + [4] * 2000, np.int8)
    data = np.concatenate([ch1[:2000], ch2[:2000], ch1[2000:], ch2[2000:]]).tobytes()
    out = deinterleave(data, (True, True, False, False))
    assert np.array_equal(out[1], ch1) and np.array_equal(out[2], ch2)


def test_deinterleave_ch2_only():
    data = np.arange(4000, dtype=np.int64).astype(np.int8).tobytes()
    out = deinterleave(data, (False, True, False, False))
    assert list(out) == [2] and len(out[2]) == 4000


def test_deinterleave_length_mismatch():
    with pytest.raises(ProtocolError):
        deinterleave(bytes(3000), (True, True, False, False))


def _two_channel_fake():
    t = FakeTransport()
    for c in [":CHANnel1:SCALe 2", ":TIMebase:SCALe 0.0005", ":CHANnel2:DISPlay 1", ":CHANnel2:SCALe 0.5",
              ":CHANnel2:OFFSet 0", ":DDS:TYPE SINE", ":DDS:FREQ 3000", ":DDS:AMP 2", ":DDS:SWITch ON"]:
        t.write(c)
    return t


def test_read_transfer_resyncs():
    t = _two_channel_fake()
    t.pending_offset = 4000          # a previous transfer was left half-done
    meta, data = read_transfer(t)
    assert len(data) == 8000
    assert meta.enabled[:2] == (True, True)


def test_read_transfer_waits_through_empty_packets():
    t = _two_channel_fake()
    t.empty_packets = 3
    meta, data = read_transfer(t)
    assert len(data) == 8000


def test_read_transfer_no_trigger_times_out():
    t = _two_channel_fake()
    t.write(":DDS:SWITch OFF")
    t.write(":TRIGger:EDGe:SOURce CHANnel2")
    t.write(":TRIGger:SWEep NORMal")
    with pytest.raises(NoTrigger):
        read_transfer(t, timeout_s=0.2)


def _capture(t):
    meta, data = read_transfer(t)
    offsets = {1: float(t.query(":CHANnel1:OFFSet?")), 2: float(t.query(":CHANnel2:OFFSet?"))}
    return build_capture(meta, data, offsets, triggered=True)


def test_fake_capture_square_freq():
    cap = _capture(_two_channel_fake())
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)
    assert cap.ch1.vpp() == pytest.approx(5.0, abs=0.2)
    assert cap.ch1.duty() == pytest.approx(50, abs=2)
    assert cap.ch2.freq() == pytest.approx(3000, rel=0.01)
    assert cap.ch2.vpp() == pytest.approx(2.0, abs=0.15)


def test_flat_trace_unmeasurable():
    t = _two_channel_fake()
    t.write(":DDS:SWITch OFF")
    cap = _capture(t)
    assert cap.ch2.freq() is None
    assert cap.ch2.duty() is None
    assert cap.ch2.period() is None
    assert cap.ch2.vpp() < 0.1          # voltage items stay valid on a flat line


def test_volts_formula():
    assert counts_to_volts(np.array([25]), 2.0, 0.0)[0] == pytest.approx(2.0)
    # offset sign verified on hardware: count 24.86 at 1 V/div, offset +1 V -> ~0 V
    assert counts_to_volts(np.array([25]), 1.0, 1.0)[0] == pytest.approx(0.0)


def test_missing_channel_is_clear_error():
    t = FakeTransport()
    t.write(":TIMebase:SCALe 0.0005")
    cap = _capture(t)
    with pytest.raises(KeyError, match="CH2 was not captured"):
        cap.ch2


def test_capture_roundtrip_npz_csv(tmp_path):
    cap = _capture(_two_channel_fake())
    cap.save(tmp_path / "c.npz")
    back = Capture.load(tmp_path / "c.npz")
    assert np.array_equal(back.ch1.volts, cap.ch1.volts)
    assert np.array_equal(back.ch2.volts, cap.ch2.volts)
    assert back.triggered is True
    assert back.ch1.srate == cap.ch1.srate
    cap.to_csv(tmp_path / "c.csv")
    lines = (tmp_path / "c.csv").read_text().splitlines()
    assert lines[0] == "time_from_trigger,ch1,ch2"
    assert len(lines) == 4001
    # the time column is relative to the trigger (the middle sample), like the plot and the report
    times = [float(line.split(",")[0]) for line in lines[1:]]
    assert times[0] == pytest.approx(-2000 / cap.ch1.srate)
    assert times[2000] == pytest.approx(0.0)


def test_capture_plot(tmp_path):
    pytest.importorskip("matplotlib")
    cap = _capture(_two_channel_fake())
    cap.plot(tmp_path / "c.png")
    assert (tmp_path / "c.png").stat().st_size > 1000


def test_trace_time_axis():
    tr = Trace(channel=1, volts=np.zeros(4000), srate=5e5, vdiv=1.0, offset=0.0)
    assert tr.time[1] == pytest.approx(2e-6)
    assert tr.time[-1] == pytest.approx(3999 / 5e5)


def test_trigger_point_is_the_middle_sample():
    tr = Trace(channel=1, volts=np.zeros(4000), srate=5e5, vdiv=1.0, offset=0.0)
    assert tr.trigger_index == 2000
    assert tr.time_from_trigger[2000] == pytest.approx(0.0)
    assert tr.time_from_trigger[0] == pytest.approx(-2000 / 5e5)


def test_trigger_point_ignores_horizontal_position():
    from hantek_dso2000 import Scope
    s = Scope.open(fake=True)
    s.timebase.set(scale=500e-6, position=1e-3)       # moves only the screen view (hardware notes 11)
    assert s.capture().ch1.trigger_index == 2000


def test_freshness_survives_save_for_running_and_stopped_scope(tmp_path):
    from hantek_dso2000 import Scope

    with Scope.open(fake=True) as scope:
        fresh = scope.capture()
        scope.running = False
        frozen = scope.capture()
    for cap, status in ((fresh, True), (frozen, False)):
        path = tmp_path / "capture.npz"
        cap.save(path)
        assert cap.fresh is status
        assert Capture.load(path).fresh is status


def test_legacy_npz_has_unknown_freshness_after_rewrite(tmp_path):
    legacy = tmp_path / "legacy.npz"
    np.savez_compressed(legacy, triggered=True, timestamp="2026-11-18T14:32:00", channels=[1],
                        ch1_volts=[0.0, 1.0], ch1_meta=[1000.0, 2.0, 0.0])
    cap = Capture.load(legacy)
    assert cap.fresh is None
    updated = tmp_path / "updated.npz"
    cap.save(updated)
    assert Capture.load(updated).fresh is None
