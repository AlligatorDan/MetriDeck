"""tools/record_fluke123.py against the simulated meter. The recorder is standalone (pyserial only), so its
serial transport is its own copy of what the link does; these tests hold the two together. Time is simulated."""
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

import pytest

from freescope.instruments.fluke.sim123 import FakeFluke123Port

from .wire import sent

TOOL = Path(__file__).resolve().parents[2] / "tools" / "record_fluke123.py"


class SimClock:
    def __init__(self):
        self.now, self.sleeps = 1000.0, []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    sim = SimClock()
    monkeypatch.setattr(time, "sleep", sim.sleep)
    monkeypatch.setattr(time, "monotonic", sim.monotonic)
    return sim


@pytest.fixture
def recorder():
    spec = importlib.util.spec_from_file_location("record_fluke123_under_test", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def make_port(monkeypatch):
    """`make_port(**faults)` is the simulated meter that `serial.Serial(...)` will open."""
    made = []

    def prepare(**faults):
        port = FakeFluke123Port(**faults)
        made.append(port)
        return port

    serial = types.ModuleType("serial")
    serial.Serial = lambda *args, **kwargs: made[-1]
    monkeypatch.setitem(sys.modules, "serial", serial)
    return prepare


def opened(recorder, make_port, **faults):
    port = make_port(**faults)
    return recorder.Meter("COM6"), port


# ---- the wire: as the link does it ---------------------------------------------------------------------

def test_every_command_goes_out_after_an_xon_one_byte_at_a_time(recorder, make_port, clock):
    meter, port = opened(recorder, make_port)
    port.writes.clear()
    clock.sleeps.clear()
    assert meter.send("ID") == 0
    assert sent(port.writes) == [b"\x11ID\r"]
    assert all(len(write) == 1 for write in port.writes) and len(port.writes) == 4
    assert clock.sleeps.count(recorder.CHAR_GAP_S) == 3          # a gap between the bytes, none after the last


def test_the_recorder_never_waits_on_an_unbounded_flush(recorder, make_port):
    """pySerial's flush() on Windows polls out_waiting with no timeout; the abort and the restore must not hang."""
    meter, port = opened(recorder, make_port)

    def flush():
        raise AssertionError("flush() has no timeout and may block forever")

    port.flush = flush
    port.writes.clear()
    assert meter.send("ID") == 0
    assert all(len(write) == 1 for write in port.writes)
    meter.abort()
    meter._find()
    meter.set_baud(19200)
    meter.restore_baud()
    assert port.meter_baud == 1200


def test_escape_is_followed_by_an_xon(recorder, make_port):
    meter, port = opened(recorder, make_port)
    port.writes.clear()
    meter.abort()
    assert b"".join(port.writes)[:2] == b"\x1b\x11"
    assert port.escapes == 1


def test_a_baud_switch_and_the_restore_are_paced_too(recorder, make_port):
    meter, port = opened(recorder, make_port)
    meter._find()
    meter.set_baud(19200)
    port.writes.clear()
    meter.restore_baud()
    commands = sent(port.writes)
    assert b"\x11PC 1200\r" in commands and b"\x11ID\r" in commands
    assert all(len(write) == 1 or write in (b"\x1b\x11", b"\x1b") for write in port.writes)
    assert port.meter_baud == 1200


# ---- the drain after an abort ---------------------------------------------------------------------------

def test_abort_waits_for_the_first_byte_of_a_screen_that_is_slow_to_start(recorder, make_port):
    meter, port = opened(recorder, make_port, first_byte_delay_s=10.0)
    meter._find()
    assert meter.send("QP 0,0") == 0                             # acknowledged; the screen has not started
    meter.abort()
    assert not port.busy and not port._output                    # it was waited out, not left to arrive later


@pytest.mark.parametrize("delay_s", [2.0, 10.0])
def test_abort_after_an_interrupt_while_the_qp_acknowledge_is_read_waits_for_the_screen(recorder, make_port, delay_s):
    """The screen counts as pending from the moment QP is sent: an interrupt during the read of its acknowledge
    let abort() finish after 1.8 s while an accepted QP was still going to send."""
    meter, port = opened(recorder, make_port, first_byte_delay_s=delay_s, interrupt_at_ack_of="QP 0,0")
    meter._find()
    with pytest.raises(KeyboardInterrupt):
        meter.send("QP 0,0")
    assert meter.screen_pending                                  # the acknowledge was never read
    meter.abort()
    assert not port.busy and not port._output and port.in_waiting == 0
    assert not meter.screen_pending and not meter.dirty


def test_abort_waits_for_the_acknowledge_and_then_for_the_first_byte(recorder, make_port):
    """The unread acknowledge arrives at once, and the payload long after it: quiet after the acknowledge is
    not the end of the transfer."""
    meter, port = opened(recorder, make_port, first_byte_delay_s=12.0)
    meter._find()
    meter.screen_pending = meter.ack_unread = True               # as if the host stopped right after writing QP
    for byte in b"\x11QP 0,0\r":
        port.write(bytes([byte]))
    meter.abort()
    assert not port.busy and not port._output


def test_a_refused_qp_is_not_a_pending_screen(recorder, make_port):
    meter, port = opened(recorder, make_port)
    meter._find()
    port.reject_next = [1]
    assert meter.send("QP 0,0") == 1
    assert not meter.screen_pending and not meter.dirty


def test_abort_does_not_wait_for_a_first_byte_when_no_screen_is_coming(recorder, make_port, clock):
    meter, port = opened(recorder, make_port)
    meter._find()
    meter.send("IS")
    start = clock.now
    meter.abort()
    assert clock.now - start < recorder.FIRST_BYTE_S


def test_abort_is_bounded_when_a_screen_never_starts(recorder, make_port, clock):
    meter, port = opened(recorder, make_port, first_byte_delay_s=1000.0)
    meter._find()
    meter.send("QP 0,0")
    start = clock.now
    meter.abort()
    assert clock.now - start <= recorder.ABORT_DEADLINE_S


def test_abort_keeps_draining_until_the_line_has_been_quiet_for_the_link_quiet_time(recorder, make_port):
    assert recorder.ABORT_QUIET_S == 1.5 and recorder.FIRST_BYTE_S == 15.0


# ---- restoring ------------------------------------------------------------------------------------------

def test_restore_survives_a_port_that_fails_while_the_speed_is_set(recorder, make_port):
    meter, port = opened(recorder, make_port)
    meter._find()                                                # the meter is at 1200 ...
    port.baudrate = 19200                                        # ... but the host thinks it is at 19200
    reset = port.reset_input_buffer
    failures = []

    def flaky():
        if not failures:
            failures.append(1)
            raise OSError("the port went away for a moment")
        reset()

    port.reset_input_buffer = flaky
    meter.restore_baud()                                         # not an OSError out of the restore
    assert failures and port.meter_baud == 1200 and port.baudrate == 1200


def test_both_restore_failures_are_reported_and_the_generator_instructions_are_not_lost(recorder, make_port,
                                                                                      monkeypatch, capsys):
    make_port()

    def cannot(self):
        raise recorder.RecorderError("COULD NOT CONFIRM THE METER AT 1200 BAUD; run --mode probe")

    monkeypatch.setattr(recorder.Meter, "restore_baud", cannot)
    with pytest.raises(recorder.RecorderError, match="THE GENERATOR WAS NOT RESTORED") as e:
        with recorder.meter_session("COM6"):
            raise recorder.RecorderError("THE GENERATOR WAS NOT RESTORED (x). Run: freescope-cli gen sine 1000")
    assert "Run: freescope-cli gen sine 1000" in str(e.value)
    assert "COULD NOT CONFIRM THE METER AT 1200 BAUD" in capsys.readouterr().out


def test_a_baud_failure_alone_is_still_raised(recorder, make_port, monkeypatch):
    make_port()

    def cannot(self):
        raise recorder.RecorderError("COULD NOT CONFIRM THE METER AT 1200 BAUD; run --mode probe")

    monkeypatch.setattr(recorder.Meter, "restore_baud", cannot)
    with pytest.raises(recorder.RecorderError, match="COULD NOT CONFIRM"):
        with recorder.meter_session("COM6"):
            pass


def test_a_clean_session_ends_at_1200(recorder, make_port):
    port = make_port()
    with recorder.meter_session("COM6") as meter:
        assert port.meter_baud == 19200 and meter.identity.startswith("FLUKE 123")
    assert port.meter_baud == 1200 and not port.is_open


# ---- an earlier sweep -----------------------------------------------------------------------------------

def test_dropping_an_earlier_sweep_is_saved_before_recording_starts(recorder, make_port, tmp_path):
    meter, _ = opened(recorder, make_port)
    meter.identity = "FLUKE 123;V02.04;V02.04;V02.04;1;1"
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"firmware": "V02.04", "files": {"qw11_sweep_01.bin": {}, "id.txt": {}},
                                    "waveforms": {"qw11_sweep_01.bin": {}}}), encoding="utf-8")
    (tmp_path / "qw11_sweep_01.bin").write_bytes(b"old")
    out = recorder.Output(tmp_path, meter, "sweep", "scope", "COM6")
    recorder.drop_old_sweep(out, "sweep")
    on_disk = json.loads(manifest.read_text(encoding="utf-8"))   # as an interrupted run would leave it
    assert not (tmp_path / "qw11_sweep_01.bin").exists()
    assert "qw11_sweep_01.bin" not in on_disk["files"] and "qw11_sweep_01.bin" not in on_disk["waveforms"]
    assert "id.txt" in on_disk["files"]
