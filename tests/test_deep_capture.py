import time

import numpy as np
import pytest

from metrideck import hardware as hw
from metrideck.errors import ProtocolError, ScopeTimeout
from metrideck.fake import FakeTransport
from metrideck.scope import Scope
from metrideck.waveform import Capture, Trace


def _scope(two=False):
    s = Scope(FakeTransport())
    s.timebase.scale = 500e-6
    s.ch1.set(enabled=True, scale=2, offset=0)
    s.ch2.enabled = two
    if two:
        s.ch2.set(scale=0.5, offset=0)
        s.gen.set("sine", 3000, 2)
        s.gen.enabled = True
    return s


def _depth(s):
    return int(float(s.transport.query(":ACQuire:POINts?")))


@pytest.mark.parametrize("points", [40_000, 400_000, 4_000_000])
def test_deep_capture_points_and_srate(points):
    s = _scope()
    cap = s.capture(points=points)
    assert cap.points == points == len(cap.ch1.volts)
    assert cap.ch1.srate == pytest.approx(min(points / (16 * 500e-6), hw.SRATE_CAP_1CH), rel=1e-3)
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)
    assert _depth(s) == 4000


def test_two_channel_4M():
    s = _scope(two=True)
    cap = s.capture(points=4_000_000)
    assert len(cap.ch1.volts) == len(cap.ch2.volts) == 4_000_000
    assert cap.ch1.srate == pytest.approx(hw.SRATE_CAP_2CH)
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)
    assert cap.ch2.freq() == pytest.approx(3000, rel=0.01)


def test_8M_two_channels_rejected_before_sending():
    s = _scope(two=True)
    n = len(s.transport.log)
    with pytest.raises(ValueError, match="one-channel only; use 4M"):
        s.capture(points=8_000_000)
    assert not any("POIN" in c and "?" not in c for c in s.transport.log[n:])


def test_8M_one_channel():
    s = _scope()
    cap = s.capture(points=8_000_000)
    assert cap.points == 8_000_000
    assert _depth(s) == 4000


@pytest.mark.parametrize("bad", [5000, 0, -4000, 4e6 + 1, "4M"])
def test_illegal_points_rejected(bad):
    with pytest.raises(ValueError, match="points"):
        _scope().capture(points=bad)


def test_plain_capture_restores_a_front_panel_depth():
    s = _scope()
    s.transport.write(":ACQuire:POINts 400000")         # someone changed it on the front panel
    cap = s.capture()
    assert cap.points == 4000
    assert _depth(s) == 400_000


def test_plain_capture_at_default_depth_does_not_touch_depth():
    s = _scope()
    n = len(s.transport.log)
    s.capture()
    assert not any(c.startswith(":ACQuire:POINts ") for c in s.transport.log[n:])


def test_progress_called_with_monotonic_counts():
    s = _scope(two=True)
    calls = []
    s.capture(points=400_000, progress=lambda done, total: calls.append((done, total)))
    assert len(calls) == 200
    assert all(t == 800_000 for _, t in calls)
    done = [d for d, _ in calls]
    assert done == sorted(done) and done[-1] == 800_000


def test_depth_restored_after_exception_mid_transfer():
    s = _scope()
    s.transport.fail_at_packet = 50
    with pytest.raises(ScopeTimeout):
        s.capture(points=400_000)
    assert _depth(s) == 4000
    assert s.capture().points == 4000             # the scope still answers normally: the transfer was drained


def test_depth_restored_after_keyboardinterrupt():
    s = _scope()

    def boom(done, total):
        if done >= total // 5:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        s.capture(points=400_000, progress=boom)
    assert _depth(s) == 4000
    assert s.capture().points == 4000
    assert s.capture(points=40_000).points == 40_000


def test_fake_jams_on_run_cycle_after_depth_change_mid_transfer():
    # the hazard the drain avoids (docs/hardware-notes.md section 8): pins the fake's model of it
    t = _scope().transport
    t.write(":ACQuire:POINts 400000")
    for _ in range(5):
        t.write(hw.WAVEFORM_QUERY)
        t.read_raw()
    t.write(":ACQuire:POINts 4000")
    assert not t.jammed                           # the old transfer is still there to be read
    t.write(":RUNning OFF")
    t.write(":RUNning ON")
    for _ in range(3):
        t.write(hw.WAVEFORM_QUERY)
        assert t.read_raw() == b"#9000000000"


