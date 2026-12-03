import logging

from freescope import hardware as hw
from freescope.fake import FakeTransport
from freescope.scope import Scope
from freescope.service.guard import TransferGuard


def _read_packets(g, n):
    for _ in range(n):
        g.write(hw.WAVEFORM_QUERY)
        g.read_raw()


def test_clean_holder_needs_no_recovery():
    fake = FakeTransport()
    g = TransferGuard(fake)
    Scope(g).capture()
    assert g.recover() == []


def test_unread_reply_discarded():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write("*IDN?")
    assert g.unread_reply
    assert g.recover() == ["discarded unread reply"]
    assert "FAKE" not in g.query(":TIMebase:SCALe?")


def test_part_read_transfer_drained():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 400000")
    assert g.baseline_depth == 4000
    _read_packets(g, 3)
    assert g.pending_transfer
    actions = g.recover()
    assert any(a.startswith("drained transfer") for a in actions)
    assert "restored depth 4000" in actions
    assert actions.index("restored depth 4000") > 0
    assert fake.jammed is False
    Scope(fake).capture()
    assert fake.jammed is False


def test_depth_restored_without_transfer():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 40000")
    assert g.recover() == ["restored depth 4000"]
    assert fake.depth == 4000


def test_reset_forgets_baseline():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 40000")
    g.reset()
    assert g.baseline_depth is None
    assert g.recover() == []
    assert fake.depth == 40000


def test_timeout_ms_passthrough():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.timeout_ms = 1234
    assert fake.timeout_ms == 1234 and g.timeout_ms == 1234


def test_empty_packet_leaves_pending_unchanged():
    fake = FakeTransport()
    g = TransferGuard(fake)
    fake.empty_packets = 1
    _read_packets(g, 1)
    assert not g.pending_transfer and not g.unread_reply


def test_unread_final_packet_not_drained():
    fake = FakeTransport()
    fake.state["CHAN2:DISP"] = True          # 8000 bytes: two packets
    g = TransferGuard(fake)
    _read_packets(g, 1)
    assert g.pending_transfer
    g.write(hw.WAVEFORM_QUERY)               # the last packet, never read
    assert g.recover() == ["discarded unread reply"]


def test_recover_never_raises_dso_error():
    from freescope.errors import DsoError

    class Bad(FakeTransport):
        def write(self, cmd):
            if cmd.startswith(":ACQuire:POINts ") and self.depth != 4000 and self.armed:
                raise DsoError("USB I/O error: gone")
            super().write(cmd)

    fake = Bad()
    fake.armed = False
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 40000")
    fake.armed = True
    assert g.recover() == []
    assert g.baseline_depth is None and not g.unread_reply and not g.pending_transfer


def test_recover_without_depth_restore_still_drains():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 40000")
    _read_packets(g, 3)
    actions = g.recover(restore_depth=False)
    assert len(actions) == 1 and actions[0].startswith("drained transfer")
    assert fake.depth == 40000 and fake.jammed is False
    assert g.baseline_depth is None and not g.pending_transfer


def test_query_timeout_after_write_leaves_reply_to_discard():
    from freescope.errors import ScopeTimeout

    class SlowReply(FakeTransport):
        def query(self, cmd):
            self.write(cmd)                          # the request went out...
            raise ScopeTimeout("no reply in time")   # ...but the reply arrived too late

    fake = SlowReply()
    g = TransferGuard(fake)
    import pytest
    with pytest.raises(ScopeTimeout):
        g.query("*IDN?")
    assert g.unread_reply
    assert g.recover() == ["discarded unread reply"]
    assert "FAKE" not in FakeTransport.query(fake, ":TIMebase:SCALe?")   # in step again


def test_successful_query_leaves_nothing_unread():
    g = TransferGuard(FakeTransport())
    g.query("*IDN?")
    assert not g.unread_reply and g.recover() == []


def _finished(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "an abandoned transfer before" in r.getMessage()]


def test_depth_write_mid_transfer_drains_first(caplog):
    # the old transfer keeps coming after a depth change (probe 10): finish it, then forward the write, so a
    # later run-cycle doesn't jam the unit (docs/hardware-notes.md s.8)
    caplog.set_level(logging.INFO, logger="freescope.service")
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 400000")
    _read_packets(g, 3)
    assert g.pending_transfer
    g.write(":ACQuire:POINts 4000")
    i = fake.log.index(":ACQuire:POINts 4000")
    assert fake.log[i - 1] == hw.WAVEFORM_QUERY and fake.log[:i].count(hw.WAVEFORM_QUERY) == 100
    assert fake.log[i + 1:] == []
    assert not g.pending_transfer and fake.pending_offset == 0 and fake.depth == 4000
    assert g.baseline_depth == 4000
    assert _finished(caplog) == ["finished an abandoned transfer before :ACQuire:POINts 4000 (97 packets)"]
    fake.write(":RUNning OFF")
    fake.write(":RUNning ON")
    assert len(Scope(g).capture().ch1.volts) == 4000 and not fake.jammed


