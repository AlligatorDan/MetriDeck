"""`Fluke123.capture()` and `trend()`, driven through a real `SerialLink` against the simulated meter.
Time is simulated, as in test_link.py: `time.sleep` only advances a clock."""
import time
from datetime import datetime, timedelta
from importlib.resources import files
from pathlib import Path

import numpy as np
import pytest

from freescope.errors import FlukeRejected, ProtocolError
from freescope.instruments.fluke import Fluke123, TrendRecord
from freescope.instruments.fluke.codec import decode_admin, decode_samples, sample_mask, split_waveform
from freescope.waveform import Capture

SIM = files("freescope.instruments.fluke") / "sim_data/123"


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(time, "monotonic", lambda: now[0])


@pytest.fixture
def meter():
    with Fluke123.open(None, fake=True) as model:
        yield model


@pytest.fixture
def trend_meter():
    with Fluke123.open(None, fake=True, fake_mode="trend") as model:
        yield model


def port_of(model):
    return model._link._port


def sim_data(name):
    return (SIM / name).read_bytes()


def fixture(name):
    """The administration and sample blocks of a recorded QW reply."""
    admin, samples = split_waveform(sim_data(name))
    return decode_admin(admin), decode_samples(samples)


def scaled(admin, counts):
    return admin.y_zero + np.asarray(counts, dtype=float) * admin.y_resolution


def qw_reply(counts, *, result=1, coupling=128, y_unit=1, x_unit=7, y_zero=(2, -1), x_zero=(-4, -6),
             y_res=(5, -4), x_res=(2, -6), fmt=0x82, markers=(14070, -14087, -32767),
             stamp=b"19950101001424"):
    """A synthetic QW reply. By default a signed 2-byte trace; with fmt bit 6, `counts` are min,max pairs.
    Numbers such as y_res are (mantissa, decimal exponent)."""
    def block(header, body):
        return b"#0" + bytes([header]) + len(body).to_bytes(2, "big") + body + bytes([sum(body) % 256])

    def decimal(mantissa_exponent):
        mantissa, exponent = mantissa_exponent
        return mantissa.to_bytes(2, "big", signed=True) + exponent.to_bytes(1, "big", signed=True)

    width, signed = fmt & 7, bool(fmt & 0x80)

    def word(n):
        return n.to_bytes(width, "big", signed=signed)

    admin = (bytes([1, result, coupling, y_unit, x_unit])
             + decimal(y_zero) + decimal(x_zero) + decimal(y_res) + decimal(x_res) + stamp)
    n = len(counts) // 2 if fmt & 0x40 else len(counts)
    samples = (bytes([fmt]) + b"".join(map(word, markers)) + n.to_bytes(2, "big")
               + b"".join(map(word, counts)))
    return block(128, admin) + b"," + block(129, samples) + b"\r"


# a TrendPlot record as a 123 sends it: unsigned bytes in min,max pairs, 0 = underload
TREND = {"result": 2, "coupling": 0, "fmt": 0x41, "markers": (250, 0, 255), "x_zero": (0, 0),
         "y_zero": (-15, -1), "y_res": (1, -2), "x_res": (5, -1)}


# ---- normal captures ------------------------------------------------------------------------------

def test_capture_a_matches_recorded_scaling(meter):
    admin, block = fixture("qw11_scope.bin")
    capture, settings = meter.capture("A")
    assert capture.traces.keys() == {1} and capture.fresh is None
    trace = capture.ch1
    assert trace.channel == 1 and trace.unit == "V" and trace.envelope is None
    assert trace.count == admin.y_resolution == trace.sample_resolution
    assert (trace.vdiv, trace.offset) == (0, -admin.y_zero)
    assert trace.srate == pytest.approx(1 / admin.x_resolution)
    assert len(trace.volts) == len(block.values) == 1000
    np.testing.assert_allclose(trace.volts[:3], admin.y_zero + block.values[:3] * admin.y_resolution)
    np.testing.assert_allclose(trace.volts, scaled(admin, block.values))
    trigger_sample = round(-admin.x_zero / admin.x_resolution)
    assert trace.time_from_trigger[0] == pytest.approx(-trigger_sample * admin.x_resolution)
    assert float(settings["Fluke first sample (s from trigger)"]) == admin.x_zero
    assert settings["Instrument"] == "Fluke 123"
    assert settings["Fluke identity"] == meter.identity
    assert settings["Channel 1 label"] == "A" and "Channel 2 label" not in settings
    assert settings[":CHANnel1:COUPling"] == "DC"
    assert settings["Fluke waveform clock"] == admin.stamp.strftime("%Y%m%d %H%M%S")
    assert all(isinstance(value, str) for value in settings.values())
    assert port_of(meter).log[-3:] == ["IS", "QW 11", "QS"]


