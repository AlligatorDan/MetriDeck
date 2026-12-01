"""Tests against the real Fluke 123. The whole file is skipped unless FREESCOPE_FLUKE_PORT names its port,
and like every hardware test it is deselected by default.

Bench: the meter's optical cable on that port; meter input A on the DSO2D15's generator output, input B on
the scope's 5 V / 1 kHz probe-compensation reference. Before the runs set the meter to manual ranging, A
about 200-500 mV/div, timebase 0.5 ms/div (up to 5 ms/div), A and B on. Run with the owner present, twice,
because the meter's mode can only be changed on the meter:

1. scope mode (TrendPlot off):
   $env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m "hardware and not trend" tests/hardware/test_fluke123_hw.py -v
2. TrendPlot on with A and B for at least 60 s:
   $env:FREESCOPE_FLUKE_PORT="COM6"; python -m pytest -m "hardware and trend" tests/hardware/test_fluke123_hw.py -v

A test that finds the meter in the other mode skips and says what to do. The tests that change the meter's
settings or clock (setup round trip, reset, clock) say so in their docstrings and run last, in this order, so
that the synced clock is what the run leaves behind. Only the Hantek's generator is changed, and it is restored.
Screenshots and the owner's setup are saved in the --freescope-artifacts folder (freescope-artifacts).
"""
import json
import math
import os
import struct
import time
import zlib
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

from freescope.errors import FlukeRejected, ProtocolError, ScopeTimeout
from freescope.instruments.fluke import Fluke123
from freescope.instruments.fluke.codec import (decode_admin, decode_samples, parse_setup, sample_mask,
                                               split_waveform)
from freescope.instruments.fluke.link import Reply

PORT = os.environ.get("FREESCOPE_FLUKE_PORT")
if not PORT:
    pytest.skip("set FREESCOPE_FLUKE_PORT (for example COM6) to run the Fluke 123 hardware tests",
                allow_module_level=True)

pytestmark = pytest.mark.hardware

_MIN_RECORD_S = 4.9e-3      # the trace is 10 divisions long, so this means 0.5 ms/div or slower
_MIN_SRATE = 10e3           # and not so slow that 1.3 kHz is barely sampled
_SETTLE_S = 3.0             # after a generator change, before the first capture
_CATCH_UP_S = 20.0          # then keep capturing this long for the meter to show the new signal


@pytest.fixture
def meter():
    """One session per test: every test also checks that a meter left by the previous one opens."""
    with Fluke123.open(PORT) as opened:
        yield opened


@pytest.fixture
def tell(request):
    """Write a line to the terminal even while pytest captures output: bench facts to note down."""
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")

    def write(text: str) -> None:
        if reporter is None:
            print(text)
        else:
            reporter.ensure_newline()
            reporter.write_line(text)

    return write


@pytest.fixture
def artifacts(request) -> Path:
    folder = Path(request.config.getoption("--freescope-artifacts"))
    if not folder.is_absolute():
        folder = Path(request.config.invocation_params.dir) / folder
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _need_scope_mode(meter: Fluke123) -> None:
    if meter.trend_active():
        pytest.skip("TrendPlot is on: switch it off on the meter (scope mode, A and B on) and rerun")


def _need_trend_mode(meter: Fluke123) -> None:
    if not meter.trend_active():
        pytest.skip("TrendPlot is off: start TrendPlot on the meter with A and B on, wait at least 60 s "
                    "and rerun")


def _need_timebase(trace) -> None:
    span = len(trace.volts) / trace.srate
    if span < _MIN_RECORD_S or trace.srate < _MIN_SRATE:
        pytest.skip(f"the meter's trace is {span * 1e3:g} ms at {trace.srate:g} Sa/s, which cannot show two "
                    "full periods well enough: set the meter's timebase to 0.5 ms/div (up to 5 ms/div), "
                    "manual ranging, and rerun")


