import struct

import numpy as np
import pytest

from metrideck import hardware as hw
from metrideck.errors import NoTrigger, ProtocolError
from metrideck.fake import FakeTransport
from metrideck.waveform import (Capture, Trace, build_capture, counts_to_volts, deinterleave,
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
    from metrideck import Scope
    s = Scope.open(fake=True)
    s.timebase.set(scale=500e-6, position=1e-3)       # moves only the screen view (hardware notes 11)
    assert s.capture().ch1.trigger_index == 2000


def test_freshness_survives_save_for_running_and_stopped_scope(tmp_path):
    from metrideck import Scope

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


# ---- units and envelopes (instruments other than a voltage-only scope) ----------------------------

def _amps_trace():
    lo = np.array([-1.0, 0.0, 1.0, 2.0, 1.0, 0.0])
    hi = lo + np.array([0.5, 1.0, 0.5, 1.0, 0.5, 1.0])
    return Trace(1, (lo + hi) / 2, 1000.0, 0.0, 0.0, trigger_offset=2, sample_resolution=0.5,
                 unit="A", envelope=(lo, hi))


def test_unit_and_envelope_survive_save_load(tmp_path):
    trace = _amps_trace()
    plain = Trace(2, np.zeros(6), 1000.0, 0.0, 0.0, trigger_offset=2, sample_resolution=0.5)
    path = tmp_path / "amps.npz"
    Capture({1: trace, 2: plain}, True, fresh=None).save(path)
    restored = Capture.load(path)
    assert restored.ch1.unit == "A" and restored.ch2.unit == "V"
    np.testing.assert_array_equal(restored.ch1.envelope[0], trace.envelope[0])
    np.testing.assert_array_equal(restored.ch1.envelope[1], trace.envelope[1])
    assert restored.ch2.envelope is None
    with np.load(path, allow_pickle=False) as z:
        assert z["ch1_unit"].dtype.kind == "U" and str(z["ch1_unit"]) == "A"
        assert {"ch1_env_min", "ch1_env_max"} <= set(z.files)
        # a plain voltage trace adds no keys: its arrays are what they always were
        assert not {"ch2_unit", "ch2_env_min", "ch2_env_max"} & set(z.files)


@pytest.mark.parametrize("missing", ["ch1_env_min", "ch1_env_max"])
def test_a_file_with_half_an_envelope_is_refused(tmp_path, missing):
    path, damaged = tmp_path / "amps.npz", tmp_path / "damaged.npz"
    Capture({1: _amps_trace()}, True, fresh=None).save(path)
    with np.load(path, allow_pickle=False) as z:
        np.savez_compressed(damaged, **{name: z[name] for name in z.files if name != missing})
    with pytest.raises(ValueError, match="envelope") as e:
        Capture.load(damaged)
    assert "channel 1" in str(e.value) and missing in str(e.value)


def test_old_capture_files_load_with_defaults(tmp_path):
    # exactly the keys MetriDeck wrote before units and envelopes, for a Hantek and a Fluke trace
    path = tmp_path / "old.npz"
    np.savez_compressed(path, triggered=True, timestamp="2026-11-18T14:32:00+00:00", channels=np.array([1, 2]),
                        fresh=True, ch1_volts=np.array([0.0, 1.0, 2.0]), ch1_meta=np.array([1000.0, 2.0, 0.0, 1]),
                        ch2_volts=np.array([0.0, 1.0, 2.0]), ch2_meta=np.array([1000.0, 0.0, 0.0, 0]),
                        ch2_sample_resolution=0.001)
    cap = Capture.load(path)
    for trace in cap.traces.values():
        assert trace.unit == "V"
        assert trace.envelope is None
    cap.save(tmp_path / "new.npz")
    with np.load(path, allow_pickle=False) as old, np.load(tmp_path / "new.npz", allow_pickle=False) as new:
        assert set(new.files) == set(old.files)


def test_window_keeps_unit_and_envelope():
    trace = _amps_trace()
    part = trace.window(0.0, 0.001, 0.002)             # samples 1 to 4
    assert part.unit == "A"
    np.testing.assert_array_equal(part.volts, trace.volts[1:5])
    np.testing.assert_array_equal(part.envelope[0], trace.envelope[0][1:5])
    np.testing.assert_array_equal(part.envelope[1], trace.envelope[1][1:5])
    part.envelope[0][0] = 99.0                          # a copy, like volts
    assert trace.envelope[0][1] == 0.0


def test_spectrum_refuses_non_voltage_trace():
    trace = _amps_trace()
    for unit in ("dBV", "V", "Vrms"):
        with pytest.raises(ValueError, match=r"only for voltage traces \(this trace is in A\)"):
            trace.spectrum(unit=unit)
    volts = Trace(1, np.sin(np.arange(1000) / 5.0), 1000.0, 1.0, 0.0)
    assert len(volts.spectrum().amplitude) > 2


def test_non_voltage_trace_is_never_clipped():
    # the Hantek ADC rails mean nothing for another unit
    assert not Trace(1, np.array([-1.0, hw.ADC_MAX / hw.COUNTS_PER_DIV]), 1000.0, 1.0, 0.0, unit="A").clipped
    assert Trace(1, np.array([-1.0, hw.ADC_MAX / hw.COUNTS_PER_DIV]), 1000.0, 1.0, 0.0).clipped


def _plotted_figure(cap, path, monkeypatch):
    """Capture.plot(path), and the figure it drew."""
    from matplotlib.figure import Figure

    seen = []
    real = Figure.savefig

    def savefig(self, *args, **kwargs):
        seen.append(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Figure, "savefig", savefig)
    cap.plot(path)
    assert path.stat().st_size > 1000
    return seen[0]


def test_plot_labels_unit(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib").use("Agg")
    volts = Trace(2, np.array([0.0, 1.0, 0.0, 1.0, 0.0, 1.0]), 1000.0, 1.0, 0.0)
    fig = _plotted_figure(Capture({1: _amps_trace(), 2: volts}, True), tmp_path / "a.png", monkeypatch)
    amps_axis, volts_axis = fig.axes
    assert amps_axis.get_ylabel() == "CH1 (A)"
    assert "App" in amps_axis.get_title() and "Vpp" not in amps_axis.get_title()
    assert volts_axis.get_ylabel() == "CH2 (V)"
    assert "1 Vpp" in volts_axis.get_title()
    assert not volts_axis.collections                    # no band without an envelope


def test_plot_draws_envelope_as_a_band(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib").use("Agg")
    trace = _amps_trace()
    fig = _plotted_figure(Capture({1: trace}, True), tmp_path / "band.png", monkeypatch)
    (band,) = fig.axes[0].collections
    points = band.get_paths()[0].vertices
    assert points[:, 1].min() == trace.envelope[0].min()
    assert points[:, 1].max() == trace.envelope[1].max()
    assert points[:, 0].min() == pytest.approx(-2.0)      # ms from the trigger
    assert points[:, 0].max() == pytest.approx(3.0)
    assert len(fig.axes[0].lines) == 1                    # the midpoint


def test_plot_of_a_long_envelope_keeps_the_extremes(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib").use("Agg")
    monkeypatch.setattr(Capture, "PLOT_MAX_PAIRS", 50)
    lo, hi = np.zeros(1003), np.ones(1003)
    lo[501], hi[1002] = -7.0, 9.0                         # one pair each; the last is in the ragged tail
    trace = Trace(1, (lo + hi) / 2, 1000.0, 0.0, 0.0, trigger_offset=0, envelope=(lo, hi))
    fig = _plotted_figure(Capture({1: trace}, True), tmp_path / "long.png", monkeypatch)
    points = fig.axes[0].collections[0].get_paths()[0].vertices
    assert (points[:, 1].min(), points[:, 1].max()) == (-7.0, 9.0)
    assert len(points) <= 2 * 50 + 3                      # decimated


@pytest.mark.parametrize("offset", [0.0, 1.5, -1.5])
def test_the_rails_of_the_adc_move_with_the_offset(offset):
    step = 1.0 / hw.COUNTS_PER_DIV
    inside = np.array([hw.ADC_MIN + 5, 0, hw.ADC_MAX - 5]) * step - offset
    for rail, clips in ((None, False), (hw.ADC_MAX, True), (hw.ADC_MIN, True)):
        volts = inside if rail is None else np.append(inside, rail * step - offset)
        assert Trace(1, volts, 1e6, vdiv=1.0, offset=offset).clipped is clips


def test_scale_and_offset_are_not_mixed_up_in_the_file(tmp_path):
    Capture({1: Trace(1, np.linspace(-1, 1, 100), 1e6, 2.0, 0.5)}, True).save(tmp_path / "c.npz")
    back = Capture.load(tmp_path / "c.npz").ch1
    assert (back.srate, back.vdiv, back.offset) == (1e6, 2.0, 0.5)


def test_minimum_and_maximum_are_not_mixed_up_in_the_csv(tmp_path):
    v = np.linspace(-1, 1, 10)
    Capture({1: Trace(1, v, 1e6, 1.0, 0.0, envelope=(v - 0.25, v + 0.5))}, True).to_csv(tmp_path / "c.csv")
    head, first = [line.split(",") for line in (tmp_path / "c.csv").read_text().splitlines()[:2]]
    assert dict(zip(head[1:], map(float, first[1:]))) == {"ch1": -1.0, "ch1_min": -1.25, "ch1_max": -0.5}
