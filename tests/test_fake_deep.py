import time

import numpy as np
import pytest

from hantek_dso2000 import hardware as hw
from hantek_dso2000.analysis import pulses
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.waveform import counts_to_volts, deinterleave, parse_header, read_transfer


def _fake(chans=1, points=4000, tb=500e-6):
    t = FakeTransport()
    for c in [":CHANnel1:SCALe 2", ":CHANnel1:OFFSet 0", f":TIMebase:SCALe {tb}",
              f":CHANnel2:DISPlay {1 if chans == 2 else 0}", ":CHANnel2:SCALe 0.5", ":CHANnel2:OFFSet 0",
              ":DDS:TYPE SINE", ":DDS:FREQ 3000", ":DDS:AMP 2", ":DDS:SWITch ON", f":ACQuire:POINts {points}"]:
        t.write(c)
    return t


def _packets(t):
    """Every packet of one transfer: (header, payload length)."""
    out = []
    while True:
        t.write(hw.WAVEFORM_QUERY)
        p = t.read_raw()
        h = parse_header(p)
        out.append((h, len(p) - hw.HEADER_LEN))
        if h.offset + out[-1][1] >= h.total:
            return out


def test_constants():
    assert hw.DEPTHS == (4_000, 40_000, 400_000, 4_000_000, 8_000_000)
    assert hw.SRATE_CAP_1CH == 250e6 and hw.SRATE_CAP_2CH == 125e6


@pytest.mark.parametrize("points,chans", [(40_000, 1), (400_000, 2), (4_000_000, 1), (4_000_000, 2)])
def test_fake_deep_transfer_layout(points, chans):
    t = _fake(chans, points)
    assert t.query(":ACQuire:POINts?").strip() == str(points)
    pk = _packets(t)
    h0 = pk[0][0]
    assert h0.offset == 0 and h0.total == points * chans
    assert all(n == 4000 for _, n in pk)
    assert [h.offset for h, _ in pk] == list(range(0, points * chans, 4000))
    cap = hw.SRATE_CAP_1CH if chans == 1 else hw.SRATE_CAP_2CH
    assert h0.meta.srate == pytest.approx(min(points / (16 * 500e-6), cap), rel=1e-3)


def test_fake_two_channel_deep_interleave():
    t = _fake(2, 400_000)
    meta, data = read_transfer(t, max_packets=400)
    ch = deinterleave(data, meta.enabled)
    v1 = counts_to_volts(ch[1], 2.0, 0.0)
    v2 = counts_to_volts(ch[2], 0.5, 0.0)
    assert len(v1) == len(v2) == 400_000
    assert v1.max() > 4 and v1.min() < 0.5            # CH1 square
    assert abs(v2).max() < 1.2 and v2.max() > 0.8     # CH2 1 Vpk sine


def test_fake_8M_two_channels_reads_back_4M():
    t = _fake(2, 8_000_000)
    assert t.query(":ACQuire:POINts?").strip() == "4000000"
    assert _packets(t)[0][0].total == 8_000_000        # 2 x 4M


def test_fake_8M_one_channel():
    t = _fake(1, 8_000_000)
    assert t.query(":ACQuire:POINts?").strip() == "8000000"


def test_fake_illegal_depth_ignored():
    t = _fake(1, 400_000)
    t.write(":ACQuire:POINts 12345")
    assert t.query(":ACQuire:POINts?").strip() == "400000"


def test_fake_injected_glitch_appears_at_its_time():
    t = _fake(1, 400_000)
    t.glitches = [(3.2e-3, 10e-6)]
    meta, data = read_transfer(t, max_packets=200)
    v = counts_to_volts(deinterleave(data, meta.enabled)[1], 2.0, 0.0)
    ev = pulses(v, meta.srate, width_lt=50e-6) + pulses(v, meta.srate, width_lt=50e-6, polarity="negative")
    assert len(ev) == 1
    assert ev[0].time == pytest.approx(3.2e-3, abs=2 / meta.srate)
    assert ev[0].width == pytest.approx(10e-6, abs=2 / meta.srate)


