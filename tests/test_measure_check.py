import time

import pytest

from metrideck import Scope
from metrideck.errors import CheckFailed, DsoError, InvalidMeasurement, NoTrigger, ProtocolError
from metrideck.fake import FakeTransport


@pytest.fixture
def scope():
    with Scope.open(fake=True) as s:
        s.ch1.set(scale=2, offset=0)
        s.timebase.scale = 500e-6
        s.ch2.set(enabled=True, scale=0.5, offset=0)
        s.trigger.edge(source=1, level=2.5)
        yield s


def test_measure_scope_items(scope):
    m = scope.measure(1, "freq", "vpp")
    assert m["freq"] == pytest.approx(1000, rel=0.01)
    assert m["vpp"] == pytest.approx(5.12, abs=0.2)


def test_measure_unknown_item(scope):
    with pytest.raises(ValueError, match="bogus"):
        scope.measure(1, "bogus")


def test_measure_unsupported_item_says_so(scope):
    with pytest.raises(ValueError, match="not supported"):
        scope.measure(1, "vrms")


def test_measure_disabled_channel_is_error(scope):
    scope.ch2.enabled = False
    with pytest.raises(ValueError, match="CH2 is off"):
        scope.measure(2, "vpp")


def test_measure_invalid_raises_and_none(scope):
    with pytest.raises(InvalidMeasurement):
        scope.measure(2, "freq")                      # generator off: flat line
    assert scope.measure(2, "freq", invalid="none") == {"freq": None}
    assert scope.measure(2, "vpp")["vpp"] < 0.2        # voltage items stay valid


def test_measure_restores_measure_enable(scope):
    scope.raw(":MEASure:ENABle OFF")
    scope.measure(1, "freq")
    assert scope.raw(":MEASure:ENABle?") == "OFF"


class _CtrlCMidRead(FakeTransport):
    """The connection as it is when Ctrl-C lands in an item query: the interrupt arrives there, and from
    that moment the socket is gone, exactly as `RemoteTransport` leaves it (a late reply would be read as
    the next request). So the panel this measurement turned on cannot be put back over that connection."""

    def __init__(self) -> None:
        super().__init__()
        self.gone = False

    def _refuse_if_gone(self) -> None:
        if self.gone:
            raise DsoError("lost connection to the scope service: connection closed")

    def write(self, cmd: str) -> None:
        self._refuse_if_gone()
        super().write(cmd)

    def query(self, cmd: str) -> str:
        self._refuse_if_gone()
        if "ITEM?" in cmd.upper():
            self.gone = True                    # the socket is dropped as the interrupt travels
            raise KeyboardInterrupt
        return super().query(cmd)


class _CtrlCAtEnableReadback(FakeTransport):
    """The connection as it is when Ctrl-C lands *between* borrowing the panel and reading from it: the
    enable write reached the scope, and the socket is still perfectly usable afterwards. Nothing is dropped
    here - only an interrupt in the one moment the measurement had not put under its own cleanup."""

    def __init__(self) -> None:
        super().__init__()
        self.enable_queries = 0

    def query(self, cmd: str) -> str:
        if "ENAB" in cmd.upper():
            self.enable_queries += 1
            if self.enable_queries == 3:      # what, the write, and the readback that confirms it
                raise KeyboardInterrupt     # lands here: the panel is on, the read never started
        return super().query(cmd)


def test_ctrl_c_between_borrowing_the_panel_and_reading_leaves_it_off():
    """The panel is borrowed before the acquisition starts, so it has to be inside the same cleanup as the
    acquisition: an interrupt that lands after the enable worked and before the read began still puts it
    back, over a connection that is working fine."""
    transport = _CtrlCAtEnableReadback()
    transport.state["MEAS:ENAB"] = False
    with pytest.raises(KeyboardInterrupt):
        Scope(transport).measure(1, "freq")
    assert transport.state["MEAS:ENAB"] is False, transport.log


