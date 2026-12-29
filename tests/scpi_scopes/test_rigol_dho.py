"""Tests for Rigol DHO800/DHO900 LAN/TCP oscilloscope driver, preamble decoder, and FakeRigolDHO."""
from __future__ import annotations

import numpy as np
import pytest

from metrideck.errors import DsoError, ProtocolError
from metrideck.instruments.scpi_scopes.rigol_dho import (
    FakeRigolDHO,
    RigolDHO,
    decode_rigol_samples,
    parse_rigol_preamble,
)
from metrideck.transport import FakeScpiTransport


# ---- Preamble parsing & sample decoding ----------------------------------------------------------

def test_rigol_preamble_parse_and_decode_word_and_byte():
    # WORD (12-bit HD packed in uint16)
    pre_w = parse_rigol_preamble("1,0,4000,1,1.25E-6,-2.5E-3,0,2.44140625E-4,0,32768")
    assert pre_w.fmt == 1
    assert pre_w.points == 4000
    assert pre_w.xinc == pytest.approx(1.25e-6)
    assert pre_w.yref == pytest.approx(32768.0)

    codes_w = np.array([32768, 32768 + 4096, 32768 - 4096], dtype="<u2")
    volts_w = decode_rigol_samples(codes_w.tobytes(), pre_w)
    assert volts_w == pytest.approx([0.0, 1.0, -1.0], abs=1e-3)

    # BYTE (8-bit uint8)
    pre_b = parse_rigol_preamble("0,0,1000,1,5.0E-6,-2.5E-3,0,3.125E-2,0,127")
    assert pre_b.fmt == 0
    codes_b = np.array([127, 159, 95], dtype=np.uint8)
    volts_b = decode_rigol_samples(codes_b.tobytes(), pre_b)
    assert volts_b == pytest.approx([0.0, 1.0, -1.0], abs=1e-4)


def test_rigol_preamble_errors():
    with pytest.raises(ProtocolError, match="expected 10 comma fields"):
        parse_rigol_preamble("1,0,1000,1,1e-6")
    with pytest.raises(ProtocolError, match="unsupported Rigol waveform format"):
        parse_rigol_preamble("2,0,1000,1,1e-6,0,0,1e-3,0,127")  # 2 = ASC
    with pytest.raises(ProtocolError, match="xinc"):
        parse_rigol_preamble("1,0,1000,1,0,0,0,1e-3,0,32768")
    with pytest.raises(ProtocolError, match="yinc"):
        parse_rigol_preamble("1,0,1000,1,1e-6,0,0,-1e-3,0,32768")


# ---- FakeRigolDHO chunked 1-based inclusive acquisition ------------------------------------------

def test_rigol_dho_chunked_1based_4ch_word_and_byte():
    sim = FakeRigolDHO(channel_count=4, points=3500)
    for ch in (1, 2, 3, 4):
        sim.ch_state[ch]["on"] = True
    tr = FakeScpiTransport(sim.handle, resource_name="fake://rigol-dho800")
    with RigolDHO(tr, channel_count=4, verify_idn=True, chunk_points=1000) as scope:
        cap = scope.capture(form="WORD")
        assert set(cap.traces.keys()) == {1, 2, 3, 4}
        assert len(cap.ch1.volts) == 3500
        assert cap.ch1.trigger_offset == pytest.approx(1750, abs=2)

        # Verify 1-based inclusive :WAV:STAR / :WAV:STOP chunk boundaries
        starts = [c for c in tr.commands if c.startswith(":WAV:STAR ")]
        stops = [c for c in tr.commands if c.startswith(":WAV:STOP ")]
        # 4 chunks per channel * 4 channels = 16 transfers
        assert len(starts) == 16
        assert starts[:4] == [":WAV:STAR 1", ":WAV:STAR 1001", ":WAV:STAR 2001", ":WAV:STAR 3001"]
        assert stops[:4] == [":WAV:STOP 1000", ":WAV:STOP 2000", ":WAV:STOP 3000", ":WAV:STOP 3500"]

        # Verify waveforms
        assert cap.ch1.vpp() == pytest.approx(2.0, abs=0.05)
        assert cap.ch1.freq() == pytest.approx(1000.0, rel=0.02)
        assert cap.ch2.vpp() == pytest.approx(3.3, abs=0.1)
        assert cap.ch3.vpp() == pytest.approx(1.0, abs=0.05)
        assert np.ptp(cap.ch4.volts) > 0.5

        # BYTE mode + depth thinning covers the full 5 ms window (H1)
        cap_b = scope.capture(channels=[1, 2], depth=1200, form="BYTE")
        assert set(cap_b.traces.keys()) == {1, 2}
        # 3500 pts thinned by ceil(3500/1200)=3 -> 1167 pts covering the full 5 ms window
        assert len(cap_b.ch1.volts) == 1167
        assert len(cap_b.ch1.volts) / cap_b.ch1.srate == pytest.approx(5e-3, rel=0.01)
        assert cap_b.ch1.trigger_index == pytest.approx(len(cap_b.ch1.volts) / 2.0, abs=2)
        assert cap_b.ch1.vpp() == pytest.approx(2.0, abs=0.2)


