"""The serial link, driven against the simulated 123 port. Time is simulated: `time.sleep` only
advances a clock, so settles, pacing and deadlines cost nothing."""
import json
import logging
import sys
import time
import types
from datetime import datetime
from importlib.resources import files

import pytest

from freescope.errors import FlukeRejected, ProtocolError, ScopeTimeout
from freescope.instruments.fluke.codec import edit_setup, split_waveform
from freescope.instruments.fluke.link import _CHAR_GAP_S, _PAUSE_S, _QUIET_S, _SETTLE_S, Reply, SerialLink
from freescope.instruments.fluke.sim123 import FakeFluke123Port, fake_link

from .wire import sent, sent_lines

SIM = files("freescope.instruments.fluke") / "sim_data/123"


def sim_data(name):
    return (SIM / name).read_bytes()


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


def link_over(port, **kwargs):
    return SerialLink("COM6", open_port=lambda *a, **k: port, **kwargs)


def opened(port, **kwargs):
    link = link_over(port, **kwargs)
    link.open()
    return link


# ---- open and close ----------------------------------------------------------------------------------

def test_open_switches_to_transfer_baud_and_close_restores():
    port = FakeFluke123Port()
    link = opened(port)
    assert link.identity.startswith("FLUKE 123") and port.meter_baud == 19200
    assert link.firmware == "V02.04"
    link.close()
    assert port.meter_baud == 1200 and not port.is_open
    link.close()                                            # a second close does nothing


def test_open_recovers_meter_left_at_transfer_baud():
    port = FakeFluke123Port(meter_baud=19200)
    link = opened(port)
    assert link.identity.startswith("FLUKE 123")
    link.close()
    assert port.meter_baud == 1200


@pytest.mark.parametrize("baud", [1200, 19200])
def test_open_stops_a_meter_left_mid_transfer(baud):
    port = FakeFluke123Port(meter_baud=baud)
    port.busy = True
    link = opened(port)
    assert link.identity.startswith("FLUKE 123") and not port.busy


def test_open_reports_a_silent_meter_and_closes_the_port():
    port = FakeFluke123Port(meter_baud=2400)
    with pytest.raises(ScopeTimeout, match="1200 or 19200"):
        link_over(port).open()
    assert not port.is_open


def test_open_rejects_other_scopemeter():
    port = FakeFluke123Port()
    port.identity = "FLUKE 192B;V01.00;…"
    with pytest.raises(ProtocolError, match="COM6 does not identify as a Fluke 123"):
        link_over(port).open()
    assert not port.is_open and "PC 19200" not in port.log


def test_lost_pc_ack_still_restores_1200():
    port = FakeFluke123Port(drop_ack_after_baud_change=True)
    with pytest.raises((ScopeTimeout, ProtocolError)):
        link_over(port).open()                              # meter now at 19200, host never heard
    assert port.meter_baud == 1200 and not port.is_open


def test_fake_drops_the_acknowledge_of_one_baud_change_only():
    port = FakeFluke123Port(drop_ack_after_baud_change=True)
    port.write(b"PC 2400\r")
    assert port.in_waiting == 0 and port.meter_baud == 2400     # heard, not acknowledged
    port.baudrate = 2400
    port.write(b"PC 1200\r")
    assert port.read(2) == b"0\r" and port.meter_baud == 1200


def test_a_failed_open_recovers_once_not_twice(monkeypatch):
    """The meter takes PC 19200 and then does not answer at any speed. open() fails; the recovery it ran
    for that failure is the only one (each is bounded, but each costs seconds on a real meter)."""
    port = FakeFluke123Port()
    link = link_over(port)
    recoveries, recover = [], link._recover
    monkeypatch.setattr(link, "_recover", lambda: (recoveries.append(1), recover())[1])
    write, sent = port.write, bytearray()

    def vanishing(data):
        sent.extend(data)
        written = write(data)
        if sent.endswith(b"PC 19200\r"):
            port.meter_baud = 2400                          # gone, as far as the host can tell
        return written

    port.write = vanishing
    with pytest.raises(ScopeTimeout):
        link.open()
    assert len(recoveries) == 1 and not port.is_open


def test_open_finds_a_meter_left_at_the_configured_transfer_baud():
    port = FakeFluke123Port(meter_baud=9600)                # left there by an interrupted session
    link = opened(port, transfer_baud=9600)
    assert link.identity.startswith("FLUKE 123") and port.meter_baud == 9600
    link.close()
    assert port.meter_baud == 1200


def test_open_names_every_speed_it_tried():
    port = FakeFluke123Port(meter_baud=2400)
    with pytest.raises(ScopeTimeout, match="1200, 9600 or 19200"):
        link_over(port, transfer_baud=9600).open()


def test_failed_pc_write_recovers_at_last_confirmed_baud():
    port = FakeFluke123Port(meter_baud=19200)
    port.fail_next_write_of = "PC 9600"                     # write raises, meter stays at 19200
    with pytest.raises((OSError, ScopeTimeout, ProtocolError)):
        link_over(port, transfer_baud=9600).open()
    assert port.meter_baud == 1200 and not port.is_open


