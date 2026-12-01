"""Two instruments at once through the real FreeScope service: the DSO2D15 and a Fluke 123. The whole file is
skipped unless FREESCOPE_FLUKE_PORT names the meter's port, and like every hardware test it is deselected by
default.

Bench wiring (assumed): the DSO2D15's generator output is split to BOTH the DSO2D15's CH1 input and the Fluke
123's input A. This differs from the other Hantek hardware tests, which have CH1 on the 1 kHz reference. The
meter's optical cable is on FREESCOPE_FLUKE_PORT, as in docs/hardware-notes.md (Fluke 123 section). The test
configures CH1 for a 1x probe, and the software setting cannot move a probe's own switch: connect CH1 with a
direct BNC cable, or with a probe switched to 1x (a probe left at 10x shows a tenth of the signal). On the meter:
scope mode, A on, manual ranging, A about 200-500 mV/div, timebase 0.5 ms/div (any setting from 0.1 to
5 ms/div works), not on HOLD. Close FreeScope and any other program using either instrument.

Run:
    freescope-cli instruments add fluke123 COM6          (once)
    $env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_service_fluke_hw.py -v
"""
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from freescope.errors import FlukeRejected, ProtocolError
from freescope.instruments.registry import load_instruments, normalize_port
from freescope.service import launch

PORT = os.environ.get("FREESCOPE_FLUKE_PORT")
if not PORT:
    pytest.skip("set FREESCOPE_FLUKE_PORT (for example COM6) to run the two-instrument bench test",
                allow_module_level=True)

pytestmark = pytest.mark.hardware

_AMPLITUDE = 0.2            # V peak to peak
_CYCLES = 6.5               # generator periods in the meter's record: 1.3 kHz at 0.5 ms/div
_TOLERANCE = 0.02           # of the frequency; the interpolated FFT peak is within 0.3 % at 5 periods or more
_SETTLE_S = 3.0             # after a generator change, before the first capture
_CATCH_UP_S = 20.0          # then keep capturing this long for the meter to show the new signal
_HANTEK_TIMEBASES = [m * 10.0 ** e for e in range(-6, -1) for m in (1, 2, 5)]


def _until_shown(read, what: str):
    """`read()` until it returns (value, None). A trace from before the generator changed, or a refused one
    (overloaded samples), is taken again until the deadline; (None, why) says what was wrong with it."""
    deadline = time.monotonic() + _CATCH_UP_S
    while True:
        try:
            value, why = read()
        except FlukeRejected:
            raise
        except ProtocolError as e:
            value, why = None, str(e)
        if why is None:
            return value
        assert time.monotonic() <= deadline, (
            f"{what} ({why}). Check the wiring (generator to Hantek CH1 and to Fluke A) and that the meter is in "
            "manual ranging, A about 200-500 mV/div, not on HOLD.")
        time.sleep(1.0)


def _record_span(meter) -> float:
    """The time the meter's trace of A covers, which follows its timebase: samples / sample rate."""
    def read():
        trace = meter.capture("A")[0].channel(1)
        return len(trace.volts) / trace.srate, None

    return _until_shown(read, "the meter gave no usable trace of A")


def _peak(trace) -> float | None:
    peaks = trace.spectrum(unit="Vrms").peaks(1, min_freq=trace.srate / len(trace.volts))
    return peaks[0][0] if peaks else None


def _meter_peak(meter, freq: float) -> float:
    """The strongest FFT peak of A, once it is at `freq` on a trace whose own timebase can show it."""
    def read():
        trace = meter.capture("A")[0].channel(1)
        cycles, per_cycle = freq * len(trace.volts) / trace.srate, trace.srate / freq
        if cycles < 4 or per_cycle < 10:
            return None, (f"the trace has {cycles:.1f} periods at {per_cycle:.0f} samples each: the meter's "
                          "timebase changed")
        peak = _peak(trace)
        if peak is None or not math.isclose(peak, freq, rel_tol=_TOLERANCE):
            seen = "no peak" if peak is None else f"strongest peak {peak:.1f} Hz"
            return None, f"{seen}, {trace.vpp():.3g} V peak to peak"
        return peak, None

    return _until_shown(read, f"Fluke input A never showed {freq:g} Hz")