def _wait_for_peak(meter: Fluke123, freq: float) -> float:
    """The strongest FFT peak of Channel A once it is within 10 Hz of `freq`. A trace from before the
    generator changed, or one taken while the meter re-ranges, is captured again until the deadline."""
    time.sleep(_SETTLE_S)
    deadline = time.monotonic() + _CATCH_UP_S
    while True:
        try:
            trace = meter.capture("A")[0].channel(1)
        except FlukeRejected:
            raise
        except ProtocolError as e:                      # overloaded or invalid samples
            seen = str(e)
        else:
            _need_timebase(trace)
            peaks = trace.spectrum(unit="Vrms").peaks(1, min_freq=trace.srate / len(trace.volts))
            if peaks and abs(peaks[0][0] - freq) <= 10:
                return peaks[0][0]
            seen = f"strongest peak {peaks[0][0]:.1f} Hz" if peaks else "no peak at all"
            seen += f", {trace.vpp():.3g} V peak to peak"
        if time.monotonic() > deadline:
            pytest.fail(f"Channel A never showed {freq:g} Hz within 10 Hz ({seen}). Check that A is on the "
                        "generator output, A is about 200-500 mV/div and the meter is not on HOLD.")
        time.sleep(1.0)


# ---- tests that only read the meter -----------------------------------------------------------------

def test_hw_capture_a_sees_generator(meter, scope, tell):
    """Scope mode. The loopback: Channel A follows the Hantek's generator at 600 Hz and 1.3 kHz, 0.2 V.

    Changes the Hantek's generator (modulation and burst off, sine, output on); `preserved()` restores it.
    The meter is only read.
    """
    _need_scope_mode(meter)
    try:                                                    # before the generator is touched
        _need_timebase(meter.capture("A")[0].channel(1))
    except ProtocolError:
        pass        # A is off scale with the generator's present signal; checked again at 0.2 V below
    with scope.preserved():
        scope.gen.modulate_off()
        scope.gen.burst_off()
        for freq in (600.0, 1.3e3):
            scope.gen.set("sine", freq, 0.2)
            scope.gen.enabled = True
            tell(f"A: generator {freq:g} Hz, FFT peak {_wait_for_peak(meter, freq):.1f} Hz")


def test_hw_capture_b_reference(meter, tell):
    """Scope mode. Channel B on the Hantek's 5 V / 1 kHz reference: about 1 kHz and 5 V.

    Needs the meter's timebase at 0.5 ms/div or slower; says so when the trace is too short for two full
    periods. Changes nothing.
    """
    _need_scope_mode(meter)
    trace = meter.capture("B")[0].channel(2)
    _need_timebase(trace)
    freq = trace.freq()
    assert freq is not None, ("cannot see two full periods on Channel B: is it on the 5 V reference, with "
                              "the whole signal on the screen?")
    low, high = trace.vmin(), trace.vmax()
    p5, p95 = np.percentile(trace.volts, [5, 95])
    levels = (f"B: {freq:.1f} Hz, min {low:.2f} V, max {high:.2f} V, max - min {high - low:.2f} V "
              f"(5th to 95th percentile {p95 - p5:.2f} V)")
    tell(levels)
    assert freq == pytest.approx(1000, rel=0.02), levels
    # The reference rings at its edges (recorded max - min 6.2-6.3 V), so judge the settled levels.
    assert p95 - p5 == pytest.approx(5.0, rel=0.2), levels


def test_hw_readings_and_status(meter, tell):
    """Scope mode. Status, versions, the main and sub readings, and no TrendPlot statistics.

    Reading the error word clears it on the meter; nothing else changes.
    """
    _need_scope_mode(meter)
    state = meter.status()
    assert state.on and "Instrument on" in state.flags
    interface = meter.interface_version()
    assert meter.firmware and interface
    error_word, error = meter.error_word()
    values = meter.readings()
    tell(f"firmware {meter.firmware}, interface {interface}, status {state.word} {state.flags}, "
         f"error word {error_word} ({error}), readings {values}")
    assert set(values) == {"A.main", "A.sub", "B.main", "B.sub"}
    assert all(value is None or math.isfinite(value) for value in values.values())
    assert values["B.main"] is not None or values["B.sub"] is not None, "Channel B shows no reading: is B on?"
    # the real meter refuses the statistics with TrendPlot off; the driver turns that into "no value"
    assert meter.readings(["A.max", "B.max"]) == {"A.max": None, "B.max": None}


def test_hw_screenshot(meter, artifacts, tell):
    """Scope mode. The screen arrives as a 240 x 240 PNG that is not blank (about 20 s).

    The meter is only read. Compare the saved picture with the meter's screen.
    """
    _need_scope_mode(meter)
    path = meter.save_screenshot(artifacts / "fluke123-screen")
    tell(f"compare with the meter's screen: {path}")
    png = path.read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", png[16:24]) == (240, 240)
    length = struct.unpack(">I", png[33:37])[0]             # the one IDAT chunk follows IHDR
    pixels = zlib.decompress(png[41:41 + length])
    rows = {pixels[i:i + 31] for i in range(0, len(pixels), 31)}      # a filter byte and 240 bits
    assert len(rows) > 1, "every row of the picture is the same"