def test_ctrl_c_after_pc_was_accepted_closes_at_1200(clock, monkeypatch):
    port = FakeFluke123Port()

    def sleep(seconds):
        if port.baudrate == 19200:                          # the pause right after the baud switch
            monkeypatch.setattr(time, "sleep", clock.sleep)
            raise KeyboardInterrupt
        clock.sleep(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        link_over(port).open()
    assert port.meter_baud == 1200 and not port.is_open


def test_ctrl_c_during_the_restore_in_close_still_leaves_1200():
    link = fake_link()
    port = link._port
    write, sent = port.write, bytearray()

    def interrupted_once(data):
        sent.extend(data)
        if sent.endswith(b"PC 1200\r"):
            port.write = write
            raise KeyboardInterrupt                          # the meter never gets the CR
        return write(data)

    port.write = interrupted_once
    with pytest.raises(KeyboardInterrupt):
        link.close()
    assert port.meter_baud == 1200 and not port.is_open


class CtrlC:
    """Counts every port operation and sleep from `arm()` on, and raises KeyboardInterrupt at the operations
    numbered in `at` (before the operation runs, or after it ran: the bytes were sent or taken)."""

    def __init__(self, port, monkeypatch, clock, *, after=False):
        self.at, self.count, self.after, self.raised = [], 0, after, 0
        for name in ("write", "read", "read_until", "reset_input_buffer", "flush"):
            monkeypatch.setattr(port, name, self._wrap(getattr(port, name)))
        monkeypatch.setattr(time, "sleep", self._wrap(clock.sleep))

    def _wrap(self, operation):
        def run(*args, **kwargs):
            number, self.count = self.count, self.count + 1
            hit = number in self.at
            if hit and not self.after:
                self.raised += 1
                raise KeyboardInterrupt
            result = operation(*args, **kwargs)
            if hit:
                self.raised += 1
                raise KeyboardInterrupt
            return result
        return run


def operations_in_close(monkeypatch, clock):
    link = fake_link()
    count = CtrlC(link._port, monkeypatch, clock)
    link.close()
    monkeypatch.setattr(time, "sleep", clock.sleep)
    return count.count


@pytest.mark.parametrize("after", [False, True], ids=["before the operation", "after the operation"])
def test_ctrl_c_anywhere_in_close_still_leaves_1200_and_is_raised_afterwards(monkeypatch, clock, after):
    """Close restores 1200 baud whatever interrupts it: at the PC write, the acknowledge read, the confirming
    IS and every pause between, and a second Ctrl-C at any later point (inside the recovery that the first
    one started). The Ctrl-C is held until the meter is back and the port is closed."""
    total = operations_in_close(monkeypatch, clock)
    assert total > 30                                       # the sweep is not trivial
    for step in range(total):
        for later in (None, 1, 2, 3, 5, 8, 13, 21, 34, 55):
            link = fake_link()
            port = link._port
            ctrl_c = CtrlC(port, monkeypatch, clock, after=after)
            ctrl_c.at = [step] if later is None else [step, step + later]
            with pytest.raises(KeyboardInterrupt):
                link.close()
            assert ctrl_c.raised >= 1
            assert port.meter_baud == 1200 and not port.is_open, f"interrupted at operation {step} and {later}"
            monkeypatch.setattr(time, "sleep", clock.sleep)


@pytest.mark.parametrize("method", ["_set_baud", "_switch_baud"])
def test_ctrl_c_just_before_the_baud_switch_in_close_still_leaves_1200(monkeypatch, method):
    link = fake_link()
    port = link._port
    original = getattr(link, method)

    def interrupted_once(*args):
        monkeypatch.setattr(link, method, original)
        raise KeyboardInterrupt                             # before anything is sent, and before the state changes

    monkeypatch.setattr(link, method, interrupted_once)
    with pytest.raises(KeyboardInterrupt):
        link.close()
    assert port.meter_baud == 1200 and not port.is_open


def test_close_recovers_when_the_cr_of_pc_1200_and_of_the_first_recovery_id_are_lost():
    link = fake_link()
    port = link._port
    port.lose_cr_of_next = ["PC 1200", "ID"]                # the meter waits for the rest of each until ESC
    escapes = port.escapes
    link.close()
    assert port.meter_baud == 1200 and not port.is_open
    assert port.escapes >= escapes + 2                      # ESC after each unanswered command
    assert port.log[-3:] == ["ID", "PC 1200", "IS"]         # the second ID was heard; then 1200 was proven


def test_close_does_not_ask_the_meter_for_1200_again_once_a_reply_proves_it_is_there():
    link = fake_link()
    port = link._port
    port.drop_ack_after_baud_change = True                  # PC 1200 was heard but its acknowledge is lost
    link.close()
    assert port.log.count("PC 1200") == 1 and port.meter_baud == 1200


def test_close_logs_instead_of_raising_when_the_meter_is_gone(caplog):
    link = fake_link()
    port = link._port
    port.meter_baud = 2400                                  # unplugged, as far as the host can tell
    with caplog.at_level(logging.WARNING, logger="freescope.instruments.fluke.link"):
        link.close()
    assert not port.is_open and "1200 baud" in caplog.text


def test_default_opener_uses_pyserial_without_xonxoff(monkeypatch):
    port, calls = FakeFluke123Port(), []

    def serial_class(*args, **kwargs):
        calls.append((args, kwargs))
        return port

    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=serial_class))
    SerialLink("COM6").open()
    assert calls == [(("COM6", 1200), {"timeout": 3, "write_timeout": 1})]


def test_missing_pyserial_is_explained(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace())     # the unrelated 'serial' package
    with pytest.raises(ProtocolError, match="requires pyserial.*'serial' package"):
        SerialLink("COM6").open()


# ---- exchange ----------------------------------------------------------------------------------------

def test_exchange_shapes():
    link = fake_link()
    assert link.exchange("IS", Reply.LINE).isdigit()
    blocks = link.exchange("QW 11", Reply.BLOCKS)
    assert blocks.startswith(b"#0") and blocks.endswith(b"\r") and blocks == sim_data("qw11_scope.bin")
    assert split_waveform(blocks)[1] is not None
    assert link.exchange("AT", Reply.ACK) == b""


def test_bytes_command_is_sent_exactly_as_given():
    link = fake_link()
    port = link._port
    port.writes.clear()
    assert link.exchange(b"IS\r", Reply.LINE) == b"13416"
    assert sent(port.writes) == [b"\x11IS\r"]        # XON first


def test_line_reply_is_paced(clock):
    link = fake_link()
    clock.sleeps.clear()
    link.exchange("IS", Reply.LINE)
    assert [seconds for seconds in clock.sleeps if seconds != _CHAR_GAP_S] == [0.2]


def test_stale_input_is_dropped_before_a_command():
    link = fake_link()
    link._port.unsolicited(b"0\rjunk\r")
    assert link.exchange("IS", Reply.LINE) == b"13416"


def test_setup_reply_returned_whole():
    assert fake_link().exchange("QS", Reply.SETUP) == sim_data("qs_scope.bin")


@pytest.mark.parametrize("command, reply, name", [("QW 11", Reply.BLOCKS, "qw11_scope.bin"),
                                                  ("QS", Reply.SETUP, "qs_scope.bin")])
def test_damaged_binary_reply_aborts(command, reply, name):
    link = fake_link()
    port = link._port
    damaged = bytearray(sim_data(name))
    damaged[-2] ^= 1                                        # the last checksum
    port.replies[command] = bytes(damaged)
    before = port.escapes
    with pytest.raises(ProtocolError, match="checksum"):
        link.exchange(command, reply)
    assert port.escapes == before + 1


def test_invalid_acknowledge_is_a_protocol_error():
    link = fake_link()
    port = link._port
    port.reject_next = ["x"]
    before = port.escapes
    with pytest.raises(ProtocolError, match="invalid acknowledge"):
        link.exchange("IS", Reply.LINE)
    assert port.escapes == before + 1