def test_synthetic_scaling_and_trigger(meter, tmp_path):
    port_of(meter).replies["QW 11"] = qw_reply([-1000, 0, 1000, 2000])
    capture, settings = meter.capture()                  # A is the default
    capture.save(tmp_path / "fluke.npz")
    restored = Capture.load(tmp_path / "fluke.npz")
    assert restored.fresh is None and restored.triggered
    assert restored.ch1.srate == pytest.approx(500_000)
    assert restored.ch1.count == pytest.approx(0.0005)
    assert not restored.ch1.clipped
    assert restored.ch1.window(0, 1e-6, 1e-6).count == restored.ch1.count
    np.testing.assert_allclose(restored.ch1.volts, [-0.3, 0.2, 0.7, 1.2])
    np.testing.assert_allclose(restored.ch1.time_from_trigger, [-4e-6, -2e-6, 0, 2e-6])
    assert settings[":CHANnel1:COUPling"] == "DC"
    assert settings["Fluke first sample (s from trigger)"] == "-4e-06"
    assert settings["Fluke waveform clock"] == "19950101 001424"


def test_capture_takes_coupling_and_unit_from_the_admin_block(meter):
    port_of(meter).replies["QW 11"] = qw_reply([1, 2, 3], coupling=0, y_unit=2, stamp=b"?" * 14)
    capture, settings = meter.capture("A")
    assert capture.ch1.unit == "A"
    assert settings[":CHANnel1:COUPling"] == "AC"
    assert settings["Fluke waveform clock"] == "unreadable"


@pytest.mark.parametrize("status, triggered", [(b"13416\r", True), (b"9248\r", False)])
def test_capture_triggered_comes_from_the_status_word(meter, status, triggered):
    port_of(meter).replies["IS"] = status
    assert meter.capture("A")[0].triggered is triggered


@pytest.mark.parametrize("marker", [14070, 15000, -14087, -20000, -32767])
def test_capture_with_marker_refused(meter, marker):
    port_of(meter).replies["QW 11"] = qw_reply([0, marker, 1])
    with pytest.raises(ProtocolError, match="Channel A contains overloaded or invalid samples. "
                                            "Check its range and try again."):
        meter.capture("A")


@pytest.mark.parametrize("command, recording, minmax", [("QW 11", "qw11_sweep_08.bin", False),
                                                        ("QW 10", "qw10_sweep_08.bin", True)])
def test_capture_of_a_recorded_clipped_trace_refused(meter, command, recording, minmax):
    port_of(meter).replies[command] = sim_data(recording)
    with pytest.raises(ProtocolError, match="overloaded or invalid"):
        meter.capture("A", minmax=minmax)


def test_capture_ab_stores_b_as_channel_2(meter):
    admin, block = fixture("qw21_scope.bin")
    capture, settings = meter.capture("AB")
    assert capture.traces.keys() == {1, 2}
    assert capture.ch2.channel == 2
    np.testing.assert_allclose(capture.ch2.volts, scaled(admin, block.values))
    assert capture.ch2.sample_resolution == admin.y_resolution
    assert settings["Channel 1 label"] == "A" and settings["Channel 2 label"] == "B"
    assert settings[":CHANnel1:COUPling"] == settings[":CHANnel2:COUPling"] == "DC"
    assert settings["Fluke waveform clock"] == fixture("qw11_scope.bin")[0].stamp.strftime("%Y%m%d %H%M%S")
    assert port_of(meter).log[-4:] == ["IS", "QW 11", "QW 21", "QS"]


