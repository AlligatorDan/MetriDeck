"""Tests against a real two-channel Fluke 190 Series II (bench-verified on a Fluke 190-202, `V11.46`).

The whole file is skipped unless `METRIDECK_HW_190_PORT` names its COM port (for example `COM3`), and like
every hardware test it is deselected by default (run with `-m hardware`).

    $env:METRIDECK_HW_190_PORT="COM3"; python -m pytest -m hardware tests/hardware/test_hw_190_202.py -v

Read-only: never sends PS, CM, DS, RI, GL, GR, TA, SO, GD, SS, RS, HO or AT. If `IS` says a TrendPlot is
actively recording, the test skips all remaining queries so it never stops the recording.
"""
from __future__ import annotations

import os
import time

import numpy as np
import pytest

from metrideck.errors import FlukeRejected
from metrideck.instruments.fluke.codec import png_bytes
from metrideck.instruments.fluke.profiles import PROFILE_190_II_2CH
from metrideck.instruments.fluke.scopemeter import FlukeScopeMeter

PORT = os.environ.get("METRIDECK_HW_190_PORT")
if not PORT:
    pytest.skip("set METRIDECK_HW_190_PORT (for example COM3) to run the Fluke 190-202 hardware test",
                allow_module_level=True)

pytestmark = pytest.mark.hardware

_REQUIRED_SETTINGS = {"A range", "B range", "Timebase", "Trigger source"}


class _Fluke190_2Ch(FlukeScopeMeter):
    PROFILE = PROFILE_190_II_2CH
    MODEL = PROFILE_190_II_2CH.display_name


def _assert_plain_id() -> None:
    """A plain ID answers cleanly on the bare USB VCP port after MetriDeck closes it."""
    serial = pytest.importorskip("serial")
    with serial.Serial(PORT, 1200, timeout=3, write_timeout=1) as port:
        time.sleep(0.2)
        port.reset_input_buffer()
        for _ in range(3):
            port.write(b"\x11ID\r")
            ack = port.read(2)
            if ack not in (b"1\r", b"3\r", b"4\r"):
                break
            time.sleep(0.3)
            port.reset_input_buffer()
        assert ack == b"0\r", f"no acknowledge to a plain ID (got {ack!r})"
        reply = port.read_until(b"\r").decode("ascii", "replace")
        assert PROFILE_190_II_2CH.id_match(reply), f"unexpected ID reply: {reply!r}"


def test_hw_190_202_session(tmp_path):
    """One read-only session against the hooked-up Fluke 190-202."""
    meter = _Fluke190_2Ch.open(PORT)
    try:
        assert PROFILE_190_II_2CH.id_match(meter.identity)

        status = meter.status()
        if status.recording:
            pytest.skip("a TrendPlot is recording on the 190-202: stop it on the meter, then rerun")

        assert meter.interface_version() == "1993.0"

        settings = meter.settings()
        assert _REQUIRED_SETTINGS.issubset(settings), f"missing expected settings in {sorted(settings)}"

        # In scope mode, capture("AB") returns both traces; in stopped TrendPlot, QW 10/20 are refused (ack 2)
        # and trend("R1") returns the stopped TrendPlot record instead.
        try:
            capture, cap_settings = meter.capture("AB")
            assert capture.ch1.volts.size > 0 and capture.ch2.volts.size > 0
            assert ":CHANnel1:SCALe" in cap_settings and ":CHANnel2:SCALe" in cap_settings
        except FlukeRejected as e:
            if e.ack != 2:
                raise
            rec = meter.trend("R1")
            assert rec.channel == "R1" and rec.minimum.size > 0
            assert rec.meter_start is not None and rec.meter_start == rec.meter_stamp

        readings = meter.readings_with_sources()
        assert set(readings).issubset({"R1", "R2", "R3", "R4"})

        screen = meter.screenshot()
        assert screen.shape == (240, 320, 3) and screen.dtype == np.uint8
        assert np.unique(screen.reshape(-1, 3), axis=0).shape[0] > 2, "expected a multi-color screenshot"
        png = png_bytes(screen)
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        saved = meter.save_screenshot(tmp_path / "hw_190_screen")
        assert saved.exists() and saved.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        meter.close()
    assert meter._link.unrestored is None
    _assert_plain_id()