def test_interrupted_transfer_sends_escape_and_restores_baud():
    port = FakeFluke123Port()
    port.truncate_next_reply = True
    link = opened(port)
    before = port.escapes
    with pytest.raises((ProtocolError, ScopeTimeout)):
        link.exchange("QW 11", Reply.BLOCKS, timeout_s=0.5)
    assert port.escapes == before + 1
    link.close()
    assert port.meter_baud == 1200


def test_ctrl_c_mid_transfer_aborts_and_restores():
    port = FakeFluke123Port(interrupt_after="QW 11")
    link = opened(port)
    before = port.escapes
    with pytest.raises(KeyboardInterrupt):
        link.exchange("QW 11", Reply.BLOCKS)
    assert port.escapes == before + 1 and not port.busy
    link.close()
    assert port.meter_baud == 1200


@pytest.mark.parametrize("delay_s", [2.0, 14.0])
def test_abort_waits_for_a_screen_reply_that_has_not_started_to_arrive(delay_s):
    """A real QP can take seconds to send its first payload byte. An abort that took 1.5 s of silence for the
    end of the transfer left the meter busy (and deaf) at 19200 when the port was closed."""
    port = FakeFluke123Port(interrupt_after="QP 0,0", first_byte_delay_s=delay_s)
    link = opened(port)
    with pytest.raises(KeyboardInterrupt):                  # right after the acknowledge
        link.exchange("QP 0,0", Reply.SCREEN)
    assert not port.busy and port.in_waiting == 0           # the whole screen was waited for and dropped
    link.close()
    assert port.meter_baud == 1200 and not port.busy


def test_a_second_ctrl_c_during_the_abort_does_not_cut_the_drain_short(clock, monkeypatch):
    """With the screen 14 s late, a second Ctrl-C while the abort waits for it left the meter busy and at 19200
    after close. The abort finishes its drain, then raises the interrupt."""
    port = FakeFluke123Port(interrupt_after="QP 0,0", first_byte_delay_s=14.0)
    link = opened(port)
    fired = hold_a_second_ctrl_c_during_the_settle(monkeypatch, clock)
    start = clock.now
    with pytest.raises(KeyboardInterrupt):
        link.exchange("QP 0,0", Reply.SCREEN)
    assert fired and not port.busy and port.in_waiting == 0         # the whole screen was waited for and dropped
    assert clock.now - start < 60                                   # under the one original deadline
    monkeypatch.setattr(time, "sleep", clock.sleep)
    link.close()
    assert port.meter_baud == 1200 and not port.busy and not port.is_open


class _TimeoutInterruptedOnce(FakeFluke123Port):
    """Ctrl-C arrives while the abort sets the port's read timeout (after the ESC went out), once."""

    def __init__(self, **kwargs):
        self._armed = self.fired = self.arm_on_escape = False
        self._timeout = 3.0
        super().__init__(**kwargs)

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, value):
        self._timeout = value
        if self._armed and not self.fired:
            self.fired = True
            raise KeyboardInterrupt

    def write(self, data):
        if self.arm_on_escape and bytes(data).startswith(b"\x1b"):
            self._armed = True
        return super().write(data)


def test_a_ctrl_c_while_the_abort_sets_a_timeout_does_not_cut_the_drain_short(clock):
    """Sol, final review round 3: a second Ctrl-C at the timeout assignment cut the screen drain short and
    close then left the meter at 19200."""
    port = _TimeoutInterruptedOnce(interrupt_after="QP 0,0", first_byte_delay_s=14.0)
    link = opened(port)
    port.arm_on_escape = True                               # the next ESC is the abort's
    start = clock.now
    with pytest.raises(KeyboardInterrupt):
        link.exchange("QP 0,0", Reply.SCREEN)
    assert port.fired and not port.busy and port.in_waiting == 0
    assert clock.now - start <= 60.5                        # under the one original deadline
    link.close()
    assert port.meter_baud == 1200 and not port.busy


def test_abort_does_not_wait_for_a_first_byte_after_a_reply_that_is_not_a_screen():
    port = FakeFluke123Port(interrupt_after="QS", first_byte_delay_s=14.0)
    link = opened(port)
    with pytest.raises(KeyboardInterrupt):
        link.exchange("QS", Reply.SETUP)
    assert not port.busy and port.in_waiting == 0


def test_abort_of_a_screen_that_was_never_answered_is_bounded(clock):
    port = FakeFluke123Port()
    link = opened(port)
    port.lose_cr_of_next = "QP 0,0"                         # never heard, so nothing will ever arrive
    start = clock.now
    with pytest.raises(ScopeTimeout):
        link.exchange("QP 0,0", Reply.SCREEN, timeout_s=5)
    assert clock.now - start < 10                           # not another 15 s for a first byte that cannot come
    assert link.exchange("IS", Reply.LINE)


def test_the_abort_after_an_unanswered_query_waits_for_the_line_to_be_quiet():
    """Not just the short pause: a meter that did hear the query may still be sending its reply."""
    link = fake_link()
    port = link._port
    timeouts, read = [], port.read
    port.read = lambda size=1: (timeouts.append(port.timeout), read(size))[1]
    port.lose_cr_of_next = "QM 11"
    assert link.exchange("QM 11", Reply.LINE, retry_rejected=True)
    assert _QUIET_S in timeouts and _PAUSE_S not in timeouts[:timeouts.index(_QUIET_S)]


def test_close_recovers_a_meter_still_mid_transfer():
    link = fake_link()
    port = link._port
    port.busy = True                                        # as if the abort itself had been cut off
    link.close()
    assert port.meter_baud == 1200 and not port.is_open


# ---- pacing ---------------------------------------------------------------------------------------------

def test_every_command_is_written_one_byte_at_a_time(clock):
    """Bench, 2026-11-30: at 19200 baud the meter misheard 7-10 % of commands sent whole, and none sent one
    byte at a time with about 15 ms between the bytes (0 in 600)."""
    link = fake_link()
    port = link._port
    port.writes.clear()
    clock.sleeps.clear()
    assert link.exchange("QM 11", Reply.LINE)
    assert port.writes == [bytes([byte]) for byte in b"\x11QM 11\r"]
    assert clock.sleeps.count(0.01) == len(b"\x11QM 11\r") - 1          # a gap between the bytes, not after the last


def never_flush(port):
    """pySerial's flush() on Windows polls out_waiting with no timeout: a stalled transmit queue hangs it for good."""
    def flush():
        raise AssertionError("flush() has no timeout and may block forever")
    port.flush = flush