def test_capture_b_alone(meter):
    capture, settings = meter.capture("B")
    assert capture.traces.keys() == {2}
    assert settings["Channel 2 label"] == "B" and "Channel 1 label" not in settings
    assert port_of(meter).log[-3:] == ["IS", "QW 21", "QS"]


@pytest.mark.parametrize("second", [{"x_res": (4, -6)}, {"x_zero": (-6, -6)}])
def test_capture_ab_with_different_timebases_refused(meter, second):
    port_of(meter).replies["QW 11"] = qw_reply([1, 2, 3, 4])
    port_of(meter).replies["QW 21"] = qw_reply([1, 2, 3, 4], **second)
    with pytest.raises(ProtocolError, match="different timebases"):
        meter.capture("AB")


@pytest.mark.parametrize("channels", ["", "BA", "C", "a", "ABA"])
def test_capture_rejects_unknown_channels_without_talking(meter, channels):
    sent = len(port_of(meter).log)
    with pytest.raises(ValueError, match="channels"):
        meter.capture(channels)
    assert len(port_of(meter).log) == sent


@pytest.mark.parametrize("channels", ["A", "B", "AB"])
def test_minmax_capture_has_envelope_midpoint(meter, channels):
    capture, _ = meter.capture(channels, minmax=True)
    assert len(capture.traces) == len(channels)
    for letter in channels:
        channel, number = {"A": (1, 10), "B": (2, 20)}[letter]
        admin, block = fixture(f"qw{number}_scope.bin")
        trace = capture.channel(channel)
        lo, hi = trace.envelope
        assert len(trace.volts) == len(lo) == len(hi) == 250          # the header counts pairs
        np.testing.assert_allclose(lo, scaled(admin, block.values[0::2]))
        np.testing.assert_allclose(hi, scaled(admin, block.values[1::2]))
        assert np.all(lo <= hi)
        assert np.allclose(trace.volts, (lo + hi) / 2)
        assert trace.srate == pytest.approx(1 / admin.x_resolution)
        assert trace.sample_resolution == admin.y_resolution
        assert trace.trigger_index == round(-admin.x_zero / admin.x_resolution)
    assert not any(line in ("QW 11", "QW 21") for line in port_of(meter).log)


def test_capture_in_roll_mode_explains():
    with Fluke123.open(None, fake=True, fake_mode="roll") as model:
        with pytest.raises(FlukeRejected, match="present state"):
            model.capture("A")


def test_capture_retries_a_rejected_waveform_query(meter):
    port = port_of(meter)
    answer, refusals = port._command, [1, 1]

    def busy(line):                      # a 123 that is re-acquiring refuses a good QW, sometimes twice
        if line.startswith("QW") and refusals:
            port.reject_next = [refusals.pop()]
        answer(line)

    port._command = busy
    capture, _ = meter.capture("A")
    assert len(capture.ch1.volts) == 1000
    assert port.log.count("QW 11") == 3


@pytest.mark.parametrize("change, error", [({"x_res": (0, 0)}, "resolution"),
                                           ({"x_res": (-2, -6)}, "resolution"),
                                           ({"y_res": (0, 0)}, "resolution"),
                                           ({"y_res": (-5, -4)}, "resolution"),
                                           ({"x_unit": 10}, "not a time trace")])
def test_capture_refuses_a_block_it_cannot_scale(meter, change, error):
    port_of(meter).replies["QW 11"] = qw_reply([1, 2, 3], **change)
    with pytest.raises(ProtocolError, match=error):
        meter.capture("A")


@pytest.mark.parametrize("counts", [[], [5]])
def test_capture_refuses_fewer_than_two_samples(meter, counts):
    port_of(meter).replies["QW 11"] = qw_reply(counts)
    with pytest.raises(ProtocolError, match="fewer than 2 samples"):
        meter.capture("A")


