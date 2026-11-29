"""Regression tests for the review of 2026-11-20 (H1, H2, H6, M1..M5 and the low-severity items)."""
import numpy as np
import pytest

from hantek_dso2000 import hardware as hw
from hantek_dso2000.analysis import gaps, spectrum
from hantek_dso2000.errors import DsoError, ProtocolError
from hantek_dso2000.scope import Scope
from hantek_dso2000.waveform import Capture


def _scope():
    s = Scope.open(fake=True)
    s.ch1.set(enabled=True, scale=2, offset=0)
    s.ch2.enabled = False
    s.timebase.scale = 500e-6
    return s


@pytest.fixture
def scope():
    with _scope() as s:
        yield s


# ---- H2: the sample-rate cap (docs/hardware-notes.md section 8) ----

def test_timebase_srate_applies_the_cap():
    s = _scope()
    s.timebase.scale = 500e-9
    assert s.timebase.srate == pytest.approx(500e6)                 # 4k shallow cap is 1 GSa/s, so 500 MSa/s fits
    s.timebase.scale = 100e-9
    assert s.timebase.srate == pytest.approx(hw.SRATE_CAP_SHALLOW_1CH)  # 4000/(16*100ns)=2.5G -> capped at 1 GSa/s
    s.timebase.scale = 2e-9
    assert s.timebase.srate == pytest.approx(hw.SRATE_CAP_SHALLOW_1CH)  # not 125 GSa/s
    s.timebase.scale = 500e-6
    assert s.timebase.srate == pytest.approx(5e5)                  # below the cap: unchanged


def test_sample_rate_for_two_channels():
    s = _scope()
    s.timebase.scale = 100e-9
    assert s.timebase.sample_rate(2) == pytest.approx(hw.SRATE_CAP_SHALLOW_2CH)
    assert s.timebase.sample_rate(0) == pytest.approx(hw.SRATE_CAP_SHALLOW_1CH)   # nonsense counts: one channel
    assert s.timebase.sample_rate(3) == pytest.approx(hw.SRATE_CAP_SHALLOW_2CH)


def test_capped_srate_helper():
    assert hw.capped_srate(4000, 500e-6, 1) == pytest.approx(5e5)
    assert hw.capped_srate(4000, 500e-9, 1) == pytest.approx(500e6)
    assert hw.capped_srate(4000, 100e-9, 1) == pytest.approx(hw.SRATE_CAP_SHALLOW_1CH)
    assert hw.capped_srate(4000, 100e-9, 2) == pytest.approx(hw.SRATE_CAP_SHALLOW_2CH)
    assert hw.capped_srate(40_000, 100e-9, 1) == pytest.approx(hw.SRATE_CAP_SHALLOW_1CH)
    assert hw.capped_srate(40_000, 100e-9, 2) == pytest.approx(hw.SRATE_CAP_SHALLOW_2CH)
    assert hw.capped_srate(400_000, 100e-9, 1) == pytest.approx(hw.SRATE_CAP_1CH)
    assert hw.capped_srate(400_000, 100e-9, 2) == pytest.approx(hw.SRATE_CAP_2CH)
    assert hw.capped_srate(4000, 500e-6, 2) == pytest.approx(5e5)   # below the cap: the cap does not apply
    with pytest.raises(ValueError):
        hw.capped_srate(4000, 0, 1)


def test_fake_metadata_and_property_agree_on_the_sample_rate():
    """M1: the simulator, the property and the capture metadata must not disagree."""
    s = _scope()
    s.timebase.scale = 100e-9
    cap = s.capture()
    assert cap.ch1.srate == pytest.approx(hw.SRATE_CAP_SHALLOW_1CH, rel=1e-3)       # the metadata
    assert s.timebase.srate == pytest.approx(hw.SRATE_CAP_SHALLOW_1CH, rel=1e-3)    # the property
    assert cap.ch1.srate == pytest.approx(s.timebase.srate, rel=1e-3)


def test_two_channels_run_at_the_two_channel_cap():
    s = _scope()
    s.ch2.set(enabled=True, scale=1, offset=0)
    s.timebase.scale = 100e-9
    cap = s.capture()
    assert cap.ch1.srate == pytest.approx(hw.SRATE_CAP_SHALLOW_2CH, rel=1e-3)
    assert s.timebase.sample_rate(2) == pytest.approx(hw.SRATE_CAP_SHALLOW_2CH)
    cap_deep = s.capture(points=400_000)
    assert cap_deep.ch1.srate == pytest.approx(hw.SRATE_CAP_2CH, rel=1e-3)


