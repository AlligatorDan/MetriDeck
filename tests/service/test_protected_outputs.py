"""Supplies and loads through the service: the engine behind the wire, the thin client in front of it."""
from __future__ import annotations

import json
import os
import threading

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import (ControlDenied, ControlEnded, DsoError, SafeStateLatched, StaleDecision)
from metrideck.fake import FakeTransport
from metrideck.instruments.registry import HANTEK, InstrumentConfig
from metrideck.outputs import wire
from metrideck.outputs.client import OutputClient
from metrideck.outputs.records import OBLIGATIONS_FILE
from metrideck.outputs.sim import SimInstrument
from metrideck.service.client import RemoteScpiTransport

from .conftest import call, connect, hello_header, wait_until

ENDPOINT = "tcp://127.0.0.1:5025"


class Clock:
    """Virtual time for the engine: its settle times and late-command window pass at once."""

    def __init__(self) -> None:
        self.now = 1000.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        with self._lock:
            self.now += max(0.0, s)


class Rig:
    """A simulated supply (or load) behind a real service that switches it only through the engine."""

    def __init__(self, make_service, tmp_path, model: str = "siglent-spd3303x", sim: SimInstrument | None = None):
        self.model = model
        self.profile = REGISTRY.get(model).profile
        self.sim = sim or SimInstrument(self.profile)
        self.tmp_path = tmp_path
        self.make_service = make_service
        self.config = InstrumentConfig("psu1", model, address=ENDPOINT)
        self.start()

    def start(self):
        self.clock = Clock()
        self.service, self.endpoint = self.make_service(
            lambda _res, _ms: FakeTransport(), instruments=[HANTEK, self.config],
            open_fluke_link=lambda _config: self.sim.connect(),
            engine_options={"clock": self.clock, "sleep": self.clock.sleep})
        self.slot = self.service._slots["psu1"]
        return self

    def client(self, name: str = "script", **kw) -> OutputClient:
        return OutputClient.connect(self.endpoint, "psu1", name=name, **kw)

    def settled(self) -> None:
        wait_until(lambda: not self.service._conns, timeout=10)
        for thread in list(self.service._threads):
            if thread.name == "scope-service-conn":
                thread.join(10)

    def records(self) -> dict:
        path = self.tmp_path / OBLIGATIONS_FILE
        try:
            return json.loads(path.read_text("utf-8"))
        except (FileNotFoundError, PermissionError):
            return {"(being written)": None} if path.exists() else {}


@pytest.fixture
def rig(make_service, tmp_path):
    return Rig(make_service, tmp_path)


# ---- hello --------------------------------------------------------------------------------------------
def test_a_client_without_the_capability_is_refused(rig):
    s = connect(rig.endpoint)
    reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1"))
    assert not reply["ok"] and "protected_outputs/5" in reply["message"]
    s.close()


def test_the_old_scpi_client_cannot_reach_a_protected_supply(rig):
    with pytest.raises(DsoError, match="protected_outputs/5"):
        RemoteScpiTransport.connect(rig.endpoint, "psu1", name="old")


def test_hello_says_what_the_service_offers_and_who_this_session_is(rig):
    c = rig.client()
    try:
        assert "protected_outputs/5" in c.features
        assert c.session.startswith("script#") and c.service_incarnation and c.engine_incarnation
        assert c.auth.session == c.session and c.auth.epoch == c.view().epoch
    finally:
        c.close()


def test_the_client_refuses_a_service_without_the_capability(rig, monkeypatch):


    monkeypatch.setattr(wire, "CAPABILITY", "protected_outputs/0")     # what this service says it offers
    with pytest.raises(DsoError, match="protected_outputs/5"):
        OutputClient.connect(rig.endpoint, "psu1", name="new")


# ---- operations over the wire -------------------------------------------------------------------------
def test_apply_and_status_over_the_wire(rig):
    c = rig.client()
    try:
        result = c.apply("CH1", volts=3.3, amps=0.5, on=True)
        assert result.output.state == "on" and rig.sim.is_on("CH1")
        assert rig.sim.setting("CH1")[0] == pytest.approx(3.3)
        assert c.auth == result.auth
        status = c.status()
        assert status.output("CH1").state == "on" and status.output("CH1").v_set == pytest.approx(3.3)
        c.apply("CH1", on=False)
        assert not rig.sim.is_on("CH1")
    finally:
        c.close()


def test_limits_are_refused_as_value_errors(rig):
    c = rig.client()
    try:
        with pytest.raises(ValueError, match="exceeds the profile limit"):
            c.apply("CH1", volts=99.0)
    finally:
        c.close()


def test_a_second_program_cannot_change_what_the_first_controls(rig):
    a, b = rig.client("A"), rig.client("B")
    try:
        a.apply("CH1", on=True)
        b.status()
        with pytest.raises(ControlDenied, match="controlled by A"):
            b.apply("CH2", volts=1.0)
    finally:
        a.close()
        b.close()