@pytest.mark.parametrize("part", [0, 1])
def test_capture_refuses_half_a_waveform(meter, part):
    whole = qw_reply([1, 2, 3])
    halves = whole[:37], whole[38:-1]                    # the admin block is 5 + 31 + 1 bytes, then ","
    port_of(meter).replies["QW 11"] = halves[part] + b"\r"
    with pytest.raises(ProtocolError, match="only part"):
        meter.capture("A")


# ---- while TrendPlot is on ------------------------------------------------------------------------

def test_capture_in_trendplot_gives_the_present_trace(trend_meter):
    # recorded: QW 11/21 still answer with a normal trace while TrendPlot is on
    capture, _ = trend_meter.capture("AB")
    for channel, name in ((1, "qw11_trend.bin"), (2, "qw21_trend.bin")):
        admin, block = fixture(name)
        assert admin.result == 1
        np.testing.assert_allclose(capture.channel(channel).volts, scaled(admin, block.values))
        assert capture.channel(channel).srate == pytest.approx(1 / admin.x_resolution)


@pytest.mark.parametrize("channels", ["A", "B", "AB"])
def test_minmax_capture_in_trendplot_points_to_trend(trend_meter, channels):
    # recorded: QW 10/20 answer with the TrendPlot record (trace_result 2)
    with pytest.raises(ProtocolError, match=r"TrendPlot is on: use trend\(\)"):
        trend_meter.capture(channels, minmax=True)


# ---- TrendPlot ------------------------------------------------------------------------------------

@pytest.mark.parametrize("channel, name", [("A", "qw10_trend.bin"), ("B", "qw20_trend.bin")])
def test_trend_download(trend_meter, channel, name):
    admin, block = fixture(name)
    record = trend_meter.trend(channel)
    assert isinstance(record, TrendRecord)
    assert (record.channel, record.unit) == (channel, "V")
    assert record.step_s == admin.x_resolution
    filled = int((block.values.reshape(-1, 2) != block.invalid).all(axis=1).sum())
    assert record.meter_stamp == admin.stamp and record.meter_stamp.year == 1995
    assert record.meter_start == admin.stamp - timedelta(seconds=filled * admin.x_resolution)
    assert len(record.minimum) == len(record.maximum) == 240
    bad = ~sample_mask(block, trend=True).reshape(-1, 2).all(axis=1)
    assert bad.any() and not bad.all()
    np.testing.assert_array_equal(np.isnan(record.minimum), bad)
    np.testing.assert_array_equal(np.isnan(record.maximum), bad)
    np.testing.assert_allclose(record.minimum[~bad], scaled(admin, block.values[0::2])[~bad])
    np.testing.assert_allclose(record.maximum[~bad], scaled(admin, block.values[1::2])[~bad])
    assert np.all(record.minimum[~bad] <= record.maximum[~bad])
    assert port_of(trend_meter).log[-1] == f"QW {10 if channel == 'A' else 20}"


def test_trend_pair_with_one_marker_is_nan_both_ends(trend_meter):
    #         good    underload  overload   invalid    both         good
    counts = [10, 20, 0, 30,     40, 250,   255, 50,   255, 255,    60, 70]
    port_of(trend_meter).replies["QW 10"] = qw_reply(counts, **TREND)
    record = trend_meter.trend("A")
    nan = float("nan")
    np.testing.assert_allclose(record.minimum, [-1.4, nan, nan, nan, nan, -0.9])
    np.testing.assert_allclose(record.maximum, [-1.3, nan, nan, nan, nan, -0.8])
    assert record.minimum.dtype == record.maximum.dtype == float
    assert record.step_s == 0.5


def test_trend_reads_a_pair_by_place_as_the_123_always_did(trend_meter):
    # A 123's step is a pair in a stated order, so it is read by place: the first value is the minimum and the
    # second the maximum, and a pair the meter filled the other way round is reported that way round too.
    # Plans 1-4 read it so, and the recorded fixtures never contradict it; the order-free rule is only for the
    # Series II's triplet, whose order the 2012 reference does give two ways.
    port_of(trend_meter).replies["QW 10"] = qw_reply([40, 10, 60, 70], **TREND)
    record = trend_meter.trend("A")
    np.testing.assert_allclose(record.minimum, [-1.1, -0.9])
    np.testing.assert_allclose(record.maximum, [-1.4, -0.8])