def test_double_interrupt_leaves_deep_depth_and_next_capture_restores_it(monkeypatch, caplog):
    """Direct USB: Ctrl-C a deep capture, Ctrl-C again in its drain. Restoring the depth now would leave the
    old transfer unfinished after a depth change, and the next run-cycle would jam the unit (probe 10)."""
    from metrideck import scope as scope_mod

    s = _scope()
    t = s.transport

    def interrupted_drain(tr, stall_s=10.0):
        tr.write(hw.WAVEFORM_QUERY)
        tr.read_raw()
        raise KeyboardInterrupt                   # the second Ctrl-C, on the drain's 2nd packet

    packets = []

    def progress(done, total):
        packets.append(done)
        if len(packets) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(scope_mod, "drain_transfer", interrupted_drain)
    with caplog.at_level("WARNING", logger="metrideck"):
        with pytest.raises(KeyboardInterrupt):
            s.capture(points=400_000, progress=progress)
    monkeypatch.undo()
    assert _depth(s) == 400_000 and t.pending_offset and not t.jammed
    msgs = [r.getMessage() for r in caplog.records]
    assert any("memory depth left at 400000 because the abandoned transfer couldn't be finished; "
               "the next capture restores it" in m for m in msgs), msgs
    assert not any("reopen the connection" in m for m in msgs), msgs

    n0 = len(t.log)
    cap = s.capture()
    assert cap.points == 4000 and not t.jammed
    assert _depth(s) == 4000
    first_run = next(i for i in range(n0, len(t.log)) if t.log[i].startswith(":RUNning "))
    assert t.log[n0:first_run].count(hw.WAVEFORM_QUERY) >= 96     # the tail was read before any run-cycle
    assert s.capture(points=40_000).points == 40_000 and _depth(s) == 4000


def test_stall_timeout():
    s = _scope()
    s.transport.delay_per_packet = 0.3
    t0 = time.perf_counter()
    with pytest.raises(ScopeTimeout, match="stalled"):
        s.capture(points=40_000, stall_s=0.1)
    assert time.perf_counter() - t0 < 10
    s.transport.delay_per_packet = 0.0
    assert _depth(s) == 4000


def test_stale_check_compares_total():
    from metrideck.scope import _frame_mismatch
    s = _scope()
    from metrideck.waveform import read_transfer
    m, data = read_transfer(s.transport)
    assert _frame_mismatch(m, {1: True, 2: False}, {1: 2.0}, total=len(data), points=4000) == ""
    msg = _frame_mismatch(m, {1: True, 2: False}, {1: 2.0}, total=len(data), points=400_000)
    assert "4000" in msg and "400000" in msg


def test_stale_wrong_size_frame_is_rejected():
    s = _scope()
    s.transport.stale_points_next = True        # the fake serves one frame at the old depth
    cap = s.capture(points=40_000)              # retried once and accepted
    assert cap.points == 40_000


def test_csv_refuses_large_unless_forced(tmp_path):
    v = np.zeros(1_000_001)
    cap = Capture({1: Trace(1, v, 1e6, 1.0, 0.0)}, True)
    with pytest.raises(ValueError, match="1000000"):
        cap.to_csv(tmp_path / "x.csv")
    small = Capture({1: Trace(1, np.zeros(10), 1e6, 1.0, 0.0)}, True)
    small.to_csv(tmp_path / "s.csv")
    assert len((tmp_path / "s.csv").read_text().splitlines()) == 11


def test_csv_forced(tmp_path):
    cap = Capture({1: Trace(1, np.zeros(1_000_001), 1e6, 1.0, 0.0)}, True)
    cap.to_csv(tmp_path / "x.csv", force=True)
    assert (tmp_path / "x.csv").stat().st_size > 1_000_000


def test_plot_of_4M_is_fast(tmp_path):
    pytest.importorskip("matplotlib")
    # Warm up matplotlib (and its cold-runner font cache) before timing the 4M-point downsampling/plot.
    Capture({1: Trace(1, np.zeros(2), 1e6, 1.0, 0.0)}, True).plot(tmp_path / "warm.png")
    n = 4_000_000
    cap = Capture({1: Trace(1, np.where(np.arange(n) % 250_000 < 125_000, 5.0, 0.0), 250e6, 2.0, 0.0)}, True)
    t0 = time.perf_counter()
    cap.plot(tmp_path / "p.png")
    assert time.perf_counter() - t0 < 5
    assert (tmp_path / "p.png").stat().st_size > 1000


def test_deep_capture_then_find_glitch():
    s = _scope()
    s.transport.glitches = [(3.2e-3, 10e-6)]
    cap = s.capture(points=400_000)
    # 20 us: an inverted 10 us stretch next to a real edge can also leave a short fragment of the square
    ev = cap.ch1.find.pulses(width_lt=20e-6) + cap.ch1.find.pulses(width_lt=20e-6, polarity="negative")
    assert len(ev) == 1
    assert ev[0].time == pytest.approx(3.2e-3, abs=1e-6)
    assert ev[0].width == pytest.approx(10e-6, abs=1e-7)


def test_deep_capture_leaves_scope_running():
    s = _scope()
    s.capture(points=40_000)
    assert s.running


def _queries_before(log, start, cmd):
    """Waveform queries in log[start:] before the first `cmd` written after `start`."""
    end = log.index(cmd, start)
    return log[start:end].count(hw.WAVEFORM_QUERY)