def test_rigol_dho_raw_mode_stop_restore_and_short_chunk_error():
    """M1 & M2: full-record capture uses RAW + STOP/RUN restore; short chunk raises ProtocolError."""
    sim = FakeRigolDHO(channel_count=4, points=2000)
    sim.running = True
    tr = FakeScpiTransport(sim.handle, resource_name="fake://rigol-raw")
    with RigolDHO(tr, channel_count=4, chunk_points=1000) as scope:
        cap = scope.capture(channels=[1, 2], depth=None)
        assert len(cap.ch1.volts) == 2000
        assert ":WAV:MODE RAW" in tr.commands
        assert ":STOP" in tr.commands
        assert ":RUN" in tr.commands
        assert sim.running is True

        # Depth-limited capture uses NORM without stopping
        tr.commands.clear()
        scope.capture(channels=[1], depth=1000)
        assert ":WAV:MODE NORM" in tr.commands
        assert ":STOP" not in tr.commands

    def _short_handler(cmd: str):
        if cmd.strip().upper() == ":WAV:DATA?":
            return b"#10"
        return sim.handle(cmd)

    tr_bad = FakeScpiTransport(_short_handler, resource_name="fake://rigol-short")
    with RigolDHO(tr_bad, channel_count=4) as scope:
        with pytest.raises(ProtocolError, match="empty/short"):
            scope.capture(channels=[1])


@pytest.mark.parametrize("idn_str", [
    "RIGOL TECHNOLOGIES,DHO802,DHO8A0001,00.01.02",
    "RIGOL TECHNOLOGIES,DHO804,DHO8A0002,00.01.02",
    "RIGOL TECHNOLOGIES,DHO812,DHO8A0003,00.01.02",
    "RIGOL TECHNOLOGIES,DHO814,DHO8A0004,00.01.02",
    "RIGOL TECHNOLOGIES,DHO914,DHO9A0001,00.01.02",
    "RIGOL TECHNOLOGIES,DHO924S,DHO9A0002,00.01.02",
])
def test_rigol_dho_idn_regex_accepts_supported_models(idn_str):
    import re
    assert re.search(RigolDHO.idn_match, idn_str) is not None


def test_rigol_dho_2ch_validation():
    with RigolDHO.open(fake=True, channel_count=2) as scope:
        assert scope.channel_count == 2
        with pytest.raises(ValueError, match=r"channel must be 1\.\.2"):
            scope.set_channel(3, enabled=True)
        scope.set_channel(1, enabled=False)
        scope.set_channel(2, enabled=False)
        with pytest.raises(DsoError, match="no channels are enabled"):
            scope.capture()


# ---- End-to-end Loopback TCP socket tests --------------------------------------------------------

def test_rigol_dho_loopback_tcp_capture_controls_and_settings(loopback_scpi_server):
    sim = FakeRigolDHO(channel_count=4, points=2400)
    with loopback_scpi_server(sim.handle) as srv:
        with RigolDHO.open(f"tcp://127.0.0.1:{srv.port}", timeout_ms=2000) as scope:
            assert "RIGOL" in scope.idn()
            scope.set_channel(1, enabled=True, vdiv=0.5, offset=-0.1, coupling="AC", probe=10.0, bwlimit="20M")
            scope.set_channel(4, enabled=True, vdiv=2.0)
            scope.set_timebase(200e-6, delay_s=0.0)
            scope.set_memory_depth("1M")
            scope.set_trigger(source="CH1", slope="FALLING", level=0.4, mode="NORMAL")
            scope.stop()
            scope.transport.query("*IDN?")
            assert sim.running is False
            scope.run()
            scope.transport.query("*IDN?")
            assert sim.running is True
            scope.single()
            scope.transport.query("*IDN?")
            assert sim.trig_sweep == "SING"
            scope.auto()
            scope.transport.query("*IDN?")
            assert sim.timebase == pytest.approx(500e-6)

            st = scope.settings()
            assert st[":CHANnel1:DISPlay"] == "ON"
            assert st[":CHANnel4:DISPlay"] == "ON"
            assert st[":CHANnel3:DISPlay"] == "OFF"
            assert float(st[":CHANnel1:SCALe"]) == pytest.approx(0.5)
            assert st[":CHANnel1:COUPling"] == "AC"
            assert float(st[":CHANnel1:PROBe"]) == pytest.approx(10.0)
            assert st[":ACQuire:MDEPth"] == "1M"
            assert st[":TRIGger:EDGE:SOURce"] == "CHAN1"

            cap = scope.capture()
            assert set(cap.traces.keys()) == {1, 2, 4}
            assert len(cap.ch1.volts) == 2400
            meas = scope.measure(1)
            assert meas["vpp"] == pytest.approx(2.0, abs=0.08)


def test_rigol_dho_idn_mismatch_rejected(loopback_scpi_server):
    with loopback_scpi_server(lambda cmd: "OTHER,SCOPE,000,1.0" if cmd == "*IDN?" else None) as srv:
        with pytest.raises(DsoError, match="does not match"):
            RigolDHO.open(f"tcp://127.0.0.1:{srv.port}", timeout_ms=1000)


# ---- the reference points of the preamble ------------------------------------------------------------------------------
def test_the_vertical_origin_is_taken_off_too():
    """Rigol: volts = (code - YORigin - YREFerence) * YINCrement."""
    pre = parse_rigol_preamble("1,0,3,1,1e-6,0,0,1e-3,250,32768")
    volts = decode_rigol_samples(np.array([32768, 33018, 33268], dtype="<u2").tobytes(), pre)
    assert volts == pytest.approx([-0.25, 0.0, 0.25])


@pytest.mark.parametrize("xref", [0, 40])
def test_the_trigger_is_where_the_horizontal_reference_puts_it(xref):
    """Rigol: time = (n - XREFerence) * XINCrement + XORigin, and the trigger is at 0 s."""
    sim = FakeRigolDHO(channel_count=4, points=1000)

    def handle(message):
        reply = sim.handle(message)
        if message.strip().upper() == ":WAV:PRE?":
            fields = reply.split(",")
            fields[6] = str(xref)
            return ",".join(fields)
        return reply
    with RigolDHO(FakeScpiTransport(handle, resource_name="fake://rigol-dho800"), channel_count=4) as scope:
        assert scope.capture(channels=[1]).ch1.trigger_index == 500 + xref