def test_ctrl_c_in_a_read_is_what_measure_raises():
    """Ctrl-C in an item query, with the panel borrowed from off: `measure` raises the interrupt, not the
    `DsoError` of a panel restore the dead connection cannot carry. The panel is left on for the service
    to put back (see `service.guard`), and the caller is told the truth about what stopped the read."""
    transport = _CtrlCMidRead()
    transport.state["MEAS:ENAB"] = False
    with pytest.raises(KeyboardInterrupt):
        Scope(transport).measure(1, "freq")
    assert transport.state["MEAS:ENAB"] is True         # nothing could be written over the dead socket


def test_measure_computed(scope):
    m = scope.measure(1, "freq", "vrms", "duty", computed=True)
    assert m["freq"] == pytest.approx(1000, rel=0.01)
    assert m["duty"] == pytest.approx(50, abs=2)
    assert m["vrms"] == pytest.approx(3.5, abs=0.2)


def test_capture_is_fresh(scope):
    scope.capture()
    scope.gen.set("sine", 3e3, 2)
    scope.gen.enabled = True
    cap = scope.capture()
    assert cap.ch2.freq() == pytest.approx(3000, rel=0.01)


def test_capture_two_channels_same_acquisition(scope):
    scope.gen.set("sine", 3e3, 2)
    scope.gen.enabled = True
    cap = scope.capture()
    assert cap.ch1.freq() == pytest.approx(1000, rel=0.01)
    assert cap.ch2.freq() == pytest.approx(3000, rel=0.01)
    assert cap.triggered is True


def test_capture_restores_state(scope):
    before = scope.settings()
    scope.capture()
    assert scope.settings() == before


def test_capture_untriggered_in_auto(scope):
    scope.trigger.edge(source=2, level=0.5)            # flat CH2, Auto sweep free-runs
    cap = scope.capture()
    assert cap.triggered is False


def test_no_trigger_normal_sweep(scope):
    scope.trigger.edge(source=2, level=0.5)
    scope.trigger.sweep = "normal"
    t0 = time.monotonic()
    with pytest.raises(NoTrigger):
        scope.capture(timeout_s=0.2)
    assert time.monotonic() - t0 < 1.0


def test_capture_stopped_scope_returns_frozen_frame(scope):
    scope.running = False
    a = scope.capture()
    b = scope.capture()
    assert (a.ch1.volts == b.ch1.volts).all()
    assert scope.running is False


def test_check_pass(scope):
    r = scope.check(1, "freq", 990, 1010)
    assert r.passed and r.value == pytest.approx(1000, rel=0.01)


def test_check_out_of_range(scope):
    with pytest.raises(CheckFailed) as e:
        scope.check(1, "freq", 2000, 3000)
    assert e.value.value == pytest.approx(1000, rel=0.01)
    assert "2000..3000" in str(e.value)


def test_check_no_signal_is_failure(scope):
    with pytest.raises(CheckFailed) as e:
        scope.check(2, "freq", 990, 1010)
    assert e.value.value is None
    assert "no signal" in str(e.value)


def test_check_no_trigger_is_failure(scope):
    scope.trigger.edge(source=2, level=0.5)
    scope.trigger.sweep = "normal"
    with pytest.raises(CheckFailed, match="no signal"):
        scope.check(2, "freq", 990, 1010, computed=True, timeout_s=0.2)


def test_check_computed(scope):
    assert scope.check(1, "freq", 990, 1010, computed=True).passed


def test_check_computed_no_signal(scope):
    with pytest.raises(CheckFailed, match="no signal"):
        scope.check(2, "freq", 990, 1010, computed=True)


def test_check_reversed_limits(scope):
    with pytest.raises(ValueError):
        scope.check(1, "freq", 1010, 990)


# ---------- review fixes ----------

def test_capture_survives_dropped_runcycle_write(scope):
    """Review C2: a dropped ':RUNning OFF' must not yield a stale frame."""
    scope.capture()
    scope.ch1.scale = 5
    scope.transport.drop_writes = 1
    cap = scope.capture()
    assert cap.ch1.vdiv == 5.0


