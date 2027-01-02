"""What a capture of a LAN scope says about itself, on both makes: K7 to K10, K67, K73, K84 and K97."""
from __future__ import annotations

import contextlib
import inspect

import pytest

from metrideck.datalog.sources import ScpiScopeSource
from metrideck import quantities as qty
from metrideck.records.report import setup_rows
from metrideck.errors import DsoError, ScopeTimeout, ServiceGone
from metrideck.instruments.scpi_scopes import base
from metrideck.instruments.scpi_scopes.rigol_dho import FakeRigolDHO, RigolDHO
from metrideck.instruments.scpi_scopes.siglent_hd import FakeSiglentHD, SiglentHD
from metrideck.service import launch
from metrideck.transport import FakeScpiTransport

from test_lan_scope_sharing import ADDRESS, start_service  # noqa: F401 - the fixture

MAKES = {"siglent": (SiglentHD, FakeSiglentHD, ":TRIGGER:STATUS?", ":TRIGGER:STOP", ["Arm", "Ready"], "siglent-sds800x-hd"),
         "rigol": (RigolDHO, FakeRigolDHO, ":TRIG:STAT?", ":STOP", ["WAIT"], "rigol-dho800")}


def _open(make: str, state: str | None = None, **sim_kw):
    """(driver, simulator, transport); `state`: what the scope says about its trigger."""
    driver, simulator, ask, _stop, _waiting, _model = MAKES[make]
    sim = simulator(**{"points": 2000, **sim_kw})
    link = FakeScpiTransport(lambda c: state if state is not None and c.strip().upper() == ask else sim.handle(c))
    return driver(link), sim, link


# ---- whether it triggered, and whether the record is a new one

@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("depth", [None, 1000])
def test_a_record_from_before_is_not_called_new(make, depth):
    for state in MAKES[make][4]:
        cap = _open(make, state)[0].capture(channels=[1], depth=depth)
        assert (cap.triggered, cap.fresh) == (False, False), state
    scope, sim, link = _open(make)
    assert scope.capture(channels=[1], depth=depth).fresh is True
    assert _open(make, "AUTO")[0].capture(channels=[1], depth=depth).triggered is False
    sim.running = False
    link.commands.clear()
    assert scope.capture(channels=[1], depth=depth).fresh is False
    assert not sim.running, "a scope that was stopped stays stopped"


@pytest.mark.parametrize("make", MAKES)
def test_several_channels_come_from_one_record(make):
    scope, sim, link = _open(make)
    scope.capture(channels=[1, 2], depth=1000)
    stop = [c.upper() for c in link.commands].index(MAKES[make][3])
    assert stop < min(i for i, c in enumerate(link.commands) if "WAV" in c.upper()) and sim.running
    link.commands.clear()
    scope.capture(channels=[1], depth=1000)                 # Live of one channel does not stop the scope
    assert MAKES[make][3] not in [c.upper() for c in link.commands]


@pytest.mark.parametrize("make", MAKES)
def test_a_log_does_not_take_an_old_record_for_a_new_reading(make):
    source = ScpiScopeSource(_open(make, MAKES[make][4][0])[0])
    value, why = source.read(["ch1.vpp"])["ch1.vpp"]
    assert value is None and "waits for a trigger" in why


# ---- a channel that is off

@pytest.mark.parametrize("make", MAKES)
def test_a_channel_that_is_off_is_refused(make):
    scope, _sim, _link = _open(make)
    for ask in (lambda: scope.capture(channels=[1, 3]), lambda: scope.measure(3, "vpp"), lambda: scope.measure(3)):
        with pytest.raises(DsoError, match="CH3 is off"):
            ask()
    assert scope.measure(1, "vpp") > 1
    got = ScpiScopeSource(scope).read(["ch1.vpp", "ch3.vpp"])
    assert got["ch1.vpp"][0] > 1 and got["ch3.vpp"] == (None, "CH3 is off")


@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("depth", [0, -5, 2.5, True])
def test_a_depth_that_is_none_is_refused(make, depth):
    with pytest.raises(ValueError, match="depth"):
        _open(make)[0].capture(channels=[1], depth=depth)


