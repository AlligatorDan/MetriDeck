"""Tests for Siglent HD LAN/TCP oscilloscope driver, WAVEDESC decoder, and FakeSiglentHD."""
from __future__ import annotations

import socket
import threading

import numpy as np
import pytest

from metrideck.errors import DsoError, ProtocolError, ScopeTimeout
from metrideck.instruments.scpi_scopes.siglent_hd import (
    WAVEDESC_LEN,
    FakeSiglentHD,
    SiglentHD,
    WaveDesc,
    decode_siglent_samples,
    pack_wavedesc,
    parse_wavedesc,
)
from metrideck.transport import FakeScpiTransport


# ---- Loopback TCP server helper ------------------------------------------------------------------

class _LoopbackScpiServer:
    """Real loopback TCP socket server backed by a FakeSiglentHD / FakeRigolDHO handler."""

    def __init__(self, handler, *, silent_cmds: set[str] | None = None) -> None:
        self._handler = handler
        self._silent_cmds = {c.upper() for c in (silent_cmds or set())}
        self.received: list[str] = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(4)
        self._srv.settimeout(0.1)
        self._stop = threading.Event()
        self._clients: list[socket.socket] = []
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def __enter__(self) -> "_LoopbackScpiServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._stop.set()
        for c in list(self._clients):
            try:
                c.close()
            except OSError:
                pass
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._clients.append(conn)
            threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()

    def _serve_client(self, conn: socket.socket) -> None:
        conn.settimeout(0.1)
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf.extend(data)
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    line = bytes(buf[:idx]).decode("ascii", errors="replace").strip()
                    del buf[: idx + 1]
                    if not line:
                        continue
                    self.received.append(line)
                    if line.upper() in self._silent_cmds:
                        continue
                    reply = self._handler(line)
                    if reply is None:
                        continue
                    if isinstance(reply, bytes):
                        conn.sendall(reply + b"\n")
                    else:
                        conn.sendall((str(reply) + "\n").encode("ascii"))
        finally:
            try:
                conn.close()
            except OSError:
                pass


# ---- WAVEDESC parsing & sample decoding ----------------------------------------------------------

@pytest.mark.parametrize("comm_type,comm_order,adc_bit,code_per_div", [
    (0, 0, 8, 30.0),      # 8-bit BYTE, LSB first (the default)
    (1, 0, 12, 7680.0),   # 12-bit WORD, LSB first
    (1, 1, 12, 7680.0),   # 12-bit WORD, MSB first
    (0, 1, 8, 30.0),      # 8-bit BYTE, MSB first
])
def test_wavedesc_roundtrip_and_sample_decode(comm_type, comm_order, adc_bit, code_per_div):
    orig = WaveDesc(
        comm_type=comm_type,
        comm_order=comm_order,
        points=2048,
        first_point=0,
        sparsing=1,
        vdiv=0.5,
        voffset=0.25,
        code_per_div=code_per_div,
        adc_bit=adc_bit,
        horiz_interval=1e-6,
        horiz_offset=-1.024e-3,
        probe=10.0,
    )
    raw = pack_wavedesc(orig)
    assert len(raw) == WAVEDESC_LEN
    parsed = parse_wavedesc(raw)
    assert parsed.comm_type == orig.comm_type
    assert parsed.comm_order == orig.comm_order
    assert parsed.points == orig.points
    assert parsed.vdiv == pytest.approx(orig.vdiv, rel=1e-6)
    assert parsed.voffset == pytest.approx(orig.voffset, rel=1e-6)
    assert parsed.code_per_div == pytest.approx(orig.code_per_div, rel=1e-6)
    assert parsed.adc_bit == orig.adc_bit
    assert parsed.horiz_interval == pytest.approx(orig.horiz_interval, rel=1e-6)
    assert parsed.horiz_offset == pytest.approx(orig.horiz_offset, rel=1e-9)
    assert parsed.probe == pytest.approx(orig.probe, rel=1e-6)

    # Leading prefix (e.g. "DESC,") before WAVEDESC is stripped cleanly
    prefixed = parse_wavedesc(b"DESC," + raw)
    assert prefixed == parsed

    # Verify decode_siglent_samples formula: volts = code * (vdiv * probe / code_per_div) - voffset * probe
    expected_v = np.array([-5.0, 0.0, 5.0, 10.0], dtype=np.float64)
    eff_vdiv = orig.vdiv * orig.probe
    eff_voffset = orig.voffset * orig.probe
    codes = np.round((expected_v + eff_voffset) * (orig.code_per_div / eff_vdiv))
    if comm_type == 1:
        dtype = ">i2" if comm_order == 1 else "<i2"
        payload = codes.astype(dtype).tobytes()
    else:
        payload = codes.astype("i1").tobytes()
    decoded = decode_siglent_samples(payload, parsed)
    assert np.allclose(decoded, expected_v, atol=eff_vdiv / orig.code_per_div)