def test_safe_state_latches_until_rearmed_by_revision(rig):
    a, b = rig.client("A"), rig.client("B")
    try:
        a.apply("CH1", on=True)
        stop = b.safe_state()
        assert {r.channel: r.outcome for r in stop.results}["CH1"] == "confirmed" and not rig.sim.is_on("CH1")
        b.status()
        with pytest.raises(SafeStateLatched) as info:
            b.apply("CH1", on=True)
        assert info.value.revision == stop.revision
        with pytest.raises(StaleDecision):
            b.rearm(stop.revision + 1)
        b.rearm(stop.revision)
        b.acknowledge_off("CH3")
        b.apply("CH1", on=True)
        assert rig.sim.is_on("CH1")
        with pytest.raises(ControlEnded):
            a.apply("CH1", on=True)           # the Safe State ended A's control for good
    finally:
        a.close()
        b.close()


def test_safe_state_goes_through_while_a_long_request_holds_the_main_connection(rig):
    c = rig.client()
    try:
        c.apply("CH1", on=True)
        entered, leave = threading.Event(), threading.Event()

        def stall(cmd, _conn):
            if cmd.startswith("MEASure"):
                entered.set()
                leave.wait(10)
        rig.sim.hook = stall
        worker = threading.Thread(target=c.status)
        worker.start()
        assert entered.wait(5)
        done: list = []
        stopper = threading.Thread(target=lambda: done.append(c.safe_state()))
        stopper.start()
        wait_until(lambda: rig.slot.engine.view().pending_stops == 1, timeout=5)
        rig.sim.hook = None
        leave.set()
        stopper.join(10)
        worker.join(10)
        assert done and not rig.sim.is_on("CH1")
    finally:
        rig.sim.hook = None
        c.close()


def test_a_repeated_operation_id_is_answered_from_the_first_result(rig):
    c = rig.client()
    try:
        first = c.apply("CH1", volts=2.0, op_id="op-1")
        again = c.apply("CH1", volts=2.0, op_id="op-1")
        assert again.duplicate and not first.duplicate
        assert sum(1 for e in rig.sim.trace if e.kind == "recv" and e.detail == "CH1:VOLTage 2.0000") == 1
    finally:
        c.close()


def test_override_switches_off_what_the_other_answers_for(rig):
    a, b = rig.client("A"), rig.client("B")
    try:
        a.apply("CH1", on=True)
        view = b.status()
        result = b.override(expected_controller=view.controller, expected_epoch=view.epoch)
        assert result.granted and not rig.sim.is_on("CH1") and result.auth.session == b.session
        b.apply("CH2", volts=1.0)
    finally:
        a.close()
        b.close()


def test_preserved_block_over_the_wire(rig):
    c = rig.client()
    try:
        c.apply("CH1", volts=5.0, amps=1.0, on=True)
        handle = c.begin_preserve()
        c.apply("CH1", volts=2.0)
        report = c.finish_preserve(handle, normal=True)
        assert not report.errors
        assert rig.sim.setting("CH1")[0] == pytest.approx(5.0) and rig.sim.is_on("CH1")
    finally:
        c.close()


def test_load_apply_over_the_wire(make_service, tmp_path):
    rig = Rig(make_service, tmp_path, model="siglent-sdl1020x")
    c = rig.client()
    try:
        result = c.apply_load(mode="CC", level=0.5, on=True)
        assert result.output.state == "on" and rig.sim.load_mode == "CC"
    finally:
        c.close()


# ---- raw SCPI -----------------------------------------------------------------------------------------
def test_only_the_profile_own_queries_go_through(rig):
    c = rig.client()
    try:
        assert c.query("*IDN?").startswith("Siglent")
        assert float(c.query("CH1:VOLTage?")) == pytest.approx(5.0)
        for refused in ("OUTPut CH1,ON", "CH1:VOLTage 3", "*IDN?;OUTPut CH1,ON", "SYSTem:ERRor?"):
            with pytest.raises(DsoError, match="not one of"):
                c.query(refused)
    finally:
        c.close()


@pytest.mark.parametrize("op", ["scpi_write", "scpi_query_binary", "scpi_take_control", "scpi_safe_state",
                                "scpi_switch_off_own", "scpi_release_control", "scpi_on_release"])
def test_old_switching_ops_are_refused_on_a_protected_slot(rig, op):
    c = rig.client()
    try:
        with pytest.raises(DsoError, match="protected|unknown op"):     # refused, or gone altogether
            c._remote._request({"op": op, "cmd": "OUTPut CH1,ON"})
        assert not rig.sim.is_on("CH1")
    finally:
        c.close()


# ---- ends -------------------------------------------------------------------------------------------------
def test_a_dropped_connection_switches_off_what_it_answers_for(rig):
    c = rig.client()
    c.apply("CH1", on=True)
    c.abort()
    rig.settled()
    assert not rig.sim.is_on("CH1")


def test_a_dropped_connection_that_opted_out_leaves_them_on(rig):
    c = rig.client(keep_outputs_on=True)
    c.apply("CH1", on=True)
    c.abort()
    rig.settled()
    assert rig.sim.is_on("CH1")


def test_a_clean_close_leaves_them_on(rig):
    c = rig.client()
    c.apply("CH1", on=True)
    assert c.close(clean=True) == []
    rig.settled()
    assert rig.sim.is_on("CH1")
    other = rig.client("B")
    try:
        other.status()
        other.apply("CH2", volts=1.0)           # nobody answers for CH1 any more: control is free
    finally:
        other.close()


