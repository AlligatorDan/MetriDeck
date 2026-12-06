"""Tests against the real Fluke 199C. The whole file is skipped unless FREESCOPE_HW_199C_PORT names its port,
and like every hardware test it is deselected by default (run with `-m hardware`).

Bench: the meter's optical cable on that port, in scope mode with inputs A and B on (not TrendPlot: `QW 10` and
`QW 20` are refused while TrendPlot runs). The test is read-only except for the link speed: it sends only the
commands below, and no setup, clock, memory, keypad, power or generator command.

    $env:FREESCOPE_HW_199C_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_hw_199c.py -v

The session sends, in this order: the identity (`ID`, on open), `IS`, `CV`, `QS` (through `settings()`), `QW 10`
and `QW 20` (through `capture("AB")`), `QM` (through `readings_with_sources()`), `QP 0,0` (`screenshot()`), and
`PC 1200` on close. If `IS` says a TrendPlot is recording, the test skips everything after `IS`: a `QM` or `QW`
would stop that recording, and this test never stops one.
"""
import os
import time

import pytest

from freescope.instruments.fluke.profiles import PROFILE_199C
from freescope.instruments.fluke.scopemeter import FlukeScopeMeter

PORT = os.environ.get("FREESCOPE_HW_199C_PORT")
if not PORT:
    pytest.skip("set FREESCOPE_HW_199C_PORT (for example COM6) to run the Fluke 199C hardware test",
                allow_module_level=True)

pytestmark = pytest.mark.hardware

_SETTING_NAMES = {"A range", "B range", "Timebase", "Trigger source", "Reading 1"}   # settings() of a QS reply


class _Fluke199C(FlukeScopeMeter):
    """The 199C's open path: `open()` and `close()` as every other model's, with this model's profile."""

    PROFILE = PROFILE_199C
    MODEL = PROFILE_199C.display_name


def test_hw_199c_session():
    """One session: read only, then the meter is back at 1200 baud.

    Changes only the serial speed, which close() puts back. A TrendPlot that is recording is left alone: the test
    skips after IS rather than send a query that would stop it.
    """
    meter = _Fluke199C.open(PORT)
    try:
        assert meter.identity().split(";")[0].strip().upper() == "FLUKE 199C"

        status = meter.status()
        if status.recording:
            pytest.skip("a TrendPlot is recording on the 199C: stop it on the meter, then rerun")

        assert meter.interface_version() != ""

        settings = meter.settings()
        assert set(settings) == _SETTING_NAMES, f"unexpected settings {sorted(settings)}"

        capture, _ = meter.capture("AB")
        assert capture.ch1.volts.size > 0 and capture.ch2.volts.size > 0

        readings = meter.readings_with_sources()
        assert set(readings) == {"R1", "R2"}

        screen = meter.screenshot()
        assert screen.shape == (240, 320)                   # (height, width): the 320 x 240 picture
        assert screen.any(), "the screen picture is blank"
    finally:
        meter.close()
    assert meter._link.unrestored is None, f"the meter was not restored to 1200 baud: {meter._link.unrestored}"


def test_hw_199c_left_at_1200():
    """After the session above (or any close), a plain 1200-baud ID gets an answer with no FreeScope code."""
    serial = pytest.importorskip("serial")
    with serial.Serial(PORT, 1200, timeout=3, write_timeout=1) as port:
        time.sleep(0.2)
        port.reset_input_buffer()
        for _ in range(3):                      # a real meter now and then refuses a good query once
            port.write(b"ID\r")
            ack = port.read(2)
            if ack not in (b"1\r", b"3\r", b"4\r"):
                break
            time.sleep(0.3)
            port.reset_input_buffer()
        assert ack == b"0\r", f"no acknowledge to a plain ID at 1200 baud (got {ack!r})"
        assert port.read_until(b"\r").upper().startswith(b"FLUKE 199C")