def test_no_command_waits_on_an_unbounded_flush(clock):
    link = fake_link()
    port = link._port
    never_flush(port)
    port.writes.clear()
    assert link.exchange("QM 11", Reply.LINE)
    assert port.writes == [bytes([byte]) for byte in b"\x11QM 11\r"]      # still one byte per write
    port.lose_cr_of_next = "IS"
    with pytest.raises(ScopeTimeout):
        link.exchange("IS", Reply.LINE)                     # the abort's ESC does not flush either
    link.close()                                            # nor does the baud restore
    assert port.meter_baud == 1200


def test_a_setup_block_is_written_whole_and_so_is_escape():
    """The block goes out in 4-byte chunks, and ESC must not wait behind a paced command."""
    link = fake_link()
    port = link._port
    port.writes.clear()
    block = sim_data("qs_trend.bin")
    link.program_setup(block)
    cr_idx = port.writes.index(b"\r")
    assert all(len(w) <= 4 for w in port.writes[cr_idx + 1:])
    assert b"".join(port.writes[cr_idx + 1:]) == block
    port.writes.clear()
    port.lose_cr_of_next = "IS"
    with pytest.raises(ScopeTimeout):
        link.exchange("IS", Reply.LINE)                     # unanswered: aborted with ESC
    assert port.writes.count(b"\x1b\x11") == 1


# ---- rejections and retries ---------------------------------------------------------------------------

def test_rejection_explains_with_error_word():
    link = fake_link(mode="scope")
    with pytest.raises(FlukeRejected) as e:
        link.exchange("QM 13", Reply.LINE)
    assert e.value.ack == 2 and e.value.error_word == 0 and "present state" in str(e.value)
    assert e.value.command == "QM 13" and "TrendPlot" in e.value.explanation


def test_rejection_with_error_bits_uses_them():
    link = fake_link(mode="roll")
    port = link._port
    before = port.escapes
    with pytest.raises(FlukeRejected) as e:
        link.exchange("QW 11", Reply.BLOCKS)
    assert (e.value.ack, e.value.error_word) == (2, 8)
    assert e.value.explanation == "not valid in the meter's present state"
    assert port.escapes == before                           # a complete exchange: nothing to abort


def test_unknown_command_is_illegal():
    with pytest.raises(FlukeRejected) as e:
        fake_link().exchange("ZZ", Reply.ACK)
    assert (e.value.ack, e.value.error_word, e.value.explanation) == (1, 1, "illegal command")


def test_rejected_st_is_not_asked_about():
    link = fake_link()
    link._port.reject_next = [4]
    with pytest.raises(FlukeRejected) as e:
        link.exchange("ST", Reply.LINE)
    assert e.value.error_word is None and e.value.explanation == "communication error"
    assert link._port.log[-1] == "ST" and link._port.log.count("ST") == 1


def test_rejection_survives_an_unreadable_error_word():
    link = fake_link()
    link._port.reject_next = [2, 3]                         # the command, then ST itself
    with pytest.raises(FlukeRejected) as e:
        link.exchange("AS", Reply.ACK)
    assert (e.value.command, e.value.ack, e.value.error_word) == ("AS", 2, None)
    assert "execution error" in str(e.value)


def test_retry_on_explicit_rejection_then_explain():
    link = fake_link()
    link._port.reject_next = [1, 1, 1, 1]                   # four ack-1 replies to QW
    with pytest.raises(FlukeRejected):
        link.exchange("QW 11", Reply.BLOCKS, retry_rejected=True)
    assert link._port.log.count("QW 11") == 4 and link._port.log[-1] == "ST"


@pytest.mark.parametrize("acks", [[1, 1], [3, 4, 1]])
def test_retry_succeeds_once_the_meter_accepts(acks):
    link = fake_link()
    link._port.reject_next = list(acks)
    assert link.exchange("QW 11", Reply.BLOCKS, retry_rejected=True) == sim_data("qw11_scope.bin")
    assert link._port.log.count("QW 11") == len(acks) + 1 and "ST" not in link._port.log


def test_retry_backs_off_and_clears_input_before_each_resend(clock):
    link = fake_link()
    port, events = link._port, []
    write, reset = port.write, port.reset_input_buffer
    port.write = lambda data: (events.append(bytes(data)), write(data))[1]
    port.reset_input_buffer = lambda: (events.append("reset"), reset())[1]
    port.reject_next = [1, 1, 1]
    clock.sleeps.clear()
    link.exchange("QW 11", Reply.BLOCKS, retry_rejected=True)
    assert [seconds for seconds in clock.sleeps if seconds != _CHAR_GAP_S][:3] == [0.3, 0.6, 1.2]
    sends = [(i, line) for i, line in sent_lines(events) if line == b"\x11QW 11\r"]
    first_bytes = [i for i, _ in sends]     # position of each command's last write; its first is 6 earlier
    assert len(sends) == 4 and all(events[i - 7] == "reset" for i in first_bytes[1:])


@pytest.mark.parametrize("acks, retry", [([2], True), ([1], False)])
def test_no_retry_for_execution_errors_or_unless_asked(acks, retry):
    link = fake_link()
    link._port.reject_next = list(acks)
    with pytest.raises(FlukeRejected):
        link.exchange("QW 11", Reply.BLOCKS, retry_rejected=retry)
    assert link._port.log.count("QW 11") == 1


# ---- screen ------------------------------------------------------------------------------------------

def test_screen_footer_bytes_inside_raster_are_not_the_end():
    band = b"\x1b*\x04" + (256).to_bytes(2, "little") + b"\x0c\x1b@" + bytes(253) + b"\r\n"
    reply = b"9999," + b"\x1b@\x1b3\x18" + band * 30 + b"\x0c\x1b@"
    link = fake_link()
    link._port.replies["QP 0,0"] = reply
    assert link.exchange("QP 0,0", Reply.SCREEN) == reply   # not cut at the first b"\x0c\x1b@"


def test_screen_reply_without_footer_is_incomplete():
    link = fake_link()
    port = link._port
    port.replies["QP 0,0"] = sim_data("qp0.bin")[:-3]
    before = port.escapes
    with pytest.raises(ProtocolError, match="screen transfer incomplete"):
        link.exchange("QP 0,0", Reply.SCREEN, timeout_s=3)
    assert port.escapes == before + 1


@pytest.mark.parametrize("payload", [b"x,\x1b@\x0c\x1b@", b"12,\x1b@?", b"12,\x1bZ", b"12,\x0c??",
                                     b"1234567890123,"])
def test_screen_reply_with_unknown_bytes_is_refused(payload):
    link = fake_link()
    link._port.replies["QP 0,0"] = payload
    with pytest.raises(ProtocolError, match="screen reply"):
        link.exchange("QP 0,0", Reply.SCREEN)