def test_hw_link_left_at_1200():
    """Scope mode. A QW cut off by a tiny timeout, then close: the meter is idle and back at 1200 baud.

    Changes only the serial speed, which close() puts back.
    """
    serial = pytest.importorskip("serial")
    meter = Fluke123.open(PORT)
    try:
        _need_scope_mode(meter)
        # QW 11 is about 2 kB, over 1 s on the wire at 19200 baud: 0.3 s cuts it off
        with pytest.raises(ScopeTimeout):
            meter._link.exchange("QW 11", Reply.BLOCKS, timeout_s=0.3, retry_rejected=True)
    finally:
        meter.close()
    with serial.Serial(PORT, 1200, timeout=3, write_timeout=1) as port:       # no FreeScope code from here
        time.sleep(0.2)
        port.reset_input_buffer()
        for _ in range(3):                      # a real 123 now and then refuses a good query once
            port.write(b"ID\r")
            ack = port.read(2)
            if ack not in (b"1\r", b"3\r", b"4\r"):
                break
            time.sleep(0.3)
            port.reset_input_buffer()
        assert ack == b"0\r", f"no acknowledge to a plain ID at 1200 baud (got {ack!r})"
        assert port.read_until(b"\r").upper().startswith(b"FLUKE 123")


class _RecordingLink:
    """The meter's own link, keeping each command and the reply the model was given."""

    def __init__(self, link):
        self._wrapped = link
        self.exchanges: list[tuple[str, bytes]] = []

    def exchange(self, command, reply, **kwargs):
        payload = self._wrapped.exchange(command, reply, **kwargs)
        self.exchanges.append((command, payload))
        return payload

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


@pytest.mark.trend
def test_hw_trend_download(meter, tell):
    """TrendPlot mode (A and B on, running for at least 60 s). Both records through trend().

    The meter is only read. Each QW 10/20 is asked once: a running TrendPlot moves on, so the expected gaps
    come from the very reply trend() decoded.
    """
    _need_trend_mode(meter)
    recorder = _RecordingLink(meter._link)
    meter._link = recorder
    for channel, number in (("A", 10), ("B", 20)):
        recorder.exchanges.clear()
        record = meter.trend(channel)
        waveforms = [(command, payload) for command, payload in recorder.exchanges if command.startswith("QW")]
        assert [command for command, _ in waveforms] == [f"QW {number}"]
        admin_data, sample_data = split_waveform(waveforms[0][1])
        admin, block = decode_admin(admin_data), decode_samples(sample_data)
        # a pair with a marker at either end has no value at either end
        gaps = ~sample_mask(block, trend=True).reshape(-1, 2).all(axis=1)
        tell(f"TrendPlot {channel}: step {record.step_s:g} s, {int((~gaps).sum())} pairs with a value, "
             f"{int(gaps.sum())} without, y zero {admin.y_zero:g}, {admin.y_resolution:g} {record.unit}/count, "
             f"markers overload {block.overload} underload {block.underload} invalid {block.invalid}")
        assert len(record.minimum) == len(record.maximum) == 240
        assert record.unit == "V"
        assert record.step_s > 0
        np.testing.assert_array_equal(np.isnan(record.minimum), gaps)
        np.testing.assert_array_equal(np.isnan(record.maximum), gaps)
        assert not gaps.all(), (f"TrendPlot {channel} holds no value at all: is the channel's reading on "
                                "scale, and has TrendPlot run for 60 s?")


# ---- tests that change the meter, in the order they must run ----------------------------------------

def _put_owner_setup_back(meter: Fluke123, saved: Path, owner_text: str, tell) -> None:
    """After a round trip that did not finish cleanly. Every PS changes the meter's nodes 17 and 27, so the
    block is sent again only if a QS that was answered shows a setup other than the owner's (a load whose
    outcome is unknown may have worked). If QS cannot be read, nothing is sent: the saved file is named so
    that the owner can load it by hand."""
    try:
        if meter.setup().text == owner_text:
            return
    except Exception:                       # noqa: BLE001 - cannot tell whether it is there
        _say_how_to_restore(saved, tell)
        return
    try:
        meter.load_setup(saved)
    except BaseException:
        _say_how_to_restore(saved, tell)
        raise