def test_an_unclean_close_switches_them_off_and_says_so(rig):
    c = rig.client()
    c.apply("CH1", on=True)
    results = c.close(clean=False)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]
    assert not rig.sim.is_on("CH1")


# ---- the records a restarted service finds ----------------------------------------------------------------
def test_the_record_is_on_disk_while_an_output_is_answered_for(rig):
    c = rig.client()
    try:
        c.apply("CH1", on=True)
        (entry,) = rig.records().values()
        assert entry["model"] == "siglent-spd3303x" and entry["identity"].startswith("Siglent")
        assert [r["channel"] for r in entry["records"]] == ["CH1"]
        c.apply("CH1", on=False)
        wait_until(lambda: rig.records() == {}, timeout=5)
    finally:
        c.close()


def test_a_restarted_service_switches_off_what_was_left_answered_for(rig):
    c = rig.client(keep_outputs_on=False)
    c.apply("CH1", on=True)
    # the service dies without cleaning up: its records stay
    rig.slot.engine._on_state = None
    rig.service._slots["psu1"].engine.close()
    c.abort()
    assert rig.sim.is_on("CH1") and rig.records()
    rig.service.stop()
    rig.start()
    wait_until(lambda: not rig.sim.is_on("CH1"), timeout=5)
    wait_until(lambda: rig.records() == {}, timeout=5)
    d = rig.client()
    try:
        d.status()
        d.apply("CH2", volts=1.0)
    finally:
        d.close()


def test_a_restarted_service_does_not_touch_another_unit_at_the_same_address(make_service, tmp_path):
    rig = Rig(make_service, tmp_path)
    c = rig.client()
    c.apply("CH1", on=True)
    rig.slot.engine._on_state = None
    rig.slot.engine.close()
    c.abort()
    rig.service.stop()
    rig.sim.replace_unit(serial="OTHER-002")
    rig.sim.press("CH1", True)
    rig.start()
    d = rig.client()
    try:
        status = d.status()
        assert status.blocked and rig.sim.is_on("CH1")
        with pytest.raises(ControlDenied):
            d.apply("CH2", volts=1.0)
    finally:
        d.close()


def test_stopping_the_service_switches_off_what_connected_programs_answer_for(rig):
    c = rig.client()
    keep = rig.client("keeper", keep_outputs_on=True)
    c.apply("CH1", on=True)
    c.close(clean=True)                     # left on on purpose: stays on
    c = rig.client()
    keep.status()                           # look again: the first program's end changed things
    keep.apply("CH2", on=True)
    keep.close(clean=False)                 # opted out: stays on
    c.status()
    c.apply("CH1", volts=4.0)
    c.apply("CH3", on=True)
    rig.service.stop()
    assert not rig.sim.is_on("CH3")         # it was this program's, and the program was cut off
    assert rig.sim.is_on("CH1") and rig.sim.is_on("CH2")
    (entry,) = rig.records().values()       # CH3 cannot say it is off: somebody has to
    assert [r["channel"] for r in entry["records"]] == ["CH3"]
    rig.start()
    d = rig.client()
    try:
        # the restarted service sends CH3 OFF again, and still needs a person's word for it
        wait_until(lambda: sum(e.kind == "recv" and e.detail == "OUTPut CH3,OFF" for e in rig.sim.trace) >= 2,
                   timeout=5)
        assert d.view().blocked
        with pytest.raises(ControlDenied):
            d.status()
            d.apply("CH1", volts=1.0)
        d.acknowledge_off("CH3")
        wait_until(lambda: rig.records() == {}, timeout=5)
        d.status()
        d.apply("CH1", volts=1.0)
    finally:
        d.close()


def test_an_urgent_connection_only_for_a_session_of_the_same_program(rig):
    c = rig.client()
    try:
        s = connect(rig.endpoint)
        reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1", protected_outputs=wire.PROTECTED_VERSION,
                                        pid=4321, urgent_for=c.session))
        assert not reply["ok"] and "no open session" in reply["message"]
        s.close()
    finally:
        c.close()


def test_a_removed_supply_serves_its_sessions_until_they_end(make_service, tmp_path):
    configs = [HANTEK, InstrumentConfig("psu1", "siglent-spd3303x", address=ENDPOINT)]
    sim = SimInstrument(REGISTRY.get("siglent-spd3303x").profile)
    service, ep = make_service(lambda _r, _m: FakeTransport(), instruments=list(configs),
                               load_registry=lambda: list(configs), open_fluke_link=lambda _c: sim.connect())
    c = OutputClient.connect(ep, "psu1", name="script")
    c.apply("CH1", on=True)
    slot = service._slots["psu1"]
    del configs[1]
    service.reload_instruments()
    assert slot.retiring and slot.engine is not None
    c.apply("CH1", volts=2.0)               # still served
    with pytest.raises(DsoError, match="no instrument named"):
        OutputClient.connect(ep, "psu1", name="late")
    c.close(clean=False)
    wait_until(lambda: "psu1" not in service._slots, timeout=10)
    assert not sim.is_on("CH1")