def test_trend_start_counts_the_unfilled_slots_between_filled_ones(trend_meter):
    # pairs 0, 1 and 3 hold no value (invalid) but keep their slots in the time grid; 2 and 4 are filled
    counts = [255, 255, 255, 255, 10, 20, 255, 255, 30, 40]
    port_of(trend_meter).replies["QW 10"] = qw_reply(counts, **TREND)
    record = trend_meter.trend("A")
    assert len(record.minimum) == 5 and record.step_s == 0.5
    assert record.meter_stamp == datetime(1995, 1, 1, 0, 14, 24)
    assert record.meter_start == datetime(1995, 1, 1, 0, 14, 21, 500000)       # 5 slots x 0.5 s back, not 2


def test_trend_start_ignores_slots_after_the_last_filled_one(trend_meter):
    counts = [10, 20, 255, 255, 30, 40, 255, 255, 255, 255]
    port_of(trend_meter).replies["QW 10"] = qw_reply(counts, **TREND)
    assert trend_meter.trend("A").meter_start == datetime(1995, 1, 1, 0, 14, 22, 500000)    # 3 slots


def test_trend_start_of_a_record_with_nothing_in_it_is_its_stamp(trend_meter):
    port_of(trend_meter).replies["QW 10"] = qw_reply([255, 255, 255, 255], **TREND)
    record = trend_meter.trend("A")
    assert record.meter_start == record.meter_stamp == datetime(1995, 1, 1, 0, 14, 24)


def test_each_trend_record_takes_its_own_scaling(trend_meter):
    # a TrendPlot rescales itself mid-run and its time step doubles as it fills
    names = ("qw10_trend_sweep_01.bin", "qw10_trend_long.bin")
    records = []
    for name in names:
        port_of(trend_meter).replies["QW 10"] = sim_data(name)
        records.append(trend_meter.trend("A"))
    first, long = records
    assert (first.step_s, long.step_s) == (1.0, 7.5)
    # the bench: TrendPlot ran 21.6 min; 173 filled pairs x 7.5 s before the newest pair's stamp
    assert long.meter_stamp == datetime(1995, 1, 1, 6, 22, 13)
    assert long.meter_start == datetime(1995, 1, 1, 6, 0, 35, 500000)
    for record, name in zip(records, names):
        admin, block = fixture(name)
        filled = ~np.isnan(record.maximum)
        np.testing.assert_allclose(record.maximum[filled], scaled(admin, block.values[1::2])[filled])


def test_trend_long_step_follows_admin(trend_meter):
    # recorded after 21.6 min of TrendPlot: the step had grown from 0.5 s to 7.5 s
    admin, _ = fixture("qw10_trend_long.bin")
    port_of(trend_meter).replies["QW 10"] = sim_data("qw10_trend_long.bin")
    record = trend_meter.trend("A")
    assert record.step_s == admin.x_resolution == 7.5
    assert len(record.minimum) == 240
    # the first 173 pairs are filled (some of them off scale, so NaN); 173 x 7.5 s = 21.6 min
    assert np.isnan(record.minimum[173:]).all() and not np.isnan(record.minimum[172])
    assert record.meter_stamp - record.meter_start == timedelta(seconds=173 * 7.5)


def test_trend_takes_its_unit_from_the_admin_block(trend_meter):
    port_of(trend_meter).replies["QW 20"] = qw_reply([10, 20], y_unit=2, stamp=b"?" * 14, **TREND)
    record = trend_meter.trend("B")
    assert record.unit == "A" and record.meter_start is None and record.meter_stamp is None


@pytest.mark.parametrize("channel", ["A", "B"])
def test_trend_refused_when_trendplot_off(meter, channel):
    with pytest.raises(ProtocolError, match="TrendPlot is not on"):
        meter.trend(channel)