def test_hw_two_instruments_at_once(request, instrument):
    """The Hantek's generator drives its own CH1 and the Fluke's input A (see the file docstring for the wiring
    this assumes). This run holds the Hantek and, on a second connection, the meter; the service must show both
    holders at once, and the meter is captured while the Hantek captures too. The strongest FFT peak of each
    must be at the generator's frequency.

    The frequency suits the meter's timebase, so that its sample rate can resolve it: the trace's length
    (samples / sample rate) is read from a first capture, and the generator is set to about 6.5 periods of it
    (1.3 kHz at 0.5 ms/div, where the meter samples every 5 us). Every later capture must still hold at least
    4 periods at 10 samples each.

    The Hantek is started if it was stopped (a stopped scope hands out its frozen frame, which may predate the
    generator change), and its capture must be a fresh one. Only the Hantek's settings and run state are
    changed, and `preserved()` restores them, generator included. The meter is only read. Closing its connection at the end of the run lets the service close the port (30 s later), which
    leaves the meter at 1200 baud.
    """
    if request.config.getoption("--freescope-fake") or request.config.getoption("--freescope-direct"):
        pytest.skip("this test is about the real service: run it without --freescope-fake and --freescope-direct")
    port = normalize_port(PORT)
    ident = next((c.id for c in load_instruments() if c.port == port), None)
    if ident is None:
        pytest.skip(f"no configured meter on {port}: run `freescope-cli instruments add fluke123 {port}` first")

    scope = instrument("hantek")
    with scope.preserved():
        meter = instrument(ident)
        scope.gen.modulate_off()
        scope.gen.burst_off()
        scope.gen.set("sine", 1e3, _AMPLITUDE)
        scope.gen.enabled = True
        span = _record_span(meter)

        live = launch.fetch_status(launch.find_service(), protocol=2)["instruments"]
        assert live[ident]["port"] == port, f"the running service has {ident} on {live[ident]['port']}, not {port}"
        for name in ("hantek", ident):                          # both held by this run, at the same time
            holder = live[name]["holder"]
            assert holder is not None and (holder["name"], holder["pid"]) == ("pytest", os.getpid()), live

        freq = float(f"{_CYCLES / span:.2g}")
        if not 100 <= freq <= 100e3:
            pytest.skip(f"the meter's trace is {span * 1e3:g} ms long: set its timebase between 0.1 and "
                        "5 ms/div (0.5 ms/div is best), manual ranging, and rerun")
        timebase = next(t for t in _HANTEK_TIMEBASES if 16 * t >= 10 / freq)     # at least 10 periods
        scope.ch1.set(enabled=True, probe=1, scale=0.05, offset=0, coupling="DC")
        scope.timebase.scale = timebase
        scope.trigger.edge(source=1, level=0.0, slope="rise")
        scope.trigger.sweep = "auto"
        scope.running = True                    # after the sweep: AUTO alone does not restart a stopped scope
        scope.gen.set("sine", freq, _AMPLITUDE)
        time.sleep(_SETTLE_S)

        with ThreadPoolExecutor(max_workers=1) as pool:        # the meter's transfer runs beside the scope's
            meter_peak = pool.submit(_meter_peak, meter, freq)
            hantek = scope.capture()
            fluke_peak = meter_peak.result()

        assert hantek.fresh, ("the Hantek's capture is not a fresh acquisition (is the scope still stopped?), so "
                              "it says nothing about the generator's present signal")
        hantek_peak = _peak(hantek.channel(1))
        assert hantek_peak == pytest.approx(freq, rel=_TOLERANCE), \
            "Hantek CH1 does not show the generator: is the generator output wired to CH1 too?"
        reporter = request.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.ensure_newline()
            reporter.write_line(f"generator {freq:g} Hz; FFT peak: Hantek CH1 {hantek_peak:.1f} Hz, "
                                f"Fluke A {fluke_peak:.1f} Hz (meter trace {span * 1e3:g} ms)")