def test_wavedesc_errors():
    with pytest.raises(ProtocolError, match="too short"):
        parse_wavedesc(b"WAVEDESC" + b"\x00" * 20)

    bad_ct = bytearray(pack_wavedesc(WaveDesc(1, 0, 100, 0, 1, 1.0, 0.0, 7680.0, 12, 1e-6, 0.0, 1.0)))
    bad_ct[32:34] = b"\x05\x00"
    with pytest.raises(ProtocolError, match="comm_type"):
        parse_wavedesc(bytes(bad_ct))

    bad_dt = bytearray(pack_wavedesc(WaveDesc(1, 0, 100, 0, 1, 1.0, 0.0, 7680.0, 12, 1e-6, 0.0, 1.0)))
    bad_dt[176:180] = b"\x00\x00\x00\x00"
    with pytest.raises(ProtocolError, match="horiz_interval"):
        parse_wavedesc(bytes(bad_dt))


# ---- FakeSiglentHD chunked acquisition (4-ch & 2-ch, WORD & BYTE) --------------------------------

def test_siglent_hd_chunked_4ch_word_and_byte_capture():
    sim = FakeSiglentHD(channel_count=4, points=4000, max_chunk=1000)
    # Enable all 4 channels
    for ch in (1, 2, 3, 4):
        sim.ch_state[ch]["on"] = True
    tr = FakeScpiTransport(sim.handle, resource_name="fake://siglent-sds800x-hd")
    with SiglentHD(tr, channel_count=4, verify_idn=True, chunk_points=1000) as scope:
        cap = scope.capture(width="WORD")
        assert set(cap.traces.keys()) == {1, 2, 3, 4}
        assert cap.ch1 is not None and cap.ch2 is not None and cap.ch3 is not None and cap.ch4 is not None
        assert len(cap.ch1.volts) == 4000
        # 4000 pts / 1000 chunk * 4 channels = 16 :WAVeform:DATA? queries!
        data_cmds = [c for c in tr.commands if c == ":WAVeform:DATA?"]
        assert len(data_cmds) == 16

        # Verify distinct synthesized signals on CH1..CH4
        assert cap.ch1.vpp() == pytest.approx(2.0, abs=0.05)
        assert cap.ch1.freq() == pytest.approx(1000.0, rel=0.02)
        assert cap.ch2.vpp() == pytest.approx(3.3, abs=0.1)
        assert cap.ch3.vpp() == pytest.approx(1.0, abs=0.05)
        assert cap.ch3.freq() == pytest.approx(2000.0, rel=0.02)
        assert np.ptp(cap.ch4.volts) > 0.5

        # BYTE width & thinned depth covers the FULL horizontal window (H1)
        cap_byte = scope.capture(channels=[1, 2], depth=1500, width="BYTE")
        assert set(cap_byte.traces.keys()) == {1, 2}
        # 4000 pts thinned by ceil(4000/1500)=3 -> 1334 pts covering the entire 5 ms window!
        assert len(cap_byte.ch1.volts) == 1334
        assert len(cap_byte.ch1.volts) / cap_byte.ch1.srate == pytest.approx(5e-3, rel=0.01)
        assert cap_byte.ch1.trigger_index == pytest.approx(len(cap_byte.ch1.volts) / 2.0, abs=2)
        assert cap_byte.ch1.vpp() == pytest.approx(2.0, abs=0.15)


