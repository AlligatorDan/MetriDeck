"""Regression tests for the final-review findings on the deep-capture branch."""
import numpy as np
import pytest
from click.testing import CliRunner

from hantek_dso2000 import hardware as hw
from hantek_dso2000.analysis import UnusableSignal, outside, runts
from hantek_dso2000.cli import main
from hantek_dso2000.errors import CheckFailed, DsoError, NoTrigger
from hantek_dso2000.fake import FakeTransport
from hantek_dso2000.scope import Scope
from hantek_dso2000.waveform import read_transfer


def _scope():
    s = Scope(FakeTransport())
    s.timebase.scale = 500e-6
    s.ch1.set(enabled=True, scale=2, offset=0)
    s.ch2.enabled = False
    return s


def _depth(s):
    return int(float(s.transport.query(":ACQuire:POINts?")))


# 1: Ctrl-C right after the offset-0 packet arrived, before progress ran
def test_interrupt_on_first_packet_still_drains(monkeypatch):
    s = _scope()
    t = s.transport
    real = t.read_raw
    fired = []

    def read_raw():
        pkt = real()
        if not fired and pkt[:2] == b"#9" and pkt[2:11] != b"000000000" and int(pkt[20:29]) == 0 \
                and int(pkt[11:20]) == 400_000:
            fired.append(1)
            raise KeyboardInterrupt
        return pkt

    monkeypatch.setattr(t, "read_raw", read_raw)
    with pytest.raises(KeyboardInterrupt):
        s.capture(points=400_000)
    assert fired and not t.jammed
    assert _depth(s) == 4000
    assert s.capture().points == 4000


def test_interrupt_while_waiting_for_trigger_does_not_drain(monkeypatch):
    s = _scope()
    s.trigger.sweep = "normal"
    s.trigger.edge(source=2, level=0.5)      # CH2 has no signal (generator off): only empty packets
    with pytest.raises(NoTrigger):
        s.capture(points=40_000, timeout_s=0.3)
    assert _depth(s) == 4000


# 2: --csv with a deep capture is refused before reading, and the npz is not lost
def test_cli_csv_with_4M_refused_before_capture(tmp_path):
    r = CliRunner().invoke(main, ["--fake", "capture", "--points", "4M", "--csv", str(tmp_path / "x.csv"),
                                  "--npz", str(tmp_path / "x.npz")])
    assert r.exit_code == 2
    assert "--npz" in r.output
    assert "reading" not in r.stderr              # refused before any transfer


def test_capture_saves_npz_before_csv(tmp_path, monkeypatch):
    from hantek_dso2000.waveform import Capture
    monkeypatch.setattr(Capture, "to_csv", lambda self, *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r = CliRunner().invoke(main, ["--fake", "capture", "--csv", str(tmp_path / "x.csv"),
                                  "--npz", str(tmp_path / "x.npz")])
    assert r.exit_code == 2
    assert (tmp_path / "x.npz").exists()


# 3: runts / outside on nonsense thresholds or a dead line are not a pass
def test_runts_thresholds_the_signal_never_reaches_raise():
    v = np.where(np.arange(20_000) % 1000 < 500, 5.0, 0.0)
    with pytest.raises(UnusableSignal):
        runts(v, 1e6, low=10, high=20)
    with pytest.raises(UnusableSignal):
        runts(v, 1e6, low=-3, high=-1, polarity="negative")


def test_runts_and_outside_flat_signal_raise_with_count():
    flat = np.zeros(4000)
    with pytest.raises(UnusableSignal, match="too small"):
        runts(flat, 1e6, low=1, high=4, count=0.08)
    with pytest.raises(UnusableSignal, match="too small"):
        outside(flat, 1e6, lo=-1, hi=1, count=0.08)
    assert outside(flat, 1e6, lo=-1, hi=1) == []      # plain arrays without count: unchanged


def test_check_runts_nonsense_thresholds_fails():
    with pytest.raises(CheckFailed) as e:
        _scope().check_no_events(1, "runts", low=10, high=20)
    assert e.value.value is None


def test_check_outside_on_dead_line_fails():
    s = _scope()
    s.ch2.set(enabled=True, scale=0.5, offset=0)        # generator off: flat
    with pytest.raises(CheckFailed) as e:
        s.check_no_events(2, "outside", lo=-1, hi=1)
    assert e.value.value is None


def test_cli_find_runts_nonsense_exit_1():
    r = CliRunner().invoke(main, ["--fake", "find", "ch1", "runts", "low=50", "high=60"])
    assert r.exit_code == 1, r.output


# 4: a failing depth restore must not hide the original exception
def test_restore_failure_keeps_keyboardinterrupt(monkeypatch):
    s = _scope()
    real = s._set_depth
    calls = []

    def set_depth(n):
        calls.append(n)
        if len(calls) == 2:
            raise DsoError("restore failed")
        return real(n)

    monkeypatch.setattr(s, "_set_depth", set_depth)

    def boom(done, total):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        s.capture(points=40_000, progress=boom)


def test_interrupt_inside_set_depth_restores(monkeypatch):
    s = _scope()
    real = s._set_depth
    calls = []

    def set_depth(n):
        calls.append(n)
        real(n)
        if len(calls) == 1:
            raise KeyboardInterrupt                  # after the write, before the read
    monkeypatch.setattr(s, "_set_depth", set_depth)
    with pytest.raises(KeyboardInterrupt):
        s.capture(points=400_000)
    assert _depth(s) == 4000


# 5: an explicit deep capture on a stopped scope is refused, not a silent 4K frame
def test_deep_capture_on_stopped_scope_refused():
    s = _scope()
    s.capture()
    s.running = False
    with pytest.raises(DsoError, match="stopped"):
        s.capture(points=400_000)
    assert _depth(s) == 4000


def test_cli_find_on_stopped_scope_is_error():
    # each CLI command opens a fresh fake, so stop it through the raw command first is not possible;
    # use the library path the CLI uses
    from hantek_dso2000 import cli
    s = _scope()
    s.running = False
    with pytest.raises(DsoError, match="stopped"):
        cli._trace(None, lambda: s, 1, None, None, 1.0)


# 7: no trigger after discarding an abandoned tail is NoTrigger, not a stall
def test_no_trigger_after_tail_is_notrigger():
    t = FakeTransport()
    t.write(":TIMebase:SCALe 0.0005")
    t.write(":ACQuire:POINts 40000")
    for _ in range(3):                                   # abandon a transfer after 3 packets
        t.write(hw.WAVEFORM_QUERY)
        t.read_raw()
    t.write(":TRIGger:SWEep NORMal")
    t.write(":TRIGger:EDGe:SOURce CHANnel2")             # no signal there: no more triggers
    with pytest.raises(NoTrigger):
        read_transfer(t, timeout_s=0.5, stall_s=0.2)


# 8: dso find with no trigger is a failed check (1), not an error (2)
def test_cli_find_no_trigger_exit_1():
    from hantek_dso2000 import cli
    s = _scope()
    s.trigger.sweep = "normal"
    s.trigger.edge(source=2, level=0.5)
    runner = CliRunner()
    import unittest.mock as um
    with um.patch.object(cli, "_open", lambda ctx: s):
        r = runner.invoke(main, ["--fake", "find", "ch1", "pulses", "width_lt=1m", "--wait", "0.3"])
    assert r.exit_code == 1, r.output
    assert "no trigger" in r.output.lower()