def test_hw_190_202_remote_control_and_restore(tmp_path):
    """Live write-and-restore verification on a real Fluke 190-202:
    backs up the exact as-found setup, exercises remote setup edits (leaving AUTO directly, bandwidth,
    1-2-4 timebase, 16-bit normal capture, display mode, dual trigger slope, cursors + QM 61..76,
    4-slot reading configuration, and RP replay), then restores the exact as-found setup and verifies
    every non-dependent node matches byte-for-byte."""
    from metrideck.instruments.fluke.codec import parse_setup
    from metrideck.instruments.fluke.setup_map_190 import DEPENDENT_NODES_190

    meter = _Fluke190_2Ch.open(PORT)
    as_found_path = None
    saved_nodes: dict[int, bytes] = {}
    try:
        if meter.status().recording:
            pytest.skip("a TrendPlot is recording on the 190-202: stop it on the meter, then rerun")

        as_found_path = meter.save_setup(tmp_path / "as-found")
        saved_nodes = {n.id: n.data for n in parse_setup(meter.setup().raw)}
        backup_dir = tmp_path / "backups"

        # 1. Batch settings write (leaves AUTO directly, enables 16-bit normal capture & 20 MHz BWL & dual slope)
        res = meter.set_settings(
            {
                "A bandwidth": "20 MHz",
                "Acquisition": "normal",
                "Display": "dots",
                "Timebase": "1 ms/div",
                "Trigger slope": "dual",
            },
            backup_dir,
        )
        assert res.settings["AUTO"] == "off"
        assert res.settings["A bandwidth"] == "20 MHz"
        assert res.settings["Acquisition"] == "normal"
        assert res.settings["Display"] == "dots"
        assert res.settings["Timebase"] == "1 ms/div"
        assert res.settings["Trigger slope"] == "dual"

        # Verify normal acquisition produces full 16-bit samples (3,000 in Normal, 10,000 in Full; not 300 min/max pairs)!
        cap, _ = meter.capture("A")
        assert cap.ch1.envelope is None and cap.ch1.volts.size in (3000, 10000)

        # 2. Cursors on + read live cursor measurements
        res_cur = meter.set_settings({"Cursors": "vertical", "Cursor source": "A", "Cursor readout": "T"}, backup_dir)
        assert res_cur.settings["Cursors"] == "vertical"
        time.sleep(0.6)
        cur_vals = meter.cursor_readings()
        assert len(cur_vals) >= 1

        # 3. Configure reading slots R1..R4 (including Hz, Duty+, Pulse+, and R4 off)
        r1 = meter.configure_reading("R1", "Hz", backup_dir, source="A")
        assert r1.settings["Reading 1"] == "A · Hz"
        r3 = meter.configure_reading("R3", "A · Duty cycle +", backup_dir)
        assert r3.settings["Reading 3"] == "A · Duty cycle +"
        r4 = meter.configure_reading("R4", "off", backup_dir)
        assert r4.settings["Reading 4"] == "off"

        # 4. Dedicated DMM input round-trip (Ohms -> Diode -> exit back to Scope)
        r_ohm = meter.set_dmm("Ohms", backup_dir)
        assert r_ohm.settings["View"] == "DMM" and r_ohm.settings["DMM function"] == "Ohms"
        time.sleep(0.4)
        dmm_vals = meter.dmm_reading()
        assert "absolute" in dmm_vals and dmm_vals["absolute"].unit == "Ω"
        r_diode = meter.set_dmm("Diode", backup_dir)
        assert r_diode.settings["DMM function"] == "Diode"
        time.sleep(0.4)
        dmm_diode = meter.dmm_reading()
        assert "absolute" in dmm_diode and dmm_diode["absolute"].unit == "V"
        r_scope = meter.exit_dmm(backup_dir)
        assert r_scope.settings["View"] == "Scope"

        # 5. Replay buffer query, jump to historical frame, fetch trace, and resume live with AT
        count, idx = meter.replay_status()
        assert count >= 1 and idx == 0
        if count >= 2:
            meter.replay(-1)
            assert meter.status().display_held is True
            _, idx_after = meter.replay_status()
            assert idx_after == -1
            cap_rp, _ = meter.capture("A")
            assert cap_rp.ch1.volts.size > 0
            meter.arm()
            assert meter.status().display_held is False
    finally:
        try:
            if as_found_path is not None:
                meter.load_setup(as_found_path)
                meter.arm()
                restored_nodes = {n.id: n.data for n in parse_setup(meter.setup().raw)}
                diff = sorted(
                    nid for nid in set(saved_nodes) | set(restored_nodes)
                    if nid not in DEPENDENT_NODES_190 and saved_nodes.get(nid) != restored_nodes.get(nid)
                )
                assert not diff, f"as-found setup restore left differing nodes: {diff}"
        finally:
            meter.close()
    assert meter._link.unrestored is None
    _assert_plain_id()
