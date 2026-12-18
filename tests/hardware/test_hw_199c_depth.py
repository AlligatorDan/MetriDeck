"""The 199C's capture depth and Replay, on the real meter (hardware-notes 199C-7).

Acquisition normal (node 35 = 00) is written with the driver's own `set_settings`, and a capture of input A must
then be plain 16-bit samples, as many as the timebase gives (300 to 3,000; a slow timebase's partial sweep is not
part of this check). Replay: the buffer holds at least two screens, `RP -1` gives a past screen of 300 min/max
pairs, the buffer's edge is where the Replay row's spin box stops - `-(n - 1)` is taken and `-n` refused - and
`AT` empties the buffer.

Deselected by default like every hardware test, and skipped unless `METRIDECK_HW_199C_PORT` names the bench
port. Bench: the meter in scope mode with AUTO off (`metrideck -i fluke199c fluke setup recall 15` leaves AUTO
with the owner's manual register), no TrendPlot recording, a timebase faster than about 100 ms/div. The session
saves the setup as found and restores it, verified, at the end; `AT` is sent first, so the meter leaves Replay.

    $env:METRIDECK_HW_199C_PORT="COM6"; python -m pytest -m hardware tests/hardware/test_hw_199c_depth.py -v -rs
"""
import pytest

from fluke_set_hw import open_session, restore

from metrideck.errors import ProtocolError

pytestmark = pytest.mark.hardware

_WHOLE_SCREEN_SAMPLES = (300, 600, 1200, 1500, 2400, 3000)      # hardware-notes 199C-7, by timebase


def test_hw_199c_depth_and_replay(tmp_path):
    session = open_session("fluke199c", tmp_path)
    meter = session.meter
    try:
        try:
            result = meter.set_settings({"Acquisition": "normal"}, tmp_path / "setup-backups")
            assert result.settings["Acquisition"] == "normal"
            capture, _ = meter.capture("A")
            trace = capture.traces[1]
            assert trace.envelope is None
            assert len(trace.volts) in _WHOLE_SCREEN_SAMPLES

            screens, index = meter.replay_status()
            assert screens >= 2 and index == 0
            meter.replay(-1)
            capture, settings = meter.capture("A")
            trace = capture.traces[1]
            assert trace.envelope is not None and len(trace.volts) == 300
            assert "Fluke partial sweep" not in settings

            # In Replay the count stands still (live it grows, about a screen per sweep): read it there. With n
            # held, -(n - 1) is the oldest screen and -n is refused - the Replay row's spin box stops at -(n - 1).
            # A full buffer holds 100, and the driver itself refuses -100 before anything is sent.
            screens, _ = meter.replay_status()
            meter.replay(-(screens - 1))
            assert meter.replay_status() == (screens, -(screens - 1))
            with pytest.raises(ValueError if screens >= 100 else ProtocolError):
                meter.replay(-screens)

            meter.arm()                                  # AT leaves Replay and empties the buffer, which then
            refilled, index = meter.replay_status()      # refills a screen per sweep (2 by the next RP at 20 µs/div)
            assert index == 0 and refilled < screens
        finally:
            meter.arm()                                  # out of Replay before the setup is put back
            restore(session)
    finally:
        meter.close()