def test_fake_measures_the_signal_at_a_fast_timebase():
    """M1: the fake measured a trace it had not produced, so PERiod read 0 where the unit reads 1.000e-03."""
    s = _scope()
    s.timebase.scale = 500e-9
    assert s.measure(1, "period")["period"] == pytest.approx(1e-3, rel=1e-3)
    assert s.measure(1, "freq")["freq"] == pytest.approx(1000, rel=1e-3)


# ---- H1: the simulator is trigger-aligned ----

@pytest.mark.parametrize("tb", [500e-6, 50e-6, 5e-6, 500e-9, 2e-9])
def test_fake_record_shows_the_full_range_at_every_timebase(tb):
    """The record is centred on the trigger, so it shows both levels whatever the timebase."""
    s = _scope()
    s.timebase.scale = tb
    tr = s.capture().ch1
    assert tr.vpp() == pytest.approx(5.0, abs=0.3)


def test_fake_record_is_centred_on_the_trigger():
    s = _scope()
    s.timebase.scale = 50e-6
    tr = s.capture().ch1
    i = tr.trigger_index
    assert i == len(tr.volts) // 2
    assert tr.volts[i - 2] < 1.0                    # low before the trigger
    assert tr.volts[i + 2] > 4.0                    # high after it


def test_fake_deep_record_is_centred_on_the_trigger():
    s = _scope()
    cap = s.capture(points=400_000)
    tr = cap.ch1
    i = tr.trigger_index
    assert i == 200_000
    assert tr.volts[i - 2] < 1.0
    assert tr.volts[i + 2] > 4.0


# ---- H6: the Nyquist bin is a single line ----

def test_nyquist_bin_is_not_doubled():
    sp = spectrum((-1.0) ** np.arange(1024), 1024.0, window="rect", unit="V")
    assert sp.freq[-1] == pytest.approx(512.0)
    assert sp.amplitude[-1] == pytest.approx(1.0)         # not 2.0 (6 dB too high)


def test_odd_length_record_keeps_its_last_bin():
    n = 1023
    t = np.arange(n) / n
    sp = spectrum(np.cos(2 * np.pi * 511 * t), float(n), window="rect", unit="V")
    assert sp.amplitude[-1] == pytest.approx(1.0)         # the last bin of an odd record is no Nyquist bin


# ---- M2: a stopped scope is never live ----

def test_stopped_scope_is_not_live():
    s = _scope()
    assert s._is_live()
    s.running = False
    assert not s._is_live()


def test_single_sweep_frame_is_not_fresh():
    s = _scope()
    s.trigger.sweep = "single"                  # the unit stops after the shot
    cap = s.capture()
    assert cap.fresh is False


def test_single_sweep_frame_is_live_while_it_matches_the_settings():
    """The frozen frame of a single shot is the frame the user wanted: it is not fresh, but it does belong
    to the current settings and can be measured."""
    s = _scope()
    s.trigger.sweep = "single"
    s.capture()
    assert s._is_live()


def test_single_sweep_frame_is_not_live_after_a_settings_change():
    s = _scope()
    s.trigger.sweep = "single"
    s.capture()
    s.timebase.scale = 100e-6                   # the frame now predates the settings
    assert not s._is_live()


# ---- M3: the frame's sample rate is cross-checked ----

def test_stale_frame_from_an_older_timebase_is_retried(scope, monkeypatch):
    """A timebase-only change leaves V/div untouched: only the frame's own rate shows that it is stale."""
    scope.capture()                             # a frame at the old timebase
    scope.timebase.scale = 100e-6
    monkeypatch.setattr(type(scope), "_fresh_acquisition", lambda self: None)   # no run-cycle at all
    scope.transport._stale_next = True          # the fake hands out the frame of the old timebase
    cap = scope.capture()
    assert cap.ch1.srate == pytest.approx(scope.timebase.srate, rel=0.02)


def test_persistently_old_sample_rate_is_rejected(scope, monkeypatch):
    import dataclasses

    import hantek_dso2000.scope as scope_mod
    real = scope_mod.read_transfer

    def old_rate(t, **kw):
        meta, data = real(t, **kw)
        return dataclasses.replace(meta, srate=meta.srate / 10), data

    monkeypatch.setattr(scope_mod, "read_transfer", old_rate)
    with pytest.raises(ProtocolError, match="stale"):
        scope.capture()


# ---- M4: the record's ends are not a dropout ----

def test_gaps_can_leave_the_record_ends_out():
    srate = 5e5
    v = np.zeros(4000)                          # a 100 Hz square, triggered on its rising edge
    v[2000:] = 5.0
    assert gaps(v, srate, longer_than=2e-3)                    # the ends count by default
    assert gaps(v, srate, longer_than=2e-3, include_ends=False) == []