def test_screen_reply_survives_slow_transfer(clock):
    link = fake_link(pace_s=0.05)                           # qp0.bin takes > 10 s of simulated pacing
    start = clock.now
    assert link.exchange("QP 0,0", Reply.SCREEN) == sim_data("qp0.bin")
    assert clock.now - start > 10.0


def test_screen_deadline_before_the_footer_is_incomplete():
    link = fake_link(pace_s=0.05)
    port = link._port
    before = port.escapes
    with pytest.raises(ProtocolError, match="screen transfer incomplete"):
        link.exchange("QP 0,0", Reply.SCREEN, timeout_s=5)
    assert port.escapes == before + 1 and not port.busy


def test_other_replies_have_a_ten_second_deadline():
    link = fake_link(pace_s=1.2)                            # QS: no single read is slow, about 11 s in all
    with pytest.raises(ScopeTimeout):
        link.exchange("QS", Reply.SETUP)
    assert link.exchange("QS", Reply.SETUP, timeout_s=15) == sim_data("qs_scope.bin")


# ---- program_setup and resync -------------------------------------------------------------------------

def _after_ps(block):
    return edit_setup(block, {17: b"\x00\x01\x00\x99\x99\xb1", 27: b"\x00\x01\x00\x99\x99\xb1"})


def test_program_setup_sends_the_block_unchanged_and_settles(clock):
    link = fake_link()
    port = link._port
    block = sim_data("qs_trend.bin")
    start = clock.now
    link.program_setup(block)
    expected = _after_ps(block)
    assert port.setup == expected and clock.now - start >= 2.0
    assert link.exchange("QS", Reply.SETUP) == expected
    assert port.first_command_after_block_ack_s() >= 2.0


def test_program_setup_sends_the_block_in_paced_chunks(clock):
    link = fake_link()
    port = link._port
    block = sim_data("qs_trend.bin")
    writes: list[tuple[bytes, float]] = []
    real_write = port.write

    def spy_write(data):
        writes.append((bytes(data), clock.now))
        return real_write(data)

    port.write = spy_write
    link.program_setup(block)

    # First comes the PS\r command (sent byte-by-byte); everything after its CR is the block.
    cr_idx = next(i for i, (chunk, _) in enumerate(writes) if chunk == b"\r")
    block_writes = writes[cr_idx + 1:]
    assert len(block_writes) > 1
    assert all(len(chunk) <= 4 for chunk, _ in block_writes)
    assert b"".join(chunk for chunk, _ in block_writes) == block
    gaps = [t2 - t1 for (_, t1), (_, t2) in zip(block_writes, block_writes[1:])]
    assert all(gap == pytest.approx(_CHAR_GAP_S) for gap in gaps)


def test_program_setup_stops_writing_chunks_past_deadline(clock):
    link = fake_link()
    port = link._port
    block = sim_data("qs_trend.bin")
    orig_write_timeout = port.write_timeout
    real_write = port.write
    block_writes: list[bytes] = []
    write_timeouts: list[float] = []

    def slow_block_write(data):
        if port.xonxoff:
            block_writes.append(bytes(data))
            write_timeouts.append(port.write_timeout)
            clock.now += 4.0
        return real_write(data)

    port.write = slow_block_write
    with pytest.raises(ScopeTimeout):
        link.program_setup(block)

    assert len(block_writes) == 3
    assert len(b"".join(block_writes)) < len(block)
    assert all(t <= 10.0 for t in write_timeouts)
    assert write_timeouts == sorted(write_timeouts, reverse=True)
    assert port.write_timeout == orig_write_timeout
    assert link.exchange("IS", Reply.LINE).isdigit() and port.meter_baud == 19200


def test_a_meter_confused_by_the_speed_change_is_brought_back():
    """Seen on the bench about once in 15 opens: after PC 19200 the first two commands got acknowledge 1,
    the third no answer at all, until ESC."""
    port = FakeFluke123Port()
    port.garble_after_next_baud_change = True
    link = opened(port)
    assert port.meter_baud == 19200 and port.escapes >= 2
    assert link.exchange("QM 11", Reply.LINE)                # the first real command is answered
    link.close()
    assert port.meter_baud == 1200


def test_a_query_the_meter_half_heard_is_asked_again_after_escape(clock):
    """Seen on the bench: a query left unanswered (the meter missed its CR and waits for the rest)."""
    link = fake_link()
    port = link._port
    port.lose_cr_of_next = "QM 11"
    before, start = port.escapes, clock.now
    assert link.exchange("QM 11", Reply.LINE, retry_rejected=True)
    assert port.escapes == before + 1 and clock.now - start < 5       # 2 s for the missing ack, not 10
    port.lose_cr_of_next = "DS"
    with pytest.raises(ScopeTimeout):                                  # actions are never sent twice
        link.exchange("DS", Reply.ACK)


def test_a_stray_xoff_does_not_silence_the_meter():
    """Seen on the bench: the meter honours XOFF from the host, and a stray 0x13 left it silent."""
    link = fake_link()
    port = link._port
    port.write(b"\x13")                                     # e.g. noise while the baud rate changed
    assert port.held
    assert link.exchange("IS", Reply.LINE).isdigit()        # the XON in front of the command releases it


@pytest.mark.parametrize("reaches_host", [False, True])
def test_program_setup_honours_the_meters_xoff(reaches_host):
    """Seen on the bench: the meter sends XOFF, XON while it takes a PS block."""
    link = fake_link()
    port = link._port
    port.xon_xoff_reaches_host = reaches_host               # whether the driver hides them or passes them on
    write_timeout = port.write_timeout
    link.program_setup(sim_data("qs_trend.bin"))
    assert port.block_flow_control == [True] and port.setup == _after_ps(sim_data("qs_trend.bin"))
    assert port.xonxoff is False and port.write_timeout == write_timeout
    assert link.exchange("IS", Reply.LINE).isdigit()


def test_program_setup_rejected_raises_and_leaves_the_link_usable():
    link = fake_link()
    link._port.reject_next = [2]
    with pytest.raises(FlukeRejected) as e:
        link.program_setup(sim_data("qs_trend.bin"))
    assert e.value.command == "PS" and link._port.setup == sim_data("qs_scope.bin")
    assert link.exchange("IS", Reply.LINE).isdigit() and link._port.meter_baud == 19200