def test_fresh_scope_finishes_a_transfer_left_in_progress():
    # another program (or one killed after a direct-USB double Ctrl-C) left a 400K transfer part-read: changing
    # the depth and run-cycling now would jam the scope (docs/hardware-notes.md section 8)
    t = _scope().transport
    t.write(":ACQuire:POINts 400000")
    for _ in range(5):
        t.write(hw.WAVEFORM_QUERY)
        t.read_raw()
    s = Scope(t)                                  # a new program
    start = len(t.log)
    cap = s.capture()
    assert cap.points == 4000 and not t.jammed
    # a smaller depth is set first (no run-cycle: safe), then the peek finds the old tail and drains it
    assert t.log.index(":ACQuire:POINts 4000", start) < t.log.index(hw.WAVEFORM_QUERY, start)
    assert _queries_before(t.log, start, ":RUNning OFF") == 95
    assert _depth(s) == 400_000                   # the depth it found is put back


def test_fresh_scope_at_a_deep_depth_peeks_one_shallow_frame():
    # the front panel left 400K and nothing is pending: a plain capture() must not read a whole 400K frame
    s0 = _scope()
    s0.transport.write(":ACQuire:POINts 400000")
    s0.capture(points=400_000)                    # a complete deep frame: the fake's last frame is 400K
    t = s0.transport
    s = Scope(t)
    start = len(t.log)
    assert s.capture().points == 4000
    assert t.log[start:].count(hw.WAVEFORM_QUERY) <= 3    # peek (a 4K frame), the restart's empty one, the read
    assert not t.jammed and _depth(s) == 400_000


def test_part_read_transfer_reading_as_stopped_is_finished_before_the_live_check(monkeypatch):
    # on the unit :RUNning? reads OFF while a deep transfer is part-read: that must not look like "stopped"
    t = _scope().transport
    t.write(":ACQuire:POINts 40000")
    for _ in range(3):
        t.write(hw.WAVEFORM_QUERY)
        t.read_raw()
    real = type(t)._query

    def query(self, key, arg):
        if key == "RUNN" and self.pending_offset:
            return "OFF"
        return real(self, key, arg)
    monkeypatch.setattr(type(t), "_query", query)
    s = Scope(t)
    assert s.capture(points=400_000).points == 400_000
    assert not t.jammed and _depth(s) == 40_000


def test_depth_change_peeks_once_and_drains_nothing_normally():
    s = _scope()
    t = s.transport
    start = len(t.log)
    assert s.capture(points=40_000).points == 40_000
    assert _queries_before(t.log, start, ":ACQuire:POINts 40000") == 1   # the peek: a complete 4K frame
    start = len(t.log)
    assert s.capture(points=40_000).points == 40_000
    assert _queries_before(t.log, start, ":ACQuire:POINts 40000") == 0   # it finished its own last transfer
    assert not t.jammed and _depth(s) == 4000


def test_peek_after_an_interrupted_capture_whose_drain_finished():
    s = _scope()

    def boom(done, total):
        if done >= total // 5:
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        s.capture(points=400_000, progress=boom)
    t = s.transport
    start = len(t.log)
    assert s.capture(points=40_000).points == 40_000
    assert _queries_before(t.log, start, ":ACQuire:POINts 40000") == 0   # drained: nothing in progress


def test_failed_finish_of_an_abandoned_transfer_keeps_the_deep_depth(monkeypatch, caplog):
    """Direct USB, after a double Ctrl-C: if the next capture can't finish the old transfer either, it must not
    put the small depth back (a depth change plus its run-cycle would jam the scope)."""
    from metrideck import scope as scope_mod

    s = _scope()
    t = s.transport
    real_drain = scope_mod.drain_transfer

    def interrupted_drain(tr, stall_s=10.0):
        tr.write(hw.WAVEFORM_QUERY)
        tr.read_raw()
        raise KeyboardInterrupt

    def progress(done, total):
        if done >= 12_000:
            raise KeyboardInterrupt

    monkeypatch.setattr(scope_mod, "drain_transfer", interrupted_drain)
    with pytest.raises(KeyboardInterrupt):
        s.capture(points=400_000, progress=progress)
    fails = []

    def fails_once(tr, stall_s=10.0):
        if not fails:
            fails.append(1)
            raise ScopeTimeout("abandoned waveform transfer did not finish (test)")
        return real_drain(tr, stall_s=stall_s)
    monkeypatch.setattr(scope_mod, "drain_transfer", fails_once)
    with caplog.at_level("WARNING", logger="metrideck"):
        cap = s.capture()
    assert fails and cap.points == 4000 and not t.jammed
    assert _depth(s) == 400_000                   # kept, not put back to 4000
    msgs = [r.getMessage() for r in caplog.records]
    assert any("memory depth left at 400000" in m for m in msgs), msgs


def test_a_capture_at_the_interrupted_depth_recovers_a_jam():
    # the documented recovery (probe 10 C/E): the old transfer resumes at its cursor and is read to the end
    t = _scope().transport
    t.write(":ACQuire:POINts 400000")
    for _ in range(10):
        t.write(hw.WAVEFORM_QUERY)
        t.read_raw()
    t.write(":ACQuire:POINts 4000")
    t.write(":RUNning OFF")
    t.write(":RUNning ON")
    assert t.jammed
    s = Scope(t)
    assert s.capture(points=400_000).points == 400_000
    assert not t.jammed
    assert s.capture().points == 4000 and _depth(s) == 4000