def test_run_write_mid_transfer_drains_first(caplog):
    caplog.set_level(logging.INFO, logger="freescope.service")
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 400000")
    _read_packets(g, 3)
    g.write(":RUNning OFF")
    i = fake.log.index(":RUNning OFF")
    assert fake.log[:i].count(hw.WAVEFORM_QUERY) == 100 and fake.log[i + 1:] == []
    assert not g.pending_transfer and fake.pending_offset == 0
    assert _finished(caplog) == ["finished an abandoned transfer before :RUNning OFF (97 packets)"]
    g.write(":ACQuire:POINts 4000")
    g.write(":RUNning ON")
    assert len(Scope(g).capture().ch1.volts) == 4000 and not fake.jammed


def test_unread_waveform_reply_then_depth_write():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 400000")
    _read_packets(g, 3)
    g.write(hw.WAVEFORM_QUERY)              # a reply never read (Ctrl-C while waiting for it)
    g.write(":ACQuire:POINts 4000")
    assert not g.pending_transfer and not g.unread_reply and fake.pending_offset == 0
    assert g.query(":ACQuire:POINts?") == "4000"
    fake.write(":RUNning OFF")
    fake.write(":RUNning ON")
    assert len(Scope(g).capture().ch1.volts) == 4000 and not fake.jammed


def test_depth_and_run_writes_without_transfer_drain_nothing():
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 40000")
    g.write(":RUNning OFF")
    g.write(":RUNning ON")
    g.query(":RUNning?")
    assert hw.WAVEFORM_QUERY not in fake.log
    _read_packets(g, 3)                    # 40K: part-read
    g.write(":TIMebase:SCALe 1e-3")        # other writes mid-transfer don't drain
    assert g.pending_transfer and fake.log.count(hw.WAVEFORM_QUERY) == 3


def test_failed_drain_before_a_depth_write_still_forwards_it(monkeypatch, caplog):
    from freescope.errors import ScopeTimeout
    from freescope.service import guard as guard_mod

    def stuck(t, stall_s=10.0):
        raise ScopeTimeout("abandoned waveform transfer did not finish")
    monkeypatch.setattr(guard_mod, "drain_transfer", stuck)
    caplog.set_level(logging.INFO, logger="freescope.service")
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 400000")
    _read_packets(g, 3)
    g.write(":ACQuire:POINts 4000")        # never raises from the drain
    assert fake.depth == 4000 and not g.pending_transfer
    msgs = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("could not finish an abandoned transfer before :ACQuire:POINts 4000")
               and "forwarding it anyway" in m for m in msgs), msgs
    assert g.recover(restore_depth=False) == []   # no second futile drain at lock end


def test_recover_keeps_the_depth_after_a_failed_drain(monkeypatch, caplog):
    # a depth change with the old transfer unfinished sets up a jam on the next run-cycle (hardware-notes s.8)
    from freescope.errors import ScopeTimeout
    from freescope.service import guard as guard_mod

    def stuck(t, stall_s=10.0):
        raise ScopeTimeout("abandoned waveform transfer did not finish")
    monkeypatch.setattr(guard_mod, "drain_transfer", stuck)
    caplog.set_level(logging.INFO, logger="freescope.service")
    fake = FakeTransport()
    g = TransferGuard(fake)
    g.write(":ACQuire:POINts 400000")
    _read_packets(g, 3)
    actions = g.recover()
    assert not any(a.startswith("restored depth") for a in actions)
    assert fake.depth == 400_000
    msgs = [r.getMessage() for r in caplog.records]
    assert any("not restoring depth 4000" in m for m in msgs), msgs
    assert g.baseline_depth is None and not g.pending_transfer


# ---- the measurement panel a holder borrowed (I1) -------------------------------------------------------------

