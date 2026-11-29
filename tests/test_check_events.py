import pytest

from hantek_dso2000.errors import CheckFailed, DsoError
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.scope import CheckResult, Scope


def _scope():
    s = Scope(FakeTransport())
    s.timebase.scale = 500e-6
    s.ch1.set(enabled=True, scale=2, offset=0)
    s.ch2.set(enabled=True, scale=0.5, offset=0)
    s.gen.enabled = False
    return s


def test_clean_square_passes():
    r = _scope().check_no_events(1, "pulses", width_lt=100e-6)
    assert isinstance(r, CheckResult) and r.passed
    assert (r.channel, r.item, r.value) == (1, "pulses", 0)


def test_deep_clean_square_passes():
    assert _scope().check_no_events(1, "pulses", width_lt=100e-6, points=400_000).value == 0


def test_glitch_fails_with_count_and_time():
    # the record is centred on the trigger, so the square's edges are every 0.5 ms from it: the glitch goes
    # 1.25 ms after the trigger, a quarter period from the nearest edge, where it is a pulse of its own
    # (at an edge it would only move the edge)
    s = _scope()
    t = s.transport
    t.glitches = [(1.25e-3, 10e-6)]
    with pytest.raises(CheckFailed) as e:
        s.check_no_events(1, "pulses", width_lt=20e-6, points=400_000, polarity="either")
    err = e.value
    assert err.value == 1 and err.low == 0 and err.high == 0
    assert "1 event" in err.reason and "1.25 ms" in err.reason
    assert s.last_capture is not None and s.last_capture.points == 400_000


def test_rare_event_on_third_capture(monkeypatch):
    s = _scope()
    real = s.capture
    calls = []

    def capture(*a, **kw):
        calls.append(1)
        s.transport.glitches = [(1.25e-3, 10e-6)] if len(calls) == 3 else []
        return real(*a, **kw)

    monkeypatch.setattr(s, "capture", capture)
    with pytest.raises(CheckFailed) as e:
        s.check_no_events(1, "pulses", width_lt=20e-6, points=40_000, captures=5, polarity="either")
    assert len(calls) == 3
    assert "capture 3 of 5" in e.value.reason


def test_captures_all_clean_pass(monkeypatch):
    s = _scope()
    calls = []
    real = s.capture
    monkeypatch.setattr(s, "capture", lambda *a, **kw: (calls.append(1), real(*a, **kw))[1])
    s.check_no_events(1, "gaps", longer_than=2e-3, captures=3)
    assert len(calls) == 3


def test_unknown_kind():
    with pytest.raises(ValueError, match="kind"):
        _scope().check_no_events(1, "wobbles")


def test_bad_finder_argument_is_valueerror():
    with pytest.raises(ValueError):
        _scope().check_no_events(1, "pulses")          # needs width_lt or width_gt
    with pytest.raises(TypeError):
        _scope().check_no_events(1, "pulses", colour="red")


def test_flat_channel_is_a_failure_not_a_pass():
    s = _scope()                                        # CH2 on, generator off: flat
    with pytest.raises(CheckFailed) as e:
        s.check_no_events(2, "pulses", width_lt=100e-6)
    assert e.value.value is None
    assert "too small" in e.value.reason


def test_level_outside_signal_is_a_failure():
    with pytest.raises(CheckFailed) as e:
        _scope().check_no_events(1, "pulses", width_lt=100e-6, level=20.0)
    assert e.value.value is None


def test_stopped_scope_refused():
    s = _scope()
    s.running = False
    with pytest.raises(DsoError, match="stopped"):
        s.check_no_events(1, "pulses", width_lt=100e-6)


def test_disabled_channel_refused():
    s = _scope()
    s.ch2.enabled = False
    with pytest.raises(ValueError, match="CH2"):
        s.check_no_events(2, "pulses", width_lt=100e-6)


def test_runts_and_outside_work():
    s = _scope()
    assert s.check_no_events(1, "runts", low=1.0, high=4.0).value == 0
    assert s.check_no_events(1, "outside", lo=-1.0, hi=6.0).value == 0
    assert s.check_no_events(1, "period_outliers", tol=0.05).value == 0