@pytest.mark.parametrize("report_thinned_points", [False, True])
def test_siglent_hd_probe_10x_trigger_delay_and_depth_thinning(report_thinned_points):
    """H1, H2, H3, N1: 10x probe scales vdiv/volts, delay places trigger, depth thinning works under both WAVEDESC conventions."""
    sim = FakeSiglentHD(
        channel_count=4,
        points=100_000,
        max_chunk=50_000,
        report_thinned_points=report_thinned_points,
    )
    sim.ch_state[1]["vdiv"] = 10.0  # 10 V/div displayed with 10x probe (1 V/div pre-probe in WAVEDESC)
    sim.ch_state[1]["probe"] = 10.0
    sim.timebase = 500e-6  # 10 div = 5 ms window
    sim.delay = 0.0        # centered trigger
    tr = FakeScpiTransport(sim.handle, resource_name="fake://siglent-sds800x-hd")
    with SiglentHD(tr, channel_count=4, verify_idn=True) as scope:
        # Full capture: centered trigger at middle (50000), vdiv = 10.0 V/div (not 1.0!)
        cap = scope.capture(channels=[1])
        assert cap.ch1.vdiv == pytest.approx(10.0, rel=1e-5)
        assert cap.ch1.trigger_index == pytest.approx(50_000, abs=2)
        assert cap.ch1.vpp() == pytest.approx(2.0, abs=0.08)

        # N1: Thinned capture (100k -> depth=4000, step=25 -> 4000 pts) covers full 5 ms & trigger at middle (2000)!
        cap_thin = scope.capture(channels=[1], depth=4000)
        assert len(cap_thin.ch1.volts) == 4000
        assert len(cap_thin.ch1.volts) / cap_thin.ch1.srate == pytest.approx(5e-3, rel=0.01)
        assert cap_thin.ch1.trigger_index == pytest.approx(2000, abs=2)

        # Shifted trigger delay (+500 us -> 40% of 5 ms window) and off-screen delay (4 ms -> before the record, NOT clamped!)
        scope.set_timebase(500e-6, delay_s=500e-6)
        cap_shifted = scope.capture(channels=[1], depth=4000)
        assert cap_shifted.ch1.trigger_index == pytest.approx(1600, abs=2)

        scope.set_timebase(500e-6, delay_s=4e-3)
        cap_off = scope.capture(channels=[1], depth=4000)
        assert cap_off.ch1.trigger_index == pytest.approx(-1200, abs=2)


@pytest.mark.parametrize("idn_str", [
    "Siglent Technologies,SDS802X HD,SDS8X01,1.1.3.8",
    "Siglent Technologies,SDS804X HD,SDS8X02,1.1.3.8",
    "Siglent Technologies,SDS812X HD,SDS8X03,1.1.3.8",
    "Siglent Technologies,SDS814X HD,SDS8X04,1.1.3.8",
    "Siglent Technologies,SDS822X HD,SDS8X05,1.1.3.8",
    "Siglent Technologies,SDS824X HD,SDS8X06,1.1.3.8",
    "Siglent Technologies,SDS1104X HD,SDS1X01,1.1.3.8",
    "Siglent Technologies,SDS1204X HD,SDS1X02,1.1.3.8",
    "Siglent Technologies,SDS2104X HD,SDS2X01,1.2.2.2",
    "Siglent Technologies,SDS2354X HD,SDS2X02,1.2.2.2",
    "Siglent Technologies,SDS3054X HD,SDS3X01,1.0.1.0",
    "Siglent Technologies,SDS7404A,SDS7X01,1.0.0.1",
])
def test_siglent_hd_idn_regex_accepts_all_supported_models(idn_str):
    import re
    assert re.search(SiglentHD.idn_match, idn_str) is not None


def test_siglent_hd_short_chunk_raises_and_extra_trailing_newlines_over_tcp():
    """M2: short/empty chunk raises ProtocolError; extra \\n\\n after IEEE block over TCP drains cleanly."""
    sim = FakeSiglentHD(channel_count=4, points=1000, max_chunk=500)

    def _short_handler(cmd: str):
        if cmd.strip().upper() == ":WAVEFORM:DATA?":
            return b"#10"  # 0-byte payload
        return sim.handle(cmd)

    tr = FakeScpiTransport(_short_handler, resource_name="fake://short")
    with SiglentHD(tr, channel_count=4) as scope:
        with pytest.raises(ProtocolError, match="empty/short"):
            scope.capture(channels=[1])

    # Extra \n\n trailing terminator after every binary block over real loopback TCP
    def _double_nl_handler(cmd: str):
        res = sim.handle(cmd)
        if isinstance(res, bytes):
            return res + b"\n"  # _LoopbackScpiServer appends another \n -> \n\n
        return res

    with _LoopbackScpiServer(_double_nl_handler) as srv:
        with SiglentHD.open(f"tcp://127.0.0.1:{srv.port}", timeout_ms=2000) as scope:
            cap = scope.capture(channels=[1, 2])
            assert len(cap.ch1.volts) == 1000
            assert len(cap.ch2.volts) == 1000