def test_panel_turned_on_by_a_holder_is_turned_back_off_when_it_leaves():
    """`Scope.measure` puts the measurement panel on when it was off and switches it off again. A holder
    that dies mid-measurement cannot do the second half - its connection is gone - so the service does it
    with the depth of the same borrowed session."""
    fake = FakeTransport()
    fake.state["MEAS:ENAB"] = False
    g = TransferGuard(fake)
    assert g.query(":MEASure:ENABle?") == "OFF"
    g.write(":MEASure:ENABle ON")                 # the borrow: this is where the baseline is taken
    assert fake.state["MEAS:ENAB"] is True
    assert g.baseline_panel is False
    assert g.recover() == ["restored measurement panel off"]
    assert fake.state["MEAS:ENAB"] is False


def test_panel_left_as_it_was_found_costs_nothing():
    """A holder that found the panel on, and left it on, borrowed nothing: no baseline, no write."""
    fake = FakeTransport()
    g = TransferGuard(fake)                       # the fake starts with the panel on
    g.query(":MEASure:ENABle?")
    assert g.baseline_panel is None
    assert g.recover() == []
    assert fake.state["MEAS:ENAB"] is True


def test_a_panel_the_holder_put_back_himself_costs_nothing():
    """The ordinary measurement: on for the read, off again by the same client. The recovery at session
    end finds the panel where it found it and writes nothing."""
    fake = FakeTransport()
    fake.state["MEAS:ENAB"] = False
    g = TransferGuard(fake)
    Scope(g).measure(1, "freq")
    assert fake.state["MEAS:ENAB"] is False
    assert g.baseline_panel is False
    assert g.recover() == []


def test_a_later_holders_panel_is_never_reset():
    """The baseline belongs to one holder's session. When that session ends the baseline goes with it, so
    what the next holder finds the panel at is where it stays: no earlier holder's cleanup undoes it."""
    fake = FakeTransport()
    fake.state["MEAS:ENAB"] = False
    g = TransferGuard(fake)
    g.write(":MEASure:ENABle ON")                      # holder one borrows the panel from off
    assert g.recover() == ["restored measurement panel off"]
    assert fake.state["MEAS:ENAB"] is False
    g.write(":MEASure:ENABle ON")                      # holder two, starting from where holder one left it
    assert g.baseline_panel is False
    g.write(":MEASure:ENABle OFF")                     # ... and puts it back itself
    assert g.recover() == []                           # nothing borrowed left: nothing to undo
    g.write(":MEASure:ENABle ON")                      # holder three turns it on and says bye with it on
    assert g.baseline_panel is False
    g.reset()                                          # a clean bye: a panel set on purpose is left alone
    assert g.baseline_panel is None
    assert fake.state["MEAS:ENAB"] is True
    g.write(":MEASure:ENABle ON")                      # the next holder finds it on: it borrows nothing
    assert g.baseline_panel is True
    assert g.recover() == []
    assert fake.state["MEAS:ENAB"] is True


def test_panel_restore_is_skipped_with_the_depth_restore():
    """A per-operation timeout leaves the holder holding: nothing borrowed is undone while it is still
    working, exactly as for the depth."""
    fake = FakeTransport()
    fake.state["MEAS:ENAB"] = False
    g = TransferGuard(fake)
    g.write(":MEASure:ENABle ON")
    assert g.recover(restore_panel=False) == []
    assert fake.state["MEAS:ENAB"] is True


def test_a_dropped_panel_restore_write_is_retried_before_it_is_claimed():
    """The scope ignores a setting write now and then, which is why every other write in this library is
    read back and retried. The panel restore is the one write that matters most - the next holder meets
    whatever it left - so it is retried too, and only counted as restored once the scope agrees."""
    fake = FakeTransport()
    fake.state["MEAS:ENAB"] = False
    g = TransferGuard(fake)
    g.write(":MEASure:ENABle ON")                     # borrowed from off
    fake.drop_writes = 1                              # the first OFF write is ignored
    assert g.recover() == ["restored measurement panel off"]
    assert fake.state["MEAS:ENAB"] is False


def test_a_panel_that_never_takes_the_restore_is_reported_as_not_restored(caplog):
    """Saying "restored" when the scope is still on is worse than saying nothing: the service log is where
    a stuck panel is diagnosed. Out of retries, the recovery reports the failure and leaves the panel alone
    rather than writing forever."""
    import logging

    fake = FakeTransport()
    fake.state["MEAS:ENAB"] = False
    g = TransferGuard(fake)
    g.write(":MEASure:ENABle ON")
    fake.drop_writes = 10                             # every OFF write is ignored
    with caplog.at_level(logging.WARNING, logger="freescope.service"):
        assert g.recover() == []
    assert fake.state["MEAS:ENAB"] is True
    said = [r.getMessage() for r in caplog.records if "measurement panel" in r.getMessage()]
    assert said and "could not restore" in said[0], said