def test_fake_delay_per_packet():
    t = _fake(1, 40_000)
    t.delay_per_packet = 0.02
    t0 = time.perf_counter()
    read_transfer(t)
    assert time.perf_counter() - t0 >= 10 * 0.02


def test_fake_4k_path_unchanged():
    t = _fake(2, 4000)
    meta, data = read_transfer(t)
    assert len(data) == 8000
    assert meta.srate == pytest.approx(4000 / (16 * 500e-6))


# ---- an abandoned transfer, a depth change and a run-cycle (probe 10, docs/hardware-notes.md section 8) ----

def _part_read(t, n=3, points=400_000):
    t.write(f":ACQuire:POINts {points}")
    for _ in range(n):
        t.write(hw.WAVEFORM_QUERY)
        t.read_raw()


def _next(t):
    t.write(hw.WAVEFORM_QUERY)
    return parse_header(t.read_raw())


def _run_cycle(t):
    t.write(":RUNning OFF")
    t.write(":RUNning ON")


def _jammed_fake():
    t = _fake()
    _part_read(t)
    t.write(":ACQuire:POINts 4000")
    _run_cycle(t)
    return t


def test_fake_depth_change_mid_transfer_keeps_sending_the_old_transfer():
    # probe 10 case C: the old transfer's packets (old total) keep coming and finish; then a run-cycle is normal
    t = _fake()
    _part_read(t)
    t.write(":ACQuire:POINts 4000")
    assert not t.jammed
    h = _next(t)
    assert (h.offset, h.total) == (12_000, 400_000)
    rest = _packets(t)
    assert len(rest) == 96 and {p[0].total for p in rest} == {400_000}
    _run_cycle(t)
    assert not t.jammed
    assert len(read_transfer(t)[1]) == 4000


def test_fake_drain_then_depth_change_and_run_cycle_is_normal():
    # probe 10 case E
    from hantek_dso2000.waveform import drain_transfer
    t = _fake()
    _part_read(t)
    assert drain_transfer(t) == 97
    t.write(":ACQuire:POINts 4000")
    _run_cycle(t)
    assert not t.jammed and len(read_transfer(t)[1]) == 4000


def test_fake_run_cycle_after_depth_change_mid_transfer_jams():
    # probe 9d F/G: only empty packets from then on
    t = _jammed_fake()
    assert t.jammed
    assert all(_next(t).empty for _ in range(20))


def test_fake_run_cycle_mid_transfer_without_depth_change_does_not_jam():
    t = _fake()
    _part_read(t)
    _run_cycle(t)
    assert not t.jammed
    assert t.empty_packets == 1 and _next(t).empty      # the restart's not-ready packet
    h = _next(t)
    assert (h.offset, h.total) == (12_000, 400_000)


def test_fake_reopen_does_not_clear_the_jam():
    # probe 10 cases A, B, D: closing and reopening the USB session leaves it jammed
    t = _jammed_fake()
    t.close()
    t.closed = False                                    # the same unit, opened again
    assert t.jammed
    assert all(_next(t).empty for _ in range(20))
    _run_cycle(t)
    assert t.jammed and _next(t).empty


def test_fake_jam_resumes_the_old_transfer_at_its_own_depth():
    # probe 10 cases C/E (and 9d G): after a jam, setting the abandoned transfer's depth and run-cycling resumed
    # that transfer at its cursor (offset 40 000 after 10 packets read); it could then be read to the end
    from hantek_dso2000.waveform import drain_transfer
    t = _jammed_fake()                                  # abandoned at 400K after 3 packets
    t.write(":ACQuire:POINts 40000")
    _run_cycle(t)
    assert t.jammed and _next(t).empty                  # another deep depth doesn't resume it
    t.write(":ACQuire:POINts 400000")
    assert t.jammed and _next(t).empty                  # nor the right depth without a run-cycle
    _run_cycle(t)
    assert not t.jammed
    h = _next(t)
    while h.empty:                                      # the restart's not-ready packet
        h = _next(t)
    assert (h.offset, h.total) == (12_000, 400_000)     # the old transfer, at its cursor
    assert drain_transfer(t) == 96
    t.write(":ACQuire:POINts 4000")
    _run_cycle(t)
    assert not t.jammed and len(read_transfer(t)[1]) == 4000