def test_check_gaps_ignores_the_pre_trigger_stretch():
    s = _scope()
    s.ch2.set(enabled=True, scale=1, offset=0)
    s.gen.set("square", 100, 5)
    s.gen.enabled = True
    s.timebase.scale = 500e-6                   # an 8 ms record, a 4 ms stretch before the trigger
    tr = s.capture().channel(2)
    assert tr.find.gaps(longer_than=2e-3)                    # the ends still count for a plain finder
    assert tr.find.gaps(longer_than=2e-3, include_ends=False) == []
    assert s.check_no_events(2, "gaps", longer_than=2e-3).value == 0


# ---- M5: a failed depth restore must not throw the capture away ----

def test_failed_depth_restore_keeps_the_capture(monkeypatch, caplog):
    s = _scope()
    real = s._set_depth
    calls = []

    def set_depth(n):
        calls.append(n)
        if len(calls) == 2:                     # the restore after the capture
            raise DsoError("restore failed")
        return real(n)

    monkeypatch.setattr(s, "_set_depth", set_depth)
    with caplog.at_level("WARNING", logger="hantek_dso2000"):
        cap = s.capture(points=40_000)
    assert cap.points == 40_000
    assert any("could not restore memory depth" in r.getMessage() for r in caplog.records)


# ---- low severity: a capture file that is not locked, a close that restores the depth ----

def test_capture_load_does_not_lock_the_file(tmp_path):
    cap = _scope().capture()
    path = tmp_path / "c.npz"
    cap.save(path)
    back = Capture.load(path)
    assert back.points == cap.points
    cap.save(path)                              # the zip handle must be closed: the file is not locked


def test_close_restores_the_depth_on_the_direct_path():
    s = _scope()
    s.transport.write(":ACQuire:POINts 400000")         # a deep depth left set
    s._unfinished_restore = 4000
    s.close()
    assert int(float(s.transport.query(":ACQuire:POINts?"))) == 4000


def test_close_warns_when_the_depth_cannot_be_restored(caplog):
    s = _scope()
    s.transport.write(":ACQuire:POINts 400000")
    s._unfinished_restore = 4000

    def boom(n):
        raise DsoError("no depth")

    s._set_depth = boom
    with caplog.at_level("WARNING", logger="hantek_dso2000"):
        s.close()                                  # close() must never raise
    assert any("could not restore the scope's memory depth" in r.getMessage() for r in caplog.records)


# ---- low severity: a failed restart must not leave the scope stopped silently ----

def test_failed_restart_puts_the_scope_back_running(scope, monkeypatch):
    scope.capture()
    t = scope.transport
    real_write = t.write
    dropped = []

    def write(cmd):
        if cmd.strip() == ":RUNning ON":
            dropped.append(1)
            if len(dropped) <= 3:                 # the unit ignores these starts
                return
        return real_write(cmd)

    monkeypatch.setattr(t, "write", write)
    with pytest.raises(DsoError, match="put back to running"):
        scope.capture()
    assert scope.running is True


# ---- M15: the simulator's fall time and overshoot come from the waveform ----

def test_fall_time_is_measured_from_the_falling_edges():
    """A fast rise and a slow fall: the two times must differ (the simulator used to report the rise
    time for both)."""
    from hantek_dso2000.waveform import Trace

    n, srate, period = 4000, 1000.0, 200
    v = np.zeros(n)
    for start in range(0, n - period, period):
        v[start:start + 1] = 1.0                        # rise: one sample
        v[start + 100:start + 120] = np.linspace(1, 0, 20)    # fall: a ramp over twenty samples
    tr = Trace(1, v, srate, 1.0, 0.0)
    assert tr.rise_time() is not None and tr.fall_time() is not None
    assert tr.fall_time() > tr.rise_time()


def test_the_simulator_measures_its_own_fall_time(scope, monkeypatch):
    """The scope's own FTIMe must not be the rise time again."""
    import hantek_dso2000.waveform as wf

    monkeypatch.setattr(wf.Trace, "rise_time", lambda self: 1.234)
    assert scope.measure(1, "rise")["rise"] == pytest.approx(1.234)
    assert scope.measure(1, "fall")["fall"] != pytest.approx(1.234)


def test_the_simulator_derives_overshoot_and_preshoot(scope):
    """They come from the waveform now, not from a hard-coded 0."""
    scope.capture()
    assert scope.measure(1, "overshoot")["overshoot"] == 0.0     # the simulator's edges are ideal
    assert scope.measure(1, "preshoot")["preshoot"] == 0.0
    # the real unit's square overshoots by ~1.6 % (docs/hardware-notes.md section 1): the simulator
    # cannot show that, so a bench check must not pin the simulator's value
    assert scope.measure(1, "overshoot")["overshoot"] != 1.639