def test_a_restarted_service_keeps_the_safe_state_latch(make_service, tmp_path):
    rig = Rig(make_service, tmp_path, model="siglent-sdl1020x")
    c = rig.client()
    stop = c.safe_state()
    c.close()
    (entry,) = rig.records().values()
    assert entry["latch"]["revision"] == stop.revision and not entry["latch"]["pending"]
    rig.service.stop()
    rig.start()
    d = rig.client()
    try:
        with pytest.raises(SafeStateLatched):
            d.apply_load(on=True)
        assert not rig.sim.is_on(LOAD_INPUT)
        d.rearm(d.status().stop_revision)
        (entry,) = rig.records().values()       # enabled again; its revision is kept, never to be used again
        assert entry["latch"] == {"revision": stop.revision, "pending": False, "latched": False}
        assert not entry["records"]
        d.apply_load(on=True)
        assert rig.sim.is_on(LOAD_INPUT)
    finally:
        d.close()


def test_an_urgent_connection_needs_the_key_its_session_was_given(rig):
    c = rig.client()
    try:
        s = connect(rig.endpoint)
        reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1", protected_outputs=wire.PROTECTED_VERSION,
                                        pid=os.getpid(), urgent_for=c.session, urgent_key="guessed"))
        assert not reply["ok"] and "no open session" in reply["message"]
        s.close()
    finally:
        c.close()


def test_the_urgent_connection_does_a_safe_state_and_nothing_else(rig):
    c = rig.client()
    try:
        with pytest.raises(DsoError, match="Safe State only"):
            c._call("out_apply", urgent=True, channel="CH1", on=True, epoch="now")
        assert not rig.sim.is_on("CH1")
        c._call("out_view", urgent=True)
    finally:
        c.close()


def test_safe_state_goes_through_after_the_urgent_connection_was_lost(rig):
    c = rig.client()
    try:
        c.apply("CH1", on=True)
        c._urgent.abort()                       # only the urgent connection is cut
        stop = c.safe_state()
        assert {r.channel: r.outcome for r in stop.results}["CH1"] == "confirmed" and not rig.sim.is_on("CH1")
        assert not c.lost
    finally:
        c.close()


def test_a_call_that_waited_behind_another_is_stale_if_somebody_switched_off_meanwhile(rig):
    a, b = rig.client("A"), rig.client("B")
    try:
        a.apply("CH2", on=True)                 # A controls it
        out: list = []
        with a._normal:                         # another request of A's is on the main connection
            t = threading.Thread(target=lambda: out.append(_catch(lambda: a.apply("CH1", on=True, auth="now"))))
            t.start()
            threading.Event().wait(0.2)         # A's ON is decided and waiting
            b.apply("CH2", on=False)            # meanwhile, B switches off
        t.join(10)
        assert isinstance(out[0], (StaleDecision, ControlEnded)) and not rig.sim.is_on("CH1")
    finally:
        a.close()
        b.close()


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


def test_stopping_the_service_switches_off_even_while_a_request_is_on_the_instrument(rig):
    c = rig.client()
    c.apply("CH1", on=True)
    stall = threading.Event()

    def slow(cmd, _conn):
        if cmd.startswith("MEASure") and rig.sim.hook is slow:
            rig.sim.hook = None
            stall.set()
            threading.Event().wait(3.0)         # longer than the service waits for a connection's thread
    rig.sim.hook = slow
    worker = threading.Thread(target=lambda: _catch(c.status), daemon=True)
    worker.start()
    assert stall.wait(5)
    rig.service.stop()
    assert not rig.sim.is_on("CH1")
    worker.join(10)


# ---- second review (Astra, 2026-12-20), group 2 -------------------------------------------------------------
def test_a_call_held_behind_its_own_connection_is_stale_if_somebody_switched_off_meanwhile(rig):
    """C9: the age of a decision "now" covers every wait before it reaches the service, the socket's too."""
    a, b = rig.client("A"), rig.client("B")
    try:
        out: list = []
        with a._remote._lock:                   # the connection itself is busy: the request waits for it
            t = threading.Thread(target=lambda: out.append(_catch(lambda: a.apply("CH1", on=True, auth="now"))))
            t.start()
            wait_until(lambda: a._remote._in_flight, timeout=5)
            b.apply("CH1", on=False)            # meanwhile, B switches off
            threading.Event().wait(0.05)
        t.join(10)
        assert isinstance(out[0], StaleDecision) and not rig.sim.is_on("CH1")
    finally:
        a.close()
        b.close()


def test_a_client_of_the_first_protected_contract_is_refused(rig):
    """H19: the contract changed with the fixes; a client from before them is not let in."""
    s = connect(rig.endpoint)
    try:
        reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1", protected_outputs=1))
        assert not reply["ok"] and "protected_outputs/5" in reply["message"]
    finally:
        s.close()


def _raw_session(rig):
    s = connect(rig.endpoint)
    reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1", protected_outputs=wire.PROTECTED_VERSION))
    assert reply["ok"], reply
    return s, reply