# ---- the settings that go with it

@pytest.mark.parametrize("make", MAKES)
def test_nobody_gets_the_scope_between_a_capture_and_its_settings(make):
    scope, _sim, link = _open(make)
    log = []

    @contextlib.contextmanager
    def hold():
        log.append("hold")
        yield
        log.append("let go")

    link.hold = hold
    for name in ("capture", "settings"):
        real = getattr(scope, name)
        setattr(scope, name, lambda *a, _r=real, _n=name, **k: (log.append(_n), _r(*a, **k))[1])
    scope.capture_with_settings(channels=[1])
    outer = 0
    for word in log:
        outer += {"hold": 1, "let go": -1}.get(word, 0)
        assert outer > 0 or word == "let go", log
    assert log.count("capture") == log.count("settings") == 1 and outer == 0


@pytest.mark.parametrize("make", MAKES)
def test_the_trigger_is_in_the_report_and_level_line(make):
    scope = _open(make)[0]
    scope.set_channel(3, enabled=True)
    scope.set_trigger(source="CH3", slope="FALLING", level=0.25, mode="NORMAL")
    st = scope.settings()
    channels, other = setup_rows(st)
    rows = dict(other)
    assert rows["Trigger source"] == "CH3" and rows["Trigger slope"] == "falling" and rows["Trigger level"] == "250 mV"
    assert channels[0] == ("Displayed", "on", "on", "on", "off")
    assert qty.is_edge_trigger(st) and float(qty.edge_trigger(st, "LEVel")) == 0.25
    assert not qty.is_edge_trigger({**st, ":TRIGger:TYPE": "PULSe"})


@pytest.mark.parametrize("make, want", [("siglent", "C2"), ("rigol", "CHAN2")])
@pytest.mark.parametrize("source", [2, "2", "C2", "ch2", "CHAN2", "Channel2"])
def test_every_way_to_name_the_trigger_channel(make, want, source):
    scope, sim, _link = _open(make)
    scope.set_trigger(source=source)
    assert sim.trig_source == want
    with pytest.raises(ValueError, match="channel must be 1..4"):
        scope.set_trigger(source="CH7")
    scope.set_trigger(source="EXT")
    assert sim.trig_source == "EXT"


# ---- a simulator that lets a misspelt command pass is worth nothing

@pytest.mark.parametrize("make", MAKES)
def test_the_simulator_knows_every_command_of_the_driver_and_answers_no_other(make):
    scope, sim, link = _open(make)
    scope.set_channel(1, enabled=True, probe=10, vdiv=0.5, offset=0.1, coupling="AC", bwlimit="20M")
    scope.set_timebase(1e-3, delay_s=1e-4)
    scope.set_memory_depth("10k")
    scope.set_trigger(source=1, slope="ALTERNATE", level=0.1, mode="SINGLE")
    for name in ("run", "stop", "single", "auto", "run"):
        getattr(scope, name)()
    scope.capture_with_settings()
    scope.capture(depth=100)
    scope.set_settings({":TIMebase:SCALe": "0.001", ":CHANnel2:SCALe": "1", ":TRIGger:EDGE:LEVel": "0"})
    assert sim.unknown == []
    with pytest.raises(ScopeTimeout):
        link.query(":CHANnel1:SCALLE?")
    link.write(":CHANnel1:SCALLE 1")
    assert sim.unknown == [":CHANnel1:SCALLE?", ":CHANnel1:SCALLE 1"]
    assert "depth" in inspect.signature(scope.capture).parameters


# ---- a service that is started later (K8)

@pytest.fixture
def beside(start_service, monkeypatch):  # noqa: F811
    """A scope that was opened directly, and `start()` for a service that has the same one."""
    sim = FakeSiglentHD(points=1000)
    links = []

    def direct(text, **_kw):
        links.append(FakeScpiTransport(sim.handle, resource_name=text))
        return links[-1]

    monkeypatch.setattr("metrideck.instruments.scpi_scopes.base.TcpSocketTransport.open", staticmethod(direct))
    scope = SiglentHD.open(ADDRESS, instrument_id="bench")
    yield scope, sim, links, lambda: start_service("siglent-sds800x-hd", sim.handle)
    scope.close()