def _say_how_to_restore(saved: Path, tell) -> None:
    tell("THE METER'S SETUP MAY NOT BE RESTORED. Once it answers again run: "
         f'freescope-cli fluke --port {PORT} setup load "{saved}"')


def test_hw_setup_save_restore_roundtrip(meter, artifacts, tell):
    """Scope mode, owner present. Save the setup, go to the default setup, load the saved one back.

    Changes the meter: sends DS (default setup) and PS (the saved block, byte for byte) to the real meter.
    The owner's setup is saved to a file first. If anything goes wrong before the load was verified, it is
    sent back (once, and only if a QS that was answered shows a different setup; if QS cannot be read it is not
    sent, and the saved file is named instead); otherwise it is not sent a second time, because each PS
    changes nodes 17 and 27.
    Change something from the defaults first (for example the A range), or the test skips.
    """
    _need_scope_mode(meter)
    saved = meter.save_setup(artifacts / f"fluke123-owner-setup-{datetime.now():%Y%m%d-%H%M%S}")
    owner = json.loads(saved.read_text(encoding="utf-8"))
    owner_raw = bytes.fromhex(owner["raw_hex"])
    tell(f"the owner's setup is saved in {saved}: {owner['text']}")
    verified = False
    try:
        meter.default_setup()
        default = meter.setup()
        tell(f"default setup: {default.text}")
        if default.text == owner["text"]:
            pytest.skip("the meter is at its defaults: change any setting, e.g. A range, and rerun")
        meter.load_setup(saved)
        restored = meter.setup()
        assert restored.text == owner["text"]
        # Nodes 17 and 27 are not restored as sent: on the bench (2026-11-30) each PS stored their second byte
        # plus one, and all-zero nodes came back as 00 01 00 99 99 b1. Every other node comes back exactly.
        varying = {17, 27}
        assert ({n.id: n.data for n in restored.nodes if n.id not in varying}
                == {n.id: n.data for n in parse_setup(owner_raw) if n.id not in varying})
        verified = True
    finally:
        if not verified:
            _put_owner_setup_back(meter, saved, owner["text"], tell)


def test_hw_reset_baud(meter, monkeypatch, artifacts, tell):
    """Scope mode, owner present. After reset() the link finds the meter again.

    Changes the meter: sends RI (reset instrument), which may lose settings made on the meter, so the
    owner's setup is saved first and loaded back afterwards (whatever happens). Note the baud rate this
    prints in docs/hardware-notes.md.
    """
    _need_scope_mode(meter)
    saved = meter.save_setup(artifacts / f"fluke123-before-reset-{datetime.now():%Y%m%d-%H%M%S}")
    tell(f"the owner's setup is saved in {saved}")
    try:
        _check_reset(meter, monkeypatch, tell)
    finally:
        try:
            meter.load_setup(saved)
        except BaseException:
            _say_how_to_restore(saved, tell)
            raise


def _check_reset(meter, monkeypatch, tell):
    link = meter._link
    identify, answered = link._identify, []

    def noting_identify(baud):
        line = identify(baud)
        answered.append(baud)
        return line

    monkeypatch.setattr(link, "_identify", noting_identify)
    meter.reset()                           # waits 2 s, then resync()
    assert answered, "reset() did not look for the meter again"
    tell(f"after RI the meter answered at {answered[0]} baud (note this in docs/hardware-notes.md)")
    assert meter.status().on
    link.resync()                           # and once more from the transfer speed
    assert meter.status().on


def test_hw_clock_sync(meter, tell):
    """Scope mode. sync_clock() sets the meter to this computer's time.

    Changes the meter: sends WD and WT. Nothing is restored: a synced clock is the goal. The time it showed
    before is printed.
    """
    _need_scope_mode(meter)
    previous = meter.sync_clock()
    computer = datetime.now()
    shown = meter.clock()
    tell(f"meter clock was {previous.isoformat()}, now {shown.isoformat()} "
         f"(computer {computer.isoformat(timespec='seconds')})")
    # both in whole seconds, as the meter's clock is
    assert abs((shown - computer.replace(microsecond=0)).total_seconds()) <= 2
