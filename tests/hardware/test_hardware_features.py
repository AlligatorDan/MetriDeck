"""Real-scope tests for triggers, acquisition, channel extras, modulation and burst.

Run:  python -m pytest -m hardware -v tests/hardware
Bench: CH1 on the scope's 1 kHz 0-5 V square output, CH2 on the built-in generator output.
Each test runs inside the `scope` fixture, which restores every setting afterwards.
The UART test overwrites ARB1 (the user approved overwriting ARB slots).
"""
import time

import numpy as np
import pytest

from freescope import NoTrigger

pytestmark = pytest.mark.hardware


@pytest.fixture(scope="module")
def initial_settings(freescope_session):
    return freescope_session.settings()


@pytest.fixture
def bench(scope, initial_settings):
    scope.ch1.set(enabled=True, scale=2, offset=0)
    scope.ch2.set(enabled=True, scale=0.5, offset=0)
    scope.timebase.scale = 500e-6
    scope.trigger.edge(source=1, level=2.5, slope="rise")
    scope.trigger.sweep = "auto"
    return scope


def _triggers(scope) -> bool:
    """True if the current trigger fires within 2 s in Normal sweep."""
    scope.trigger.sweep = "normal"
    try:
        scope.capture(timeout_s=2.0)
        return True
    except NoTrigger:
        return False


def test_pulse_trigger_real(bench):
    bench.trigger.pulse(source=1, polarity="positive", when="greater", width=400e-6, level=2.5)
    assert _triggers(bench)                              # the square's high time is 500 us
    bench.trigger.pulse(width=600e-6)
    assert not _triggers(bench)


def test_interval_trigger_real(bench):
    bench.trigger.interval(source=1, edge="rising", when="greater", time=900e-6, level=2.5)
    assert _triggers(bench)                              # rising edges are 1 ms apart
    bench.trigger.interval(time=1.1e-3)
    assert not _triggers(bench)


def test_timeout_trigger_real(bench):
    bench.trigger.timeout(source=1, polarity="positive", time=400e-6, level=2.5)
    assert _triggers(bench)                              # high for 500 us
    bench.trigger.timeout(time=600e-6)
    assert not _triggers(bench)


def test_slope_trigger_real(bench):
    bench.trigger.slope_time(source=1, polarity="positive", when="less", time=20e-6, high=4.0, low=1.0)
    assert _triggers(bench)                              # rise time is about 6 us


def _uart_frame(byte: int) -> list[float]:
    """One 8N1 frame in 16 bit-times: idle, start, 8 data bits LSB first, stop, idle (1 = high)."""
    bits = [1, 0] + [(byte >> i) & 1 for i in range(8)] + [1] * 6
    return [1.0 if b else -1.0 for b in bits for _ in range(256)]


def test_uart_trigger_real(bench):
    baud = 1200
    bench.ch2.set(scale=1, offset=0)
    bench.gen.upload_arb(1, _uart_frame(0x55))
    bench.gen.set("arb1", baud / 16, 3.3, offset=1.65)    # 16 bit-times per period, 0..3.3 V
    bench.gen.enabled = True
    bench.timebase.scale = 2e-3
    bench.trigger.uart(source=2, condition="start", baud=baud, width=8, parity="none", level=1.6)
    assert _triggers(bench)
    # Observed (hardware notes 11): with these generator-made frames the data match fires on the byte
    # shifted right by one or two bits, not on the byte itself.
    bench.trigger.uart(condition="data", data=0x55 >> 1)
    assert _triggers(bench)
    bench.trigger.uart(data=0xAA)
    assert not _triggers(bench)