def test_a_single_setting_goes_through_a_service_that_was_started_since(beside):
    scope, sim, links, start = beside
    scope.set_timebase(1e-3)
    assert links[0].commands[-1].startswith(":TIMebase:SCALe") and not links[0].closed
    start()
    scope.set_timebase(2e-3)
    assert links[0].closed and sim.timebase == 2e-3 and scope.transport.resource_name == "service://bench"


def test_a_service_that_does_not_answer_is_not_passed_by(beside, monkeypatch):
    scope, sim, _links, start = beside
    start()
    monkeypatch.setattr(launch, "fetch_status", lambda *_a, **_k: None)
    for _again in range(2):
        with pytest.raises(ServiceGone):
            scope.set_timebase(5e-3)
    assert sim.timebase != 5e-3


def test_the_link_that_works_is_kept_until_the_new_one_is_there(beside):
    scope, sim, links, start = beside
    service = start()
    real, seen = scope._reopen, []

    def once_refused():
        seen.append(links[0].closed)
        if len(seen) <= 2:
            raise ServiceGone("not now")
        return real()

    scope._reopen = once_refused
    with pytest.raises(ServiceGone):
        scope.set_timebase(5e-3)
    assert seen == [False, True]                    # first beside it, then alone: the scope may take only one
    service.stop()
    scope.set_timebase(5e-3)                        # and without a service it opens the scope again by itself
    assert sim.timebase == 5e-3 and len(links) == 2 and not links[1].closed


# ---- Live

def _questions(link) -> int:
    return sum("?" in c for c in link.commands)


@pytest.mark.parametrize("make", MAKES)
def test_a_live_frame_does_not_read_all_settings_again(make):
    scope, _sim, link = _open(make)
    first = scope.live_frame(depth=1000)
    link.commands.clear()
    cap, settings = scope.live_frame(depth=1000)
    live = _questions(link)
    link.commands.clear()
    scope.capture(depth=1000)
    assert live == _questions(link) and cap.fresh and settings == first[1] == scope.settings()


@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("turn, key, value", [
    (lambda sim: sim.ch_state[1].update(vdiv=2.0), ":CHANnel1:SCALe", 2.0),
    (lambda sim: sim.ch_state[1].update(offset=0.5), ":CHANnel1:OFFSet", 0.5),
    (lambda sim: setattr(sim, "timebase", 2e-3), ":TIMebase:SCALe", 2e-3),
])
def test_a_live_frame_that_shows_a_change_has_the_new_settings(make, turn, key, value):
    scope, sim, _link = _open(make)
    scope.live_frame(depth=1000)
    turn(sim)
    assert float(scope.live_frame(depth=1000)[1][key]) == value


@pytest.mark.parametrize("make", MAKES)
def test_what_a_live_frame_does_not_show_is_read_once_a_second_and_when_asked_for(make, monkeypatch):
    scope, sim, _link = _open(make)
    key = ":TRIGger:EDGE:LEVel"
    scope.live_frame(depth=1000)
    sim.trig_level = 0.7
    assert float(scope.live_frame(depth=1000)[1][key]) != 0.7
    assert float(scope.live_frame(depth=1000, reread=True)[1][key]) == 0.7
    sim.trig_level = 0.9
    now = base.time.monotonic()
    monkeypatch.setattr(base.time, "monotonic", lambda: now + 1.5)
    assert float(scope.live_frame(depth=1000)[1][key]) == 0.9


@pytest.mark.parametrize("make", MAKES)
def test_live_gives_a_scope_that_it_stops_time_for_a_new_record(make):
    scope, sim, _link = _open(make)
    for ch in sim.ch_state:
        sim.ch_state[ch]["on"] = ch == 1
    assert scope.live_pause_s(scope.live_frame(depth=1000)[0]) == 0.05
    sim.ch_state[2]["on"] = True
    assert 0.2 <= scope.live_pause_s(scope.live_frame(depth=1000)[0]) <= 0.45
