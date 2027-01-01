import logging

import pytest

from metrideck import Scope
from metrideck.errors import ScopeNotFound, ScopeTimeout, SettingMismatch
from metrideck.transport import VisaTransport


@pytest.fixture
def scope():
    with Scope.open(fake=True) as s:
        yield s


# ---------- Task 5: connection ----------

def test_open_fake_identity(scope):
    ident = scope.identity
    assert ident.model == "DSO2D15"
    assert ident.serial == "FAKE0001"
    assert ident.firmware == "3.0.0(230831.00)"


def test_raw_query_and_write(scope):
    assert scope.raw(":TIMebase:SCALe 0.001") is None
    assert scope.raw(":TIMebase:SCALe?") == "1.000000e-03"


def test_context_manager_closes():
    s = Scope.open(fake=True)
    with s:
        pass
    assert s.transport.closed


def test_open_not_found(monkeypatch):
    def nothing(cls, resource=None, timeout_ms=3000):
        raise ScopeNotFound("no Hantek DSO2000 scope found on USB")
    monkeypatch.setattr("metrideck.service.launch.find_service", lambda: None)
    monkeypatch.setattr(VisaTransport, "open", classmethod(nothing))
    with pytest.raises(ScopeNotFound):
        Scope.open(direct=True)


# ---------- Task 6: settings ----------

def test_channel_roundtrip(scope):
    scope.ch1.scale = 2
    assert scope.ch1.scale == 2.0
    scope.ch2.enabled = True
    assert scope.ch2.enabled is True
    scope.ch2.coupling = "ac"
    assert scope.ch2.coupling == "AC"
    assert scope.channel(2) is not None


def test_channel_set_returns_actuals(scope):
    actual = scope.ch2.set(scale=1, offset=2.5)
    assert actual == {"scale": 1.0, "offset": 2.48}      # offset snaps to 1 count = 40 mV


def test_out_of_range_rejected_before_send(scope):
    before = dict(scope.transport.state)
    with pytest.raises(ValueError, match="scale"):
        scope.ch1.scale = 1e6
    with pytest.raises(ValueError, match="1-2-5"):
        scope.ch1.scale = 3e-3
    with pytest.raises(ValueError):
        scope.timebase.scale = 3e-4
    with pytest.raises(ValueError):
        scope.ch1.probe = 5
    with pytest.raises(ValueError):
        scope.ch1.coupling = "XY"
    assert scope.transport.state == before


def test_scale_respects_probe(scope):
    scope.ch1.probe = 10
    assert scope.ch1.scale == 100.0          # probe multiplies the displayed scale
    scope.ch1.scale = 20
    assert scope.ch1.scale == 20.0


def test_timebase(scope):
    scope.timebase.scale = 500e-6
    assert scope.timebase.scale == pytest.approx(5e-4)
    assert scope.timebase.srate == pytest.approx(5e5)


def test_trigger_edge_and_sweep(scope):
    scope.ch2.scale = 1
    out = scope.trigger.edge(source=2, level=1.0, slope="fall")
    assert out == {"source": 2, "level": 1.0, "slope": "fall", "mode": "edge"}
    scope.trigger.sweep = "normal"
    assert scope.trigger.sweep == "normal"
    assert scope.trigger.status in ("TRIGed", "NOTRIG")


def test_gen_set_returns_actuals(scope):
    assert scope.gen.set("sine", 1e3, 2.0) == {"shape": "sine", "freq": 1000.0, "amplitude": 2.0,
                                               "offset": 0.0, "duty": 50.0}
    scope.gen.enabled = True
    assert scope.gen.enabled is True


def test_unknown_gen_shape(scope):
    with pytest.raises(ValueError, match="shape"):
        scope.gen.set("triangle-ish", 1e3, 1)


def test_gen_out_of_range(scope):
    with pytest.raises(ValueError, match="amplitude"):
        scope.gen.set("sine", 1e3, 10)
    with pytest.raises(ValueError, match="freq"):
        scope.gen.set("sine", 1e8, 1)


def test_snapped_value_warns(scope, caplog):
    scope.ch2.scale = 1
    scope.trigger.source = 2
    with caplog.at_level(logging.WARNING):
        got = scope.trigger.edge(source=2, level=0.123)["level"]
    assert got == pytest.approx(0.12)
    assert "0.12" in caplog.text


def test_snapped_value_strict_raises():
    with Scope.open(fake=True, strict=True) as s:
        s.ch2.scale = 1
        with pytest.raises(SettingMismatch):
            s.trigger.edge(source=2, level=0.123)


def test_dropped_write_is_retried(scope):
    scope.transport.drop_writes = 2
    scope.ch1.scale = 2
    assert scope.ch1.scale == 2.0


def test_single_then_auto_keeps_running_restorable(scope):
    snap = scope.settings()
    scope.trigger.sweep = "single"          # stops the scope
    assert scope.running is False
    scope.apply_settings(snap)
    assert scope.trigger.sweep == "auto"
    assert scope.running is True


def test_preserved_restores_on_exception(scope):
    before = scope.settings()
    with pytest.raises(RuntimeError, match="boom"):
        with scope.preserved():
            scope.ch1.scale = 2
            scope.timebase.scale = 1e-3
            scope.gen.set("square", 5e3, 1.0, duty=25)
            scope.gen.enabled = True
            scope.trigger.sweep = "single"
            raise RuntimeError("boom")
    assert scope.settings() == before