@pytest.mark.parametrize("op, fields, why", [
    ("out_apply", {"channel": "CH1", "on": True, "epoch": "now", "expires_in": 5.0}, "decided_ago"),  # "now", no age
    ("out_rearm", {"revision": 1, "expires_in": 5.0}, "expected_incarnation"),      # without its engine
    ("out_override", {"expected_controller": "x#1", "expected_epoch": 0}, "expected_incarnation"),
    ("out_acknowledge_off", {"channel": "CH3"}, "generation"),                      # without the OFF it is about
    ("out_acknowledge_off", {"channel": "CH3", "generation": 1}, "expected_incarnation"),    # ... its engine
])
def test_a_request_without_what_it_was_decided_on_is_refused(rig, op, fields, why):
    s, _hello = _raw_session(rig)
    try:
        reply, _ = call(s, {"op": op, **fields})
        assert not reply["ok"] and why in reply["message"], reply
        assert not rig.sim.is_on("CH1")
    finally:
        s.close()


# ---- every request is bounded (review 2, H17) ----------------------------------------------------------
def test_an_urgent_request_the_service_does_not_answer_gives_up_at_its_deadline(rig):
    from metrideck.outputs.driver import SupplyDriver

    a = rig.client("A")
    drv = SupplyDriver(rig.profile, a)
    old = rig.service._ops["out_safe_state"]
    inside, gate = threading.Event(), threading.Event()

    def slow(*args):
        inside.set()
        gate.wait(10)
        return old(*args)
    rig.service._ops["out_safe_state"] = slow
    try:
        a.deadline_s = 0.5
        result: list = []
        t = threading.Thread(target=lambda: result.append(_caught(drv.urgent_off)), daemon=True)
        t.start()
        assert inside.wait(5)
        t.join(3)
        assert not t.is_alive(), "the urgent request waited past its deadline"
        assert isinstance(result[0], DsoError) and "0.5 s" in str(result[0])
    finally:
        gate.set()
        rig.service._ops["out_safe_state"] = old
        drv.close()


def test_a_request_that_cannot_get_the_connection_gives_up_without_sending_it(rig):
    a = rig.client("A")
    try:
        a.deadline_s = 0.3
        with a._normal:
            result: list = []
            t = threading.Thread(target=lambda: result.append(_caught(lambda: a.apply("CH1", on=True))),
                                 daemon=True)
            t.start()
            t.join(3)
            assert not t.is_alive()
        assert isinstance(result[0], DsoError) and "not sent" in str(result[0])
        assert not rig.sim.is_on("CH1")
    finally:
        a.close()


def test_a_safe_state_is_reported_without_waiting_for_the_main_connection(rig):
    from metrideck.outputs.driver import SupplyDriver

    a = rig.client("A")
    drv = SupplyDriver(rig.profile, a)
    try:
        drv.set_output("CH1", True)
        with a._normal:                         # a long request of this program on the main connection
            result: list = []
            t = threading.Thread(target=lambda: result.append(_caught(drv.safe_state)), daemon=True)
            t.start()
            t.join(5)
            assert not t.is_alive(), "the Safe State waited for the main connection before it reported"
        assert not rig.sim.is_on("CH1") and drv.last_view.latched
    finally:
        drv.close()