def test_program_setup_with_a_block_the_meter_never_acknowledges():
    link = fake_link()
    with pytest.raises(ScopeTimeout):
        link.program_setup(sim_data("qs_scope.bin")[:-10])  # the meter keeps waiting for the rest
    assert link.exchange("IS", Reply.LINE).isdigit() and link._port.meter_baud == 19200


def test_program_setup_interrupted_after_ps_ack_recovers():
    link = fake_link()
    port = link._port
    port.interrupt_after_ps_ack = True
    with pytest.raises(KeyboardInterrupt):
        link.program_setup(sim_data("qs_scope.bin"))
    assert "ID" in port.log[port.log.index("PS"):]          # resync found the meter again
    assert link.exchange("IS", Reply.LINE).isdigit()        # meter answers again at the link's baud
    link.close()
    assert port.meter_baud == 1200


def test_program_setup_interrupted_during_settle_waits_it_out(clock):
    link = fake_link()
    port = link._port
    port.interrupt_in_settle = True
    with pytest.raises(KeyboardInterrupt):
        link.program_setup(sim_data("qs_scope.bin"))
    assert port.first_command_after_block_ack_s() >= 2.0    # the settle was honoured before resync's probe
    assert time.sleep == clock.sleep                        # the fake's one-shot interrupt is gone
    assert port.log[-1] == "ID"                             # then resync ran
    assert link.exchange("IS", Reply.LINE).isdigit()


class CtrlCWhenXonxoffIsSet(FakeFluke123Port):
    """Ctrl-C lands right after the host turns software flow control on."""

    armed = True

    @property
    def xonxoff(self):
        return self._xonxoff

    @xonxoff.setter
    def xonxoff(self, value):
        self._xonxoff = value
        if value and self.armed:
            self.armed = False
            raise KeyboardInterrupt


def test_ctrl_c_as_flow_control_is_turned_on_does_not_leave_it_on():
    """Binary replies contain 0x11 and 0x13: read with xonxoff on, they would lose bytes."""
    port = CtrlCWhenXonxoffIsSet()
    link = opened(port)
    flow_control, read = [], port.read
    port.read = lambda size=1: (flow_control.append(port.xonxoff), read(size))[1]
    with pytest.raises(KeyboardInterrupt):
        link.program_setup(sim_data("qs_scope.bin"))
    assert port.xonxoff is False
    flow_control.clear()
    assert link.exchange("QS", Reply.SETUP) == sim_data("qs_scope.bin")
    assert flow_control and not any(flow_control)           # every read of the reply was binary-safe
    link.close()
    assert port.meter_baud == 1200


# ---- an action that may have run gets its settle time -------------------------------------------------------

def timed_writes(port, clock):
    """The time of each write from now on (parallel to `port.writes`, which is cleared)."""
    times = []
    write = port.write
    port.write = lambda data: (times.append(clock.now), write(data))[1]
    port.writes.clear()
    return times