def test_siglent_hd_full_capture_stops_and_restores_running_state():
    """M1: full-record capture freezes running scope across channels and restores RUN afterwards."""
    sim = FakeSiglentHD(channel_count=4, points=2000, max_chunk=1000)
    sim.running = True
    tr = FakeScpiTransport(sim.handle, resource_name="fake://siglent-run")
    with SiglentHD(tr, channel_count=4) as scope:
        cap = scope.capture(channels=[1, 2], depth=None)
        assert len(cap.ch1.volts) == 2000
        assert ":TRIGger:STOP" in tr.commands
        assert ":TRIGger:RUN" in tr.commands
        assert sim.running is True

        # When already stopped, capture keeps it stopped
        tr.commands.clear()
        sim.running = False
        scope.capture(channels=[1], depth=None)
        assert ":TRIGger:STOP" not in tr.commands
        assert ":TRIGger:RUN" not in tr.commands
        assert sim.running is False


def test_siglent_hd_2ch_rejects_ch3_and_all_channels_off():
    with SiglentHD.open(fake=True, channel_count=2) as scope:
        assert scope.channel_count == 2
        with pytest.raises(ValueError, match=r"channel must be 1\.\.2"):
            scope.set_channel(3, enabled=True)
        scope.set_channel(1, enabled=False)
        scope.set_channel(2, enabled=False)
        with pytest.raises(DsoError, match="no channels are enabled"):
            scope.capture()


# ---- End-to-end Loopback TCP socket tests --------------------------------------------------------

def test_siglent_hd_loopback_tcp_capture_controls_and_settings():
    sim = FakeSiglentHD(channel_count=4, points=2500, max_chunk=1000)
    with _LoopbackScpiServer(sim.handle) as srv:
        with SiglentHD.open(f"tcp://127.0.0.1:{srv.port}", timeout_ms=2000) as scope:
            assert "Siglent" in scope.idn()
            scope.set_channel(1, enabled=True, vdiv=0.5, offset=0.1, coupling="AC", probe=10.0, bwlimit="20M")
            scope.set_channel(3, enabled=True, vdiv=1.0)
            scope.set_timebase(1e-3, delay_s=50e-6)
            scope.set_memory_depth("100k")
            scope.set_trigger(source=1, slope="FALLing", level=0.25, mode="NORMal")
            scope.stop()
            scope.transport.query("*IDN?")
            assert sim.running is False
            scope.run()
            scope.transport.query("*IDN?")
            assert sim.running is True
            scope.single()
            scope.transport.query("*IDN?")
            assert sim.trig_mode == "SINGle"
            scope.auto()
            scope.transport.query("*IDN?")
            assert sim.timebase == pytest.approx(500e-6)

            st = scope.settings()
            assert st[":CHANnel1:DISPlay"] == "ON"
            assert st[":CHANnel3:DISPlay"] == "ON"
            assert st[":CHANnel4:DISPlay"] == "OFF"
            assert float(st[":CHANnel1:SCALe"]) == pytest.approx(0.5)
            assert st[":CHANnel1:COUPling"] == "AC"
            assert float(st[":CHANnel1:PROBe"]) == pytest.approx(10.0)
            assert st[":ACQuire:MDEPth"] == "100k"
            assert st[":TRIGger:EDGE:SOURce"] == "C1"

            cap = scope.capture()
            assert set(cap.traces.keys()) == {1, 2, 3}
            assert len(cap.ch1.volts) == 2500
            meas = scope.measure(1)
            assert meas["vpp"] == pytest.approx(2.0, abs=0.08)
            assert meas["freq"] == pytest.approx(1000.0, rel=0.02)


def test_siglent_hd_idn_mismatch_and_timeout_recovery():
    # Wrong *IDN? rejected unless skip_idn_check=True
    with _LoopbackScpiServer(lambda cmd: "WRONG,MODEL,123,1.0" if cmd == "*IDN?" else None) as srv:
        with pytest.raises(DsoError, match="does not match"):
            SiglentHD.open(f"tcp://127.0.0.1:{srv.port}", timeout_ms=1000)

    # Silent query raises ScopeTimeout and recovers cleanly on next query
    sim = FakeSiglentHD(channel_count=4, points=1000)
    with _LoopbackScpiServer(sim.handle, silent_cmds={":ACQUIRE:MDEPTH?"}) as srv:
        with SiglentHD.open(f"tcp://127.0.0.1:{srv.port}", timeout_ms=250) as scope:
            with pytest.raises(ScopeTimeout):
                scope.transport.query(":ACQuire:MDEPth?")
            # Transport reconnects cleanly after timeout
            assert "Siglent" in scope.idn()