def _caught(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


# ---- review 2, group 4: ids, OFF before everything else, strict answers, retirement ------------------------
def test_two_safe_states_whose_ids_differ_only_after_64_characters_are_both_done(rig):
    c = rig.client()
    try:
        first = c.safe_state(request_id="x" * 64 + "1")
        c.acknowledge_off("CH3")
        c.rearm(first.revision)
        c.apply("CH1", on=True)
        second = c.safe_state(request_id="x" * 64 + "2")
        assert not second.duplicate and second.revision == first.revision + 1
        assert not rig.sim.is_on("CH1") and c.view().latched
    finally:
        c.close()


def test_an_on_with_an_id_the_service_cannot_keep_whole_is_refused(rig):
    c = rig.client()
    try:
        with pytest.raises(ValueError, match="op_id"):
            c.apply("CH1", on=True, op_id="y" * 65)
        assert not rig.sim.is_on("CH1")
    finally:
        c.close()


@pytest.mark.parametrize("fields", [{"volts": "bad"}, {"amps": [1]}, {"epoch": "now", "volts": 1.0,
                                                                         "decided_ago": None},
                                    {"volts": 10 ** 400}, {"epoch": []}, {"volts": 1.0, "epoch": [1]}])
def test_an_off_goes_out_whatever_else_the_request_says(rig, fields):
    c = rig.client()
    try:
        c.apply("CH1", on=True)
        reply = c._remote._request({"op": "out_apply", "channel": "CH1", "on": False, **fields}, waits=True)
    except DsoError as exc:
        reply = exc
    finally:
        assert not rig.sim.is_on("CH1")
        c.close()
    assert isinstance(reply, DsoError) and "it was switched off" in str(reply)


def test_a_load_input_goes_off_whatever_its_mode_field_says(make_service, tmp_path):
    rig = Rig(make_service, tmp_path, model="siglent-sdl1020x")
    c = rig.client()
    try:
        c.apply_load(mode="CC", level=0.1, on=True)
        with pytest.raises((ValueError, DsoError), match="it was switched off"):
            c._call("out_apply_load", mode=7, on=False)
        assert not rig.sim.is_on(LOAD_INPUT)
    finally:
        c.close()


def test_a_slot_whose_engine_was_slow_to_stop_is_removed_once_it_has(make_service, tmp_path, monkeypatch):
    configs = [HANTEK, InstrumentConfig("psu1", "siglent-spd3303x", address=ENDPOINT)]
    sim = SimInstrument(REGISTRY.get("siglent-spd3303x").profile)
    service, ep = make_service(lambda _r, _m: FakeTransport(), instruments=list(configs),
                               load_registry=lambda: list(configs), open_fluke_link=lambda _c: sim.connect())
    slot = service._slots["psu1"]
    engine = slot.engine
    real, refusals = engine.close, [8]

    def slow_close(timeout: float = 10.0) -> bool:
        if refusals[0]:
            refusals[0] -= 1
            return False
        return real(timeout)
    monkeypatch.setattr(engine, "close", slow_close)
    del configs[1]
    service.reload_instruments()
    wait_until(lambda: "psu1" not in service._slots, timeout=10)
    assert refusals[0] == 0


# ---- review 3, batch B: decisions in transit, answers out of order, sessions that end -----------------------
def test_a_decision_held_up_on_its_way_out_is_stale_if_somebody_switched_off_meanwhile(rig, monkeypatch):
    import metrideck.service.client as transport

    a, b = rig.client("A"), rig.client("B")
    real = transport.send_msg
    inside, gate = threading.Event(), threading.Event()

    def held(sock, header, payload=b""):
        if header.get("op") == "out_apply" and header.get("on") is True:
            inside.set()
            gate.wait(5)
        return real(sock, header, payload)
    monkeypatch.setattr(transport, "send_msg", held)
    try:
        result: list = []
        t = threading.Thread(target=lambda: result.append(_caught(lambda: a.apply("CH1", on=True, auth="now"))),
                             daemon=True)
        t.start()
        assert inside.wait(5)
        b.apply("CH1", on=False)
        threading.Event().wait(0.05)
        gate.set()
        t.join(5)
        assert isinstance(result[0], StaleDecision), result
        assert not rig.sim.is_on("CH1")
    finally:
        gate.set()
        a.close()
        b.close()


def test_a_late_safe_state_answer_does_not_replace_a_newer_view(rig):
    from metrideck.outputs.driver import SupplyDriver

    a = rig.client("A")
    d = SupplyDriver(rig.profile, a)
    try:
        d.set_output("CH1", True)
        inside, gate = threading.Event(), threading.Event()
        real = rig.service._ops["out_safe_state"]

        def held(*args):
            reply = real(*args)
            inside.set()
            gate.wait(5)
            return reply
        rig.service._ops["out_safe_state"] = held
        t = threading.Thread(target=lambda: _caught(d.safe_state), daemon=True)
        t.start()
        assert inside.wait(5)
        v = d.view()
        d.acknowledge_off("CH3")
        d.rearm(v.stop_revision, incarnation=v.incarnation)
        d.set_output("CH1", True)
        gate.set()
        t.join(5)
        assert rig.sim.is_on("CH1") and d.output_state("CH1").on is True
    finally:
        rig.service._ops["out_safe_state"] = real
        d.close()


def test_a_safe_state_goes_out_after_the_session_was_lost_to_a_deadline(rig):
    a = rig.client("A", deadline_s=0.2, keep_outputs_on=True)
    try:
        a.apply("CH1", on=True)
        real, gate = rig.service._ops["out_status"], threading.Event()

        def held(*args):
            gate.wait(5)
            return real(*args)
        rig.service._ops["out_status"] = held
        assert isinstance(_caught(a.status), DsoError)
        gate.set()
        wait_until(lambda: a.session not in rig.slot.engine._sessions, timeout=5)
        stop = a.safe_state()
        assert not stop.failed and not rig.sim.is_on("CH1") and rig.slot.engine.view().latched
    finally:
        gate.set()
        rig.service._ops["out_status"] = real
        a.abort()


def test_a_change_whose_program_stopped_waiting_does_not_go_out(rig):
    a, b = rig.client("A", deadline_s=0.2), rig.client("B")
    inside, gate = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        if cmd == "SYSTem:STATus?":
            rig.sim.hook = None
            inside.set()
            gate.wait(5)
    rig.sim.hook = hold
    try:
        t = threading.Thread(target=lambda: _caught(b.status), daemon=True)
        t.start()
        assert inside.wait(5)
        assert isinstance(_caught(lambda: a.apply("CH1", on=True)), DsoError)
        gate.set()
        t.join(5)
        b.status()   # queued after A's change: once it is answered, A's change has been dealt with
        assert rig.sim.on_history("CH1") == []
    finally:
        gate.set()
        a.abort()
        b.close()


def test_closing_is_bounded_by_the_deadline(rig):
    a = rig.client("A", deadline_s=0.2)
    real, inside, gate = rig.service._ops["bye"], threading.Event(), threading.Event()

    def held(*args):
        inside.set()
        gate.wait(5)
        return real(*args)
    rig.service._ops["bye"] = held
    try:
        t = threading.Thread(target=lambda: _caught(a.close), daemon=True)
        t.start()
        assert inside.wait(5)
        t.join(1.5)
        assert not t.is_alive(), "closing waited past the deadline"
    finally:
        gate.set()
        rig.service._ops["bye"] = real


def test_a_confirmation_by_default_is_about_this_programs_own_last_off(rig):
    a = rig.client("A")
    try:
        a.apply("CH3", on=False)
        a.acknowledge_off("CH3")
        assert not a.view().output("CH3").needs_off
    finally:
        a.close()


# ---- review 4, batch 2: the third contract, deadlines that count the way there, views in order -------------
def test_a_client_of_the_second_protected_contract_is_refused(rig):
    """C10: decisions without their time and deadline are not taken from a client that does not send them."""
    s = connect(rig.endpoint)
    try:
        reply, _ = call(s, hello_header(rig.endpoint, protocol=2, instrument="psu1", protected_outputs=2))
        assert not reply["ok"] and "protected_outputs/5" in reply["message"]
    finally:
        s.close()


@pytest.mark.parametrize("fields, why", [
    ({"epoch": "now", "decided_ago": 0.0, "expires_in": 5.0}, "decided_at"),     # "now" without when
    ({"epoch": "now", "decided_ago": 0.0, "decided_at": 1.0}, "expires_in"),     # without its deadline
    ({"epoch": 0, "expires_in": "soon"}, "expires_in"),
])
def test_a_change_without_its_time_or_deadline_is_refused(rig, fields, why):
    s, _hello = _raw_session(rig)
    try:
        reply, _ = call(s, {"op": "out_apply", "channel": "CH1", "on": True, **fields})
        assert not reply["ok"] and why in reply["message"], reply
        assert rig.sim.on_history("CH1") == []
    finally:
        s.close()


def _expired() -> dict:
    """A request's whole time, already over when it arrives."""
    import time

    now = time.perf_counter()
    return {"decided_at": now - 2.0, "deadline_at": now - 1.0, "expires_in": -1.0}


def test_an_expired_change_is_refused_before_anything_is_done(rig):
    c = rig.client("A", keep_outputs_on=True)
    try:
        reply = _caught(lambda: c._remote._request({"op": "out_apply", "channel": "CH1", "on": True,
                                                    "epoch": c.auth.epoch, **_expired()}, waits=True))
        assert isinstance(reply, DsoError) and "time" in str(reply), reply
        assert rig.sim.on_history("CH1") == []
    finally:
        c.close()


@pytest.mark.parametrize("fields", [{"expires_in": 10 ** 400}, {"deadline_at": 10 ** 400},
                                    {"expires_in": -1.0}, {"decided_at": 10 ** 400, "epoch": "now",
                                                           "decided_ago": 0.0}])
def test_an_off_goes_out_whatever_its_time_fields_say(rig, fields):
    c = rig.client()
    try:
        c.apply("CH1", on=True)
        _caught(lambda: c._remote._request({"op": "out_apply", "channel": "CH1", "on": False, **fields},
                                           waits=True))
        wait_until(lambda: not rig.sim.is_on("CH1"))   # one whose time has passed is sent, not waited for
    finally:
        c.close()


def test_an_on_held_up_before_it_arrived_is_not_done_after_its_program_gave_up(rig, monkeypatch):
    """C6: the time on the way to the service counts against the deadline, not only the time after."""
    import metrideck.service.server as server

    a = rig.client("A", deadline_s=0.3, keep_outputs_on=True)
    real = server.recv_msg
    inside, gate = threading.Event(), threading.Event()

    def held(*args, **kw):
        reply = real(*args, **kw)
        if reply[0].get("op") == "out_apply" and not inside.is_set():
            inside.set()
            gate.wait(5)
        return reply
    monkeypatch.setattr(server, "recv_msg", held)
    try:
        a.view()
        result: list = []
        t = threading.Thread(target=lambda: result.append(_caught(lambda: a.apply("CH1", on=True, auth="now"))),
                             daemon=True)
        t.start()
        assert inside.wait(5)
        t.join(5)
        assert isinstance(result[0], DsoError)
        threading.Event().wait(0.35)
        gate.set()
        wait_until(lambda: a.session not in rig.slot.engine._sessions, timeout=5)
        assert rig.sim.on_history("CH1") == []
    finally:
        gate.set()
        a.abort()


def test_an_expired_rearm_or_confirmation_is_refused(rig):
    c = rig.client("A")
    try:
        c.apply("CH3", on=False)
        stop = c.safe_state()
        v = c.view()
        for op, fields in (("out_rearm", {"revision": stop.revision}),
                           ("out_acknowledge_off", {"channel": "CH3",
                                                    "generation": v.output("CH3").off_generation})):
            reply = _caught(lambda: c._remote._request({"op": op, "expected_incarnation": v.incarnation,
                                                        **_expired(), **fields}, waits=True))
            assert isinstance(reply, DsoError) and "time" in str(reply), (op, reply)
        v = c.view()
        assert v.latched and v.output("CH3").needs_off
    finally:
        c.close()


def test_a_change_result_and_a_late_safe_state_answer_stay_in_order(rig):
    """C4: what a change says comes with the view it was taken in, so an older answer does not replace it."""
    from metrideck.outputs.driver import SupplyDriver

    a, b = rig.client("A"), rig.client("B")
    d = SupplyDriver(rig.profile, a)
    real = rig.service._ops["out_safe_state"]
    inside, gate = threading.Event(), threading.Event()

    def held(*args):
        reply = real(*args)
        inside.set()
        gate.wait(5)
        return reply
    rig.service._ops["out_safe_state"] = held
    try:
        t = threading.Thread(target=lambda: _caught(a.safe_state), daemon=True)
        t.start()
        assert inside.wait(5)
        v = b.view()
        b.acknowledge_off("CH3")
        b.rearm(v.stop_revision, incarnation=v.incarnation)
        a.apply("CH1", on=True, auth="now", renew=True)
        gate.set()
        t.join(5)
        assert rig.sim.is_on("CH1")
        assert d.output_state("CH1").on is True and a.last_view.output("CH1").state == "on"
    finally:
        gate.set()
        rig.service._ops["out_safe_state"] = real
        d.close()
        b.close()


def test_a_repeated_request_does_not_bring_back_what_it_once_said(rig):
    from metrideck.outputs.driver import SupplyDriver

    a = rig.client("A")
    d = SupplyDriver(rig.profile, a)
    try:
        a.apply("CH1", on=False, op_id="previous")
        d.set_output("CH1", True)
        d.status()
        assert a.apply("CH1", on=False, op_id="previous").duplicate
        assert rig.sim.is_on("CH1")
        assert d.output_state("CH1").on is True and a.last_view.output("CH1").state == "on"
    finally:
        d.close()


def test_a_generation_without_the_engine_it_was_seen_on_is_refused(rig):
    """C7: an OFF's number holds only on the engine it was seen on: never filled in with another's."""
    a = rig.client("A")
    try:
        a.apply("CH3", on=False)
        gen = a.last_view.output("CH3").off_generation
        with pytest.raises(ValueError, match="incarnation"):
            a.acknowledge_off("CH3", generation=gen)
        assert a.view().output("CH3").needs_off
        a.acknowledge_off("CH3", generation=gen, incarnation=a.last_view.incarnation)
        assert not a.view().output("CH3").needs_off
    finally:
        a.close()


def test_a_safe_state_asked_for_again_on_the_urgent_connection_after_the_session_ended_is_answered(rig):
    """H2, through the service."""
    a, b = rig.client("A"), rig.client("B")
    try:
        first = a.safe_state(request_id="same")
        a._remote.abort()
        wait_until(lambda: a.session not in rig.slot.engine._sessions, timeout=5)
        v = b.view()
        b.acknowledge_off("CH3")
        b.rearm(first.revision, incarnation=v.incarnation)
        b.apply("CH1", on=True, auth="now")
        again = a.safe_state(request_id="same")
        assert again.duplicate and again.revision == first.revision
        assert rig.sim.is_on("CH1")
    finally:
        a.abort()
        b.close()


def test_closing_keeps_to_a_short_deadline(rig):
    """M3: no fixed poll interval on top of the deadline."""
    import time

    a = rig.client("A", deadline_s=0.05)
    real, gate = rig.service._ops["bye"], threading.Event()

    def held(*args):
        gate.wait(3)
        return real(*args)
    rig.service._ops["bye"] = held
    try:
        started = time.perf_counter()
        _caught(a.close)
        assert time.perf_counter() - started < 0.2
    finally:
        gate.set()
        rig.service._ops["bye"] = real


# ---- an OFF that could not be delivered ---------------------------------------------------------------
class _Cable:
    """Whether the instrument can be reached."""

    def __init__(self, rig, monkeypatch) -> None:
        from metrideck.outputs import engine as engine_module

        monkeypatch.setattr(engine_module, "_RETRY_S", (0.02,))
        self.plugged = True
        self.engine, rig.sim.hook = rig.slot.engine, self._hook
        real = self.engine.link._open_transport

        def connect():
            if not self.plugged:
                raise DsoError("no route to it")
            return real()
        self.engine.link._open_transport = connect

    def _hook(self, _cmd, conn) -> None:
        if not self.plugged:
            conn.lost = True
            raise DsoError("the cable")


def test_a_service_nobody_uses_stays_until_an_off_has_reached_the_instrument(rig, monkeypatch):
    cable, rig.service._idle_s = _Cable(rig, monkeypatch), 0.1
    a = rig.client("A")
    a.apply("CH1", on=True, auth="now")
    cable.plugged = False
    a.abort()
    assert not rig.service._stopped.wait(0.6)
    assert rig.sim.is_on("CH1") and rig.slot.engine.has_undelivered()
    cable.plugged = True
    assert rig.service._stopped.wait(10)
    assert not rig.sim.is_on("CH1") and rig.records().get("instruments", {}) in ({}, None)


def test_but_not_for_one_it_does_not_try_any_more(rig, monkeypatch):
    """Another unit answers at that address: the OFF is not for that one."""
    cable, rig.service._idle_s = _Cable(rig, monkeypatch), 0.1
    a = rig.client("A")
    a.apply("CH1", on=True, auth="now")
    cable.plugged = False
    a.abort()
    assert not rig.service._stopped.wait(0.3)
    rig.sim.serial = "SIM-777"
    cable.plugged = True
    assert rig.service._stopped.wait(10)
    assert rig.sim.is_on("CH1")