@pytest.mark.parametrize("change, error", [({"x_res": (0, 0)}, "resolution"),
                                           ({"y_res": (-1, -2)}, "resolution"),
                                           ({"x_unit": 10}, "not a time trace"),
                                           ({"fmt": 0x01}, "min/max pairs")])
def test_trend_refuses_a_block_it_cannot_scale(trend_meter, change, error):
    port_of(trend_meter).replies["QW 10"] = qw_reply([10, 20], **{**TREND, **change})
    with pytest.raises(ProtocolError, match=error):
        trend_meter.trend("A")


@pytest.mark.parametrize("channel", ["AB", "C", "", "a"])
def test_trend_rejects_unknown_channel_without_talking(trend_meter, channel):
    sent = len(port_of(trend_meter).log)
    with pytest.raises(ValueError, match="channel"):
        trend_meter.trend(channel)
    assert len(port_of(trend_meter).log) == sent


@pytest.mark.parametrize("minmax, command, reply", [(True, "QW 10", "qw11_scope.bin"), (False, "QW 11", "qw10_scope.bin")])
def test_capture_refuses_a_reply_of_the_other_kind(meter, minmax, command, reply):
    port_of(meter).replies[command] = sim_data(reply)
    with pytest.raises(ProtocolError, match="min/max"):
        meter.capture("A", minmax=minmax)


def test_capture_reads_setup_for_scales_and_decoded_settings(meter):
    capture, settings = meter.capture("AB")
    assert port_of(meter).log[-4:] == ["IS", "QW 11", "QW 21", "QS"]
    assert float(settings[":CHANnel1:SCALe"]) == pytest.approx(0.5)
    assert float(settings[":CHANnel2:SCALe"]) == pytest.approx(2.0)
    assert settings["A range"] == "500 mV/div"
    assert settings["B range"] == "2 V/div"
    assert settings["Timebase"] == "500 µs/div"
    assert float(settings[":CHANnel1:POSition"]) == pytest.approx(0.0)
    assert float(settings[":CHANnel2:POSition"]) == pytest.approx(-250 / 252)
    assert settings["A position"] == "0.00 div"
    assert settings["B position"] == "-0.99 div"
    assert capture.ch1.vdiv == 0.0 and capture.ch2.vdiv == 0.0


def test_capture_stores_positions_from_same_qs_without_extra_round_trip(meter):
    raw17 = (Path(__file__).resolve().parent / "setup_map" / "17_positions_a-3_b-3.bin").read_bytes()
    port_of(meter).setup = raw17
    port_of(meter).log.clear()
    _, settings = meter.capture("AB")
    assert port_of(meter).log == ["IS", "QW 11", "QW 21", "QS"]
    assert float(settings[":CHANnel1:SCALe"]) == pytest.approx(0.2)
    assert float(settings[":CHANnel2:SCALe"]) == pytest.approx(2.0)
    assert float(settings[":CHANnel1:POSition"]) == pytest.approx(-3.0)
    assert float(settings[":CHANnel2:POSition"]) == pytest.approx(-754 / 252, abs=1e-5)
    assert settings["A position"] == "-3.00 div"
    assert settings["B position"] == "-2.99 div"

    _, settings_a = meter.capture("A")
    assert ":CHANnel1:POSition" in settings_a and ":CHANnel2:POSition" not in settings_a


def test_capture_leaves_scale_out_when_trace_not_volts_or_setup_not_volts(meter):
    port_of(meter).replies["QW 11"] = qw_reply([1, 2, 3], y_unit=2)
    _, settings_amps = meter.capture("A")
    assert ":CHANnel1:SCALe" not in settings_amps

    ohms_setup = Path(__file__).resolve().parent / "setup_map" / "13_meter_ohms.bin"
    port_of(meter).setup = ohms_setup.read_bytes()
    port_of(meter).replies["QW 11"] = qw_reply([1, 2, 3], y_unit=1)
    _, settings_ohms = meter.capture("A")
    assert ":CHANnel1:SCALe" not in settings_ohms