def hold_a_second_ctrl_c_during_the_settle(monkeypatch, clock):
    """The next sleep of a second or more (the settle) is interrupted half a second in, once."""
    fired = []

    def sleep(seconds):
        if seconds >= 1.0 and not fired:
            fired.append(seconds)
            clock.sleep(0.5)
            raise KeyboardInterrupt
        clock.sleep(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
    return fired


@pytest.mark.parametrize("second_ctrl_c", [False, True], ids=["one Ctrl-C", "a second Ctrl-C in the settle"])
def test_ctrl_c_at_the_ps_block_acknowledge_waits_out_the_settle_before_anything_is_sent(clock, monkeypatch,
                                                                                         second_ctrl_c):
    """The manual wants 2 s of quiet after the meter takes a block; an ESC sent at once would break it."""
    port = FakeFluke123Port(interrupt_at_block_ack=True)
    link = opened(port)
    block, fired = sim_data("qs_trend.bin"), []
    if second_ctrl_c:
        fired = hold_a_second_ctrl_c_during_the_settle(monkeypatch, clock)
    with pytest.raises(KeyboardInterrupt):
        link.program_setup(block)
    assert port.first_command_after_block_ack_s() >= 2.0
    assert bool(fired) == second_ctrl_c
    assert port.log.count("PS") == 1 and port.setup == _after_ps(block)        # the action ran once, and was not repeated
    monkeypatch.setattr(time, "sleep", clock.sleep)
    assert link.exchange("IS", Reply.LINE).isdigit()
    link.close()
    assert port.meter_baud == 1200


@pytest.mark.parametrize("second_ctrl_c", [False, True], ids=["one Ctrl-C", "a second Ctrl-C in the settle"])
@pytest.mark.parametrize("command", ["DS", "RI"])
def test_ctrl_c_at_the_acknowledge_of_a_reset_waits_out_the_settle(clock, monkeypatch, command, second_ctrl_c):
    port = FakeFluke123Port(interrupt_at_ack_of=command)
    link = opened(port)
    times = timed_writes(port, clock)
    fired = hold_a_second_ctrl_c_during_the_settle(monkeypatch, clock) if second_ctrl_c else []
    with pytest.raises(KeyboardInterrupt):
        link.exchange(command, Reply.ACK)
    lines = [(times[position], data) for position, data in sent_lines(port.writes)]
    index = next(i for i, (_, data) in enumerate(lines) if data == b"\x11" + command.encode("ascii") + b"\r")
    sent_at, after = lines[index][0], [at for at, _ in lines[index + 1:]]
    assert after and all(at >= sent_at + 2.0 - 1e-6 for at in after)      # nothing, not even ESC, for 2 s
    assert bool(fired) == second_ctrl_c
    assert port.log.count(command) == 1                                  # never sent twice
    monkeypatch.setattr(time, "sleep", clock.sleep)
    assert link.exchange("IS", Reply.LINE).isdigit()                    # the link was resynchronised
    link.close()
    assert port.meter_baud == 1200 and not port.is_open


class SlowWrite:
    """The write for which `is_the_one(data)` is true takes `seconds` of simulated time; with `fails` it then
    raises OSError without the meter hearing it (a write that failed part-way: the meter may have heard some).
    `times` holds the (start, end) of every write, parallel to `port.writes`."""

    def __init__(self, port, clock, is_the_one, *, fails=False, seconds=1.0):
        self.times, self.slow_index, self.clock = [], None, clock
        self.fails, self.seconds, self.is_the_one, self.write = fails, seconds, is_the_one, port.write
        port.write = self
        port.writes.clear()

    def __call__(self, data):
        start, slow = self.clock.now, self.is_the_one(data)
        if slow and self.fails:
            self.clock.sleep(self.seconds)
            self.slow_index = len(self.times)
            self.times.append((start, self.clock.now))
            raise OSError("Write timeout")
        result = self.write(data)
        if slow:
            self.clock.sleep(self.seconds)
            self.slow_index = len(self.times)
        self.times.append((start, self.clock.now))
        return result

    def assert_quiet_for_the_settle(self):
        """Nothing at all, not even ESC, for the settle time after the slow write ended (or failed)."""
        ended = self.times[self.slow_index][1]
        later = [start for start, _ in self.times[self.slow_index + 1:]]
        assert later and all(start >= ended + _SETTLE_S - 1e-6 for start in later), (ended, later)


@pytest.mark.parametrize("fails", [False, True], ids=["write returns", "write fails part-way"])
def test_the_settle_after_a_setup_block_counts_from_the_end_of_the_write(clock, fails):
    """A block that takes a second to write must not be followed by ESC a second after the meter took it."""
    port = FakeFluke123Port(interrupt_at_block_ack=not fails)
    link = opened(port)
    block = sim_data("qs_trend.bin")
    last_chunk = block[-(len(block) % 4 or 4):]
    slow = SlowWrite(port, clock, lambda data: data == last_chunk, fails=fails)
    with pytest.raises(OSError if fails else KeyboardInterrupt):
        link.program_setup(block)
    slow.assert_quiet_for_the_settle()
    assert port.log.count("PS") == 1 and port.writes.count(last_chunk) == (0 if fails else 1)    # never sent again
    link.close()
    assert port.meter_baud == 1200


@pytest.mark.parametrize("fails", [False, True], ids=["write returns", "write fails part-way"])
@pytest.mark.parametrize("command", ["DS", "RI"])
def test_the_settle_after_a_reset_counts_from_the_end_of_its_cr(clock, command, fails):
    port = FakeFluke123Port(interrupt_at_ack_of=None if fails else command)
    link = opened(port)
    slow = SlowWrite(port, clock, lambda data: data == b"\r" and bytes(port._typed).endswith(command.encode()),
                     fails=fails)
    with pytest.raises(OSError if fails else KeyboardInterrupt):
        link.exchange(command, Reply.ACK)
    slow.assert_quiet_for_the_settle()
    assert port.log.count(command) == (0 if fails else 1)               # never sent again
    link.close()
    assert port.meter_baud == 1200


@pytest.mark.parametrize("command", ["DS", "RI"])
def test_a_reset_is_not_returned_from_before_its_settle_is_over(clock, command):
    link = fake_link()
    port = link._port
    times = timed_writes(port, clock)
    link.exchange(command, Reply.ACK)
    sent_at = next(times[position] for position, data in sent_lines(port.writes) if command.encode() in data)
    assert clock.now >= sent_at + 2.0 - 1e-6
    assert sum(abs(seconds - 2.0) < 1e-6 for seconds in clock.sleeps) >= 1


@pytest.mark.parametrize("command", ["DS", "RI"])
def test_a_refused_reset_does_not_settle(clock, command):
    link = fake_link()
    link._port.reject_next = [2]
    clock.sleeps.clear()
    with pytest.raises(FlukeRejected):
        link.exchange(command, Reply.ACK)
    assert not any(seconds > 1.0 for seconds in clock.sleeps)


@pytest.mark.parametrize("resets", [False, True])
def test_resync_after_reset_either_way(resets):
    link = fake_link(reset_resets_baud=resets)
    link.exchange("RI", Reply.ACK)
    link.resync()
    assert link.exchange("IS", Reply.LINE).isdigit() and link._port.meter_baud == 19200


def test_resync_with_a_silent_meter_raises():
    link = fake_link()
    link._port.meter_baud = 2400
    with pytest.raises(ScopeTimeout):
        link.resync()


# ---- the simulated meter ------------------------------------------------------------------------------

def test_fake_is_silent_at_the_wrong_baud():
    port = FakeFluke123Port(meter_baud=19200)
    port.write(b"ID\r")
    assert port.in_waiting == 0 and port.log == []


def test_fake_ignores_commands_while_a_binary_reply_is_unfinished():
    port = FakeFluke123Port()
    port.write(b"QS\r")
    assert port.busy
    assert port.read(2) == b"0\r"
    port.write(b"ID\r")
    assert port.log == ["QS"]
    port.write(b"\x1b")                                     # like the real meter: ESC does not stop it
    port.reset_input_buffer()
    assert port.busy and port.in_waiting
    port.read(port.in_waiting)
    assert not port.busy and port.in_waiting == 0


def test_transfer_cut_off_then_close_leaves_1200(clock):
    """Seen on the real meter: ESC does not stop QW, so the abort must wait for the rest to arrive."""
    port = FakeFluke123Port(pace_s=0.05)
    link = opened(port)
    with pytest.raises(ScopeTimeout):
        link.exchange("QW 11", Reply.BLOCKS, timeout_s=0.3)
    assert not port.busy and port.in_waiting == 0           # the rest was read and dropped
    assert link.exchange("IS", Reply.LINE)                  # the next command is heard and answered
    link.close()
    assert port.meter_baud == 1200


def test_fake_readings_follow_the_recordings():
    scope, trend = fake_link(), fake_link(mode="trend")
    recorded = {mode: json.loads((SIM / f"qm_{mode}.json").read_text(encoding="utf-8"))
                for mode in ("scope", "trend")}
    assert scope.exchange("QM 11", Reply.LINE).decode() == recorded["scope"]["11"]
    assert trend.exchange("QM 13", Reply.LINE).decode() == recorded["trend"]["13"]
    for command in ("QM 18", "QM 23", "QM 28"):
        with pytest.raises(FlukeRejected) as e:
            scope.exchange(command, Reply.LINE)
        assert (e.value.ack, e.value.error_word) == (2, 0)


def test_fake_trend_mode_replays_the_trend_recordings():
    link = fake_link(mode="trend")
    assert link.exchange("QW 10", Reply.BLOCKS) == sim_data("qw10_trend.bin")
    assert link.exchange("QW 20", Reply.BLOCKS) == sim_data("qw20_trend.bin")
    assert link.exchange("QS", Reply.SETUP) == sim_data("qs_trend.bin")


def test_fake_keeps_clock_keypad_and_setup_registers():
    link = fake_link()
    port = link._port
    assert port.clock.year == 1995 and link.exchange("RD", Reply.LINE) == b"1995,1,1"
    link.exchange("WD 2026,11,29", Reply.ACK)
    link.exchange("WT 20,5,9", Reply.ACK)
    assert port.clock == datetime(2026, 11, 29, 20, 5, 9)
    assert link.exchange("RT", Reply.LINE) == b"20,5,9"
    link.exchange("GR", Reply.ACK)
    assert port.keypad_locked
    link.exchange("GL", Reply.ACK)
    assert not port.keypad_locked
    link.exchange("SS 3", Reply.ACK)
    link.program_setup(sim_data("qs_trend.bin"))
    assert link.exchange("QS 3", Reply.SETUP) == sim_data("qs_scope.bin") == port.registers[3]
    link.exchange("RS 3", Reply.ACK)
    assert port.setup == sim_data("qs_scope.bin")
    for command in ("AS", "TA", "CM", "DS"):               # GD and SO have tests of their own below
        assert link.exchange(command, Reply.ACK) == b""
    assert link.exchange("CV", Reply.LINE)


@pytest.mark.parametrize("command, word", [("SS 11", 4), ("QM 19", 4), ("PC 1234", 4), ("WD x", 2),
                                           ("RS 7", 0)])
def test_fake_refuses_bad_parameters(command, word):
    with pytest.raises(FlukeRejected) as e:
        fake_link().exchange(command, Reply.ACK)
    assert e.value.error_word == word


def test_state_rejection_hint_names_trendplot_only_for_readings_and_waveforms():
    link = fake_link(mode="scope")
    with pytest.raises(FlukeRejected) as e:
        link.exchange("QS 3", Reply.SETUP)
    assert e.value.ack == 2 and "present state" in str(e.value) and "TrendPlot" not in str(e.value)


@pytest.mark.parametrize("when", ["open", "close"])
def test_a_spuriously_refused_baud_change_is_asked_again(when):
    # bench: PC 1200 at close was once refused with ack 1 / word 2, leaving the meter at 19200
    port = FakeFluke123Port()
    link = SerialLink("COM6", open_port=lambda *a, **k: port)
    if when == "open":
        port.reject_next = []
        original = port.write

        def write(data, _armed=[True]):
            if data == b"PC 19200\r" and _armed:
                _armed.clear()
                port.reject_next = [1]
            return original(data)
        port.write = write
    link.open()
    assert port.meter_baud == 19200
    if when == "close":
        port.reject_next = [1]
    link.close()
    assert port.meter_baud == 1200 and not port.is_open


# ---- power: GD switches the meter off, SO switches it on ----------------------------------------------

def test_the_fake_meter_that_is_off_answers_nothing_but_so():
    port = FakeFluke123Port(powered_off=True)
    for command in (b"ID\r", b"IS\r", b"PC 19200\r"):
        port.write(command)
    assert port.in_waiting == 0 and port.log == [] and port.ignored == ["ID", "IS", "PC 19200"]
    port.write(b"SO\r")
    assert port.read(2) == b"0\r" and port.log == ["SO"]
    port.write(b"ID\r")
    assert port.read(2) == b"0\r"                           # on again, at the power-on speed


def test_the_fake_meter_goes_off_after_gd_and_comes_back_at_1200():
    port = FakeFluke123Port(meter_baud=19200)
    port.baudrate = 19200
    port.write(b"GD\r")
    assert port.read(2) == b"0\r"
    port.write(b"ID\r")
    assert port.in_waiting == 0 and port.ignored == ["ID"]
    port.write(b"SO\r")
    port.baudrate = 1200
    assert port.meter_baud == 1200


def test_power_off_goes_back_to_1200_baud_first_and_then_sends_gd_and_nothing_after():
    port = FakeFluke123Port()
    link = opened(port)
    assert port.meter_baud == 19200
    link.power_off()
    assert port.meter_baud == 1200 and port.log[-3:] == ["PC 1200", "IS", "GD"] and not port.powered
    log = list(port.log)
    link.close()
    assert port.log == log and port.ignored == [] and not port.is_open     # no restore attempt on an off meter


def test_power_off_sends_gd_one_byte_at_a_time_like_any_command():
    port = FakeFluke123Port()
    link = opened(port)
    port.writes.clear()
    link.power_off()
    assert b"\x11GD\r" in sent(port.writes) and [w for w in port.writes if w == b"G"] == [b"G"]
    link.close()


def test_power_off_does_not_send_gd_when_1200_baud_cannot_be_reached():
    port = FakeFluke123Port()
    link = opened(port)
    port.fail_next_write_of = "PC 1200"
    with pytest.raises(OSError):
        link.power_off()
    assert "GD" not in port.log and port.powered
    link.close()


def test_power_off_that_fails_still_leaves_nothing_to_restore():
    port = FakeFluke123Port()
    link = opened(port)
    port.fail_next_write_of = "GD"
    with pytest.raises(OSError):
        link.power_off()
    link.close()
    assert port.log.count("PC 1200") == 1 and port.meter_baud == 1200       # the one before GD, no more


def test_open_without_identifying_sends_nothing():
    port = FakeFluke123Port(powered_off=True)
    link = link_over(port)
    link.open(identify=False)
    assert port.writes == [] and port.baudrate == 1200 and link.identity == ""
    link.close()
    assert port.writes == [] and not port.is_open           # nothing to restore: the speed was never changed


def test_power_on_sends_so_at_1200_and_identifies_nothing():
    port = FakeFluke123Port(powered_off=True)
    link = link_over(port)
    link.open(identify=False)
    link.power_on()
    assert port.log == ["SO"] and port.powered and port.baudrate == 1200
    link.close()
    assert port.log == ["SO"] and not port.is_open


def test_power_on_waits_the_settle_time_before_anything_more_is_sent(clock, monkeypatch):
    port = FakeFluke123Port(powered_off=True)
    times = []
    write = port.write
    monkeypatch.setattr(port, "write", lambda data: (times.append((time.monotonic(), bytes(data))), write(data))[1])
    link = link_over(port)
    link.open(identify=False)
    link.power_on()
    cr = [t for t, data in times if data == b"\r"][-1]
    assert clock.now - cr >= _SETTLE_S
    link.identify()                                         # only now is the meter asked who it is
    assert link.identity.startswith("FLUKE 123") and port.meter_baud == 19200
    assert port.log[:2] == ["SO", "ID"] and min(t for t, d in times if d == b"I") - cr >= _SETTLE_S
    link.close()
    assert port.meter_baud == 1200 and port.powered


def test_power_on_that_the_meter_does_not_answer_says_what_to_check():
    port = FakeFluke123Port(powered_off=True, meter_baud=19200)     # not at the speed the host uses
    link = link_over(port)
    link.open(identify=False)
    with pytest.raises(ScopeTimeout, match="power adapter"):
        link.power_on()
    link.close()
    assert not port.is_open