def test_stale_first_frame_is_retried(scope, monkeypatch):
    """Review C2: a stale frame (metadata disagrees with settings) is retried, never returned."""
    scope.capture()
    scope.ch1.scale = 5
    monkeypatch.setattr(type(scope), "_fresh_acquisition", lambda self: None)   # no run-cycle at all
    scope.transport._stale_next = True
    assert scope.capture().ch1.vdiv == 5.0


def test_persistently_stale_frame_raises(scope, monkeypatch):
    import dataclasses

    import metrideck.scope as scope_mod
    real = scope_mod.read_transfer

    def stale(t, **kw):
        meta, data = real(t, **kw)
        return dataclasses.replace(meta, vdiv=(10.0,) + meta.vdiv[1:]), data
    monkeypatch.setattr(scope_mod, "read_transfer", stale)
    with pytest.raises(ProtocolError, match="stale"):
        scope.capture()


def test_clipped_voltage_check_fails(scope):
    """Review I3: a signal beyond the ADC range must not pass a voltage check."""
    scope.ch1.scale = 0.5                    # 0-5 V square clips at 127 counts = 2.54 V
    with pytest.raises(CheckFailed, match="clipped"):
        scope.check(1, "vmax", 2, 3)
    with pytest.raises(CheckFailed, match="clipped"):
        scope.check(1, "vpp", 2, 3, computed=True)
    assert scope.capture().ch1.clipped


def test_clipped_signal_time_items_still_valid(scope):
    scope.ch1.scale = 0.5
    assert scope.check(1, "freq", 990, 1010).passed


def test_check_on_stopped_scope_is_error(scope):
    """Review I4: a frozen frame must not silently pass a check."""
    scope.running = False
    with pytest.raises(DsoError, match="stopped") as e:
        scope.check(1, "freq", 990, 1010)
    assert not isinstance(e.value, CheckFailed)
    assert scope.capture().fresh is False


def test_single_sweep_capture_is_not_fresh(scope):
    """Review M2: the unit stays in Single sweep after the shot and does not restart itself, so the frame it
    hands out is its frozen one - it may predate the current settings and is not fresh.

    The frame still matches the settings, though, so it can still be measured: a single shot is exactly
    the frame the user wanted."""
    scope.trigger.sweep = "single"
    cap = scope.capture()
    assert cap.fresh is False
    assert scope.check(1, "freq", 990, 1010).value == pytest.approx(1000, rel=0.01)


def test_single_sweep_frame_that_predates_the_settings_is_refused(scope):
    """After a settings change the frozen frame no longer matches them: every number taken from it would
    be wrong by the ratio the settings changed, so the check refuses instead."""
    scope.trigger.sweep = "single"
    scope.capture()
    scope.timebase.scale = 100e-6
    with pytest.raises(DsoError, match="stopped") as e:
        scope.check(1, "freq", 990, 1010)
    assert "predates" in str(e.value)


@pytest.mark.parametrize("change", [
    lambda s: setattr(s.ch1, "offset", 2.0), lambda s: setattr(s.ch1, "scale", 5.0),
    lambda s: setattr(s.ch1, "probe", 10), lambda s: setattr(s.ch2, "enabled", not s.ch2.enabled),
], ids=["offset", "scale", "probe", "channels"])
@pytest.mark.parametrize("read_again", [False, True], ids=["", "read again since"])
def test_single_sweep_frame_that_predates_the_vertical_settings_is_refused(scope, change, read_again):
    """Issue #70: the frozen frame is converted with the offset of now, so it may not be checked after a change."""
    scope.trigger.sweep = "single"
    scope.running = False
    scope.capture()
    assert scope.check(1, "vavg", -100, 100, computed=True).passed
    assert scope.check(1, "vavg", -100, 100, computed=True).passed          # nothing changed: the same frame again
    change(scope)
    if read_again:
        scope.capture()             # a capture of the same frozen frame does not make it one of these settings
    with pytest.raises(DsoError, match="predates"):
        scope.check(1, "vavg", -100, 100, computed=True)
    scope.running = True
    assert scope.check(1, "freq", 990, 1010).passed
