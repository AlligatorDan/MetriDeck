"""Example board test using the `scope` fixture from metrideck's pytest plugin.

Bench assumed here: CH1 on the scope's 1 kHz square-wave output, CH2 on the built-in generator.
For a real board, wire CH1/CH2 to its test points and change the limits.

Run against the real scope:   python -m pytest examples -v
Run without hardware:         python -m pytest examples -v --metrideck-fake
Failed tests save their capture (.npz + .png) under ./metrideck-artifacts/.

The `scope` fixture restores every setting after each test, so tests can't leak setup into each other.
"""
import pytest

from metrideck import NoTrigger


@pytest.fixture
def bench(scope):
    """Common setup: CH1 at 2 V/div, 500 us/div, trigger on CH1's rising edge at 2.5 V."""
    scope.ch1.set(enabled=True, scale=2, offset=0, coupling="DC")
    scope.timebase.scale = 500e-6
    scope.trigger.edge(source=1, level=2.5, slope="rise")
    return scope


def test_clock_frequency(bench):
    bench.check(1, "freq", 990, 1010)          # raises CheckFailed (with the value) if out of limits


def test_clock_amplitude(bench):
    bench.check(1, "vpp", 4.5, 5.5)


def test_clock_duty_cycle(bench):
    bench.check(1, "duty", 45, 55)


def test_generator_loopback(bench):
    """Drive CH2 from the built-in generator and check what arrives (computed from the samples)."""
    bench.ch2.set(enabled=True, scale=0.5, offset=0)
    bench.gen.set("sine", 3e3, 2.0)
    bench.gen.enabled = True
    bench.check(2, "freq", 2970, 3030, computed=True)
    bench.check(2, "vpp", 1.8, 2.2, computed=True)


def test_both_channels_one_capture(bench):
    """One capture holds both channels from the same acquisition, for timing comparisons."""
    bench.ch2.set(enabled=True, scale=0.5, offset=0)
    bench.gen.set("square", 1e3, 2.0, duty=25)
    bench.gen.enabled = True
    cap = bench.capture()
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)
    assert cap.ch2.duty() == pytest.approx(25, abs=3)


def test_no_short_pulses(bench):
    """Glitch hunt: trigger only on high pulses shorter than 400 us. The clock's are 500 us, so nothing
    should match; a capture here means a glitch. First that there is a clock at all: a dead board has no
    short pulses either."""
    bench.check(1, "freq", 990, 1010)
    bench.trigger.pulse(source=1, polarity="positive", when="less", width=400e-6, level=2.5)
    bench.trigger.sweep = "normal"
    with pytest.raises(NoTrigger):
        bench.capture(timeout_s=2)


def test_no_glitches_in_a_long_record(bench):
    """Glitch hunt without a special trigger: capture 400 000 points (8 ms at 50 MSa/s, about 15 s) and
    search them for pulses of either polarity shorter than 400 us. Fails with the event times if any."""
    bench.check_no_events(1, "pulses", width_lt=400e-6, polarity="either", points=400_000)