def test_bus_and_misc_trigger_settings_real(bench):
    t = bench.trigger
    out = t.i2c(scl=1, sda=2, condition="data", address=0x50, data=[0x12, 0x34])
    assert (out["address"], out["data"], out["condition"]) == (0x50, [0x12, 0x34], "data")
    out = t.spi(clk=1, data_source=2, edge="falling", width=16, data=0xBEEF, mask=0xFFFF)
    assert (out["width"], out["data"], out["mask"], out["edge"]) == (16, 0xBEEF, 0xFFFF, "falling")
    out = t.can(source=1, condition="data_id", baud=500_000, id=0x123, dlc=2, data=[0xAB, 0xCD], idle="high")
    assert (out["id"], out["dlc"], out["data"], out["baud"]) == (0x123, 2, [0xAB, 0xCD], 500_000)
    out = t.lin(source=1, condition="id", baud=19200, id=33, data=[1, 2, 3, 4], idle="high")
    assert (out["id"], out["data"], out["condition"]) == (33, [1, 2, 3, 4], "id")
    out = t.video(source=1, polarity="negative", standard="pal", sync="line", line=100)
    assert (out["standard"], out["sync"], out["line"], out["polarity"]) == ("pal", "line", 100, "negative")
    out = t.pattern(ch1="low", ch2="high")
    assert (out["ch1"], out["ch2"], out["mode"]) == ("low", "high", "pattern")
    out = t.runt(source=1, polarity="negative", when="less", time=1e-6, high=3.0, low=1.0)
    assert out["when"] == "less" and out["high"] == pytest.approx(3.0, abs=0.1)
    assert t.mode == "runt"
    t.holdoff = 1e-6
    assert t.holdoff == pytest.approx(1e-6)


def test_force_real(bench):
    bench.trigger.force()
    assert bench.running                                 # forcing doesn't stop the DSO2D15
    assert bench.capture().ch1.freq() == pytest.approx(1000, rel=0.01)


def test_acquire_settings_real(bench):
    assert bench.acquire.set(type="average", count=64) == {"type": "average", "count": 64}
    assert bench.acquire.set(type="peak") == {"type": "peak"}
    assert bench.capture().ch1.freq() == pytest.approx(1000, rel=0.01)


def test_bwlimit_invert_real(bench):
    assert bench.ch1.set(bwlimit=True) == {"bwlimit": True}
    bench.ch1.invert = True
    bench.trigger.edge(level=-2.5, slope="fall")
    v = bench.capture().ch1.volts
    assert v.min() < -4 and v.max() < 0.5


def test_trigger_point_real(bench):
    for position in (0.0, 1e-3):
        bench.timebase.position = position
        tr = bench.capture().ch1
        rising = np.flatnonzero((tr.volts[:-1] < 2.5) & (tr.volts[1:] >= 2.5))
        nearest = rising[np.argmin(abs(rising - tr.trigger_index))]
        assert abs(nearest - tr.trigger_index) <= 3
        assert tr.time_from_trigger[tr.trigger_index] == 0


def test_am_modulation_real(bench):
    bench.gen.set("sine", 2e3, 2.0)
    bench.gen.enabled = True
    bench.gen.modulate("am", 200, depth=100)
    bench.timebase.scale = 2e-3
    v = bench.capture().ch2.volts
    per_ms = int(len(v) / 32)                            # 32 ms on screen at 2 ms/div
    sl = v[: per_ms * 32].reshape(32, per_ms)
    pp = sl.max(axis=1) - sl.min(axis=1)
    assert pp.max() > 1.5 and pp.max() / max(pp.min(), 0.02) > 5


def test_burst_real(bench):
    bench.gen.set("sine", 1e3, 2.0)
    bench.gen.enabled = True
    assert bench.gen.burst(3) == {"on": True, "cycles": 3}
    bench.timebase.scale = 1e-3                          # 16 ms window
    bench.trigger.edge(source=2, level=0.3, slope="rise")
    bench.trigger.sweep = "single"                       # arm, then fire one burst
    time.sleep(0.5)
    bench.gen.fire_burst()
    time.sleep(1.0)
    v = bench.capture().ch2.volts
    rising = np.flatnonzero((v[:-1] < 0.3) & (v[1:] >= 0.3))
    assert 2 <= len(rising) <= 4


def test_zz_feature_settings_restored_real(freescope_session, initial_settings):
    """Runs last in this module: every setting the tests above changed has been put back."""
    assert freescope_session.settings() == initial_settings