def test_preserved_leaves_out_what_it_is_told_to(scope):
    """A generator that was on before is not switched on again; an outer block that wants it back still gets it."""
    scope.gen.enabled = True
    with scope.preserved():
        with scope.preserved(but_not=":DDS"):
            scope.ch1.scale = 2
            scope.gen.enabled = False
        assert scope.gen.enabled is False and scope.ch1.scale != 2
    assert scope.gen.enabled is True


def test_preserved_restore_tolerates_snap_and_drops(scope):
    scope.ch2.scale = 1
    scope.trigger.source = 2
    scope.transport.write(":TRIGger:EDGe:LEVel 0.5")
    before = scope.settings()
    with scope.preserved():
        scope.ch2.scale = 2                  # level 0.5 can't be represented exactly at 80 mV steps
        scope.transport.drop_writes = 1
    assert scope.ch2.scale == 1.0
    assert scope.settings()[":CHANnel2:SCALe"] == before[":CHANnel2:SCALe"]


# ---------- restore only what changed (hardware queries cost ~0.16 s each) ----------

class _Spy:
    def __init__(self, t):
        self.t, self.writes, self.queries = t, [], []
        self._w, self._q = t.write, t.query
        t.write = self.write
        t.query = self.query

    def write(self, cmd):
        if not cmd.split(" ")[0].endswith("?"):
            self.writes.append(cmd)
        self._w(cmd)

    def query(self, cmd):
        self.queries.append(cmd)
        return self._q(cmd)


def test_preserved_without_changes_costs_nothing(scope):
    spy = _Spy(scope.transport)
    with scope.preserved():
        pass
    assert spy.writes == [] and spy.queries == []


def test_preserved_restores_only_touched_settings(scope):
    spy = _Spy(scope.transport)
    with scope.preserved():
        scope.ch1.scale = 2
        spy.writes.clear()
    restored = {w.split(" ")[0] for w in spy.writes}
    assert restored == {":CHANnel1:SCALe"}
    assert scope.ch1.scale == 10.0


def test_preserved_tracks_side_effects(scope):
    before = scope.settings()
    with scope.preserved():
        scope.ch2.scale = 1
        scope.trigger.source = 2
        scope.raw(":TRIGger:EDGe:LEVel 0.123")     # raw writes are journaled too
        scope.ch2.scale = 0.5                        # moves offset/level snapping
        scope.trigger.source = 1
        scope.trigger.sweep = "single"               # triggers on CH1, then stops the scope
        scope.capture()
    assert scope.settings() == before


def test_nested_preserved(scope):
    before = scope.settings()
    with scope.preserved():
        scope.ch1.scale = 2
        with scope.preserved():
            scope.ch1.scale = 5
            scope.timebase.scale = 1e-3
        assert scope.ch1.scale == 2.0
        assert scope.timebase.scale == pytest.approx(5e-3)
    assert scope.settings() == before


def test_nested_preserved_inner_opens_immediately(scope):
    """Review C1: equal (empty) journals must not be confused with each other."""
    before = scope.settings()
    with scope.preserved():
        with scope.preserved():
            scope.ch1.scale = 2
        scope.timebase.scale = 1e-3
    assert scope.settings() == before
    assert scope._journals == []


def test_preserved_restore_failure_logs_without_traceback(scope, caplog):
    """Review I5: a failed restore (scope unplugged) logs one line, and the original error propagates."""
    with pytest.raises(RuntimeError, match="boom"):
        with scope.preserved():
            scope.ch1.scale = 2
            scope.transport.hang = True
            raise RuntimeError("boom")
    recs = [r for r in caplog.records if "restore" in r.getMessage()]
    assert recs and all(r.exc_info is None for r in recs)


def _fail_query(scope, monkeypatch, text: str) -> None:
    query = scope.transport.query

    def failing(cmd: str) -> str:
        if text in cmd:
            raise ScopeTimeout("no answer")
        return query(cmd)

    monkeypatch.setattr(scope.transport, "query", failing)


def test_preserved_switches_the_generator_off_although_another_setting_fails(scope, monkeypatch):
    with pytest.raises(ScopeTimeout):
        with scope.preserved():
            scope.timebase.set(scale=1e-3)
            scope.gen.set("sine", 1e3, 1.0)
            scope.gen.enabled = True
            _fail_query(scope, monkeypatch, ":TIMebase:SCALe")
    assert scope.transport.state["DDS:SWIT"] is False
    assert scope.transport.state["DDS:FREQ"] == 1e6, "and the settings after the one that failed"


def test_preserved_does_not_switch_the_generator_on_with_settings_that_are_not_its_own(scope, monkeypatch):
    scope.gen.enabled = True
    with pytest.raises(ScopeTimeout):
        with scope.preserved():
            scope.gen.enabled = False
            scope.gen.set("sine", 1e3, 1.0)
            _fail_query(scope, monkeypatch, ":DDS:AMP")
    assert scope.transport.state["DDS:SWIT"] is False


def test_preserved_restores_the_generators_settings_before_it_is_on_again(scope):
    scope.gen.enabled = True
    with scope.preserved():
        scope.gen.enabled = False
        scope.gen.set("sine", 1e3, 1.0)
        scope.transport.log.clear()
    writes = [c for c in scope.transport.log if c.startswith(":DDS") and "?" not in c]
    assert writes[-1].startswith(":DDS:SWITch") and len(writes) > 1
    assert scope.transport.state["DDS:SWIT"] is True
