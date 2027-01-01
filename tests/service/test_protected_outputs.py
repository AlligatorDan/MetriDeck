"""Supplies and loads through the service: the engine behind the wire, the thin client in front of it. How decisions
and answers that are under way are dealt with is in `test_output_timing.py`."""
from __future__ import annotations

import logging
import os
import threading
import time

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ControlDenied, ControlEnded, DsoError, Interrupted, SafeStateLatched, StaleDecision
from metrideck.outputs import client as client_module
from metrideck.outputs import engine as engine_module
from metrideck.outputs import wire
from metrideck.outputs.client import OutputClient
from metrideck.outputs.driver import SupplyDriver
from metrideck.outputs.records import OBLIGATIONS_FILE
from metrideck.outputs.wire import apply_from
from metrideck.service.client import RemoteScpiTransport

from outputs.rig import OFF1, caught, in_thread
from .conftest import connect, wait_until
from .supply_rig import CONTRACT, Cable, expired, in_time, refused, request


# ---- who is let in -------------------------------------------------------------------------------------
@pytest.mark.parametrize("version", [None, 1, 2, wire.PROTECTED_VERSION - 1])
def test_a_client_of_another_contract_is_refused(supply, version):
    s = connect(supply.endpoint)
    reply = supply.hello(s, **({} if version is None else {"protected_outputs": version}))
    assert not reply["ok"] and CONTRACT in reply["message"]
    s.close()


def test_the_old_scpi_client_cannot_reach_a_protected_supply(supply):
    with pytest.raises(DsoError, match=CONTRACT):
        RemoteScpiTransport.connect(supply.endpoint, "psu1", name="old")


def test_the_client_refuses_a_service_without_the_capability(supply, monkeypatch):
    monkeypatch.setattr(wire, "CAPABILITY", "protected_outputs/0")     # what this service says it offers
    with pytest.raises(DsoError, match=CONTRACT):
        OutputClient.connect(supply.endpoint, "psu1", name="new")


def test_hello_says_what_the_service_offers_and_who_this_session_is(supply):
    c = supply.client()
    assert CONTRACT in c.features
    assert c.session.startswith("script#") and c.service_incarnation and c.engine_incarnation
    assert c.auth.session == c.session and c.auth.epoch == c.view().epoch


@pytest.mark.parametrize("who", [{"pid": 4321}, {"pid": os.getpid(), "urgent_key": "guessed"}])
def test_an_urgent_connection_only_for_a_session_of_the_same_program_with_its_key(supply, who):
    c = supply.client()
    s = connect(supply.endpoint)
    reply = supply.hello(s, protected_outputs=wire.PROTECTED_VERSION, urgent_for=c.session, **who)
    assert not reply["ok"] and "no open session" in reply["message"]
    s.close()


# ---- operations over the wire -------------------------------------------------------------------------
def test_apply_and_status_over_the_wire(supply):
    c = supply.client()
    result = c.apply("CH1", volts=3.3, amps=0.5, on=True)
    assert result.output.state == "on" and supply.sim.is_on("CH1")
    assert supply.sim.setting("CH1")[0] == pytest.approx(3.3) and c.auth == result.auth
    ch1 = c.status().output("CH1")
    assert ch1.state == "on" and ch1.v_set == pytest.approx(3.3)
    c.apply("CH1", on=False)
    assert not supply.sim.is_on("CH1")


def test_load_apply_over_the_wire(load, monkeypatch):
    seen, real = {}, load.engine.submit_apply_load
    monkeypatch.setattr(load.engine, "submit_apply_load", lambda *a, **kw: (seen.update(kw), real(*a, **kw))[1])
    before = time.perf_counter()
    result = load.client().apply_load(mode="CC", level=0.5, on=True, op_id="x")
    assert result.output.state == "on" and load.sim.load_mode == "CC"
    assert before <= seen["decided_at"] <= time.perf_counter()


def test_limits_are_refused_as_value_errors(supply):
    with pytest.raises(ValueError, match="exceeds the profile limit"):
        supply.client().apply("CH1", volts=99.0)


def test_a_second_program_cannot_change_what_the_first_controls(supply):
    a, b = supply.client("A"), supply.client("B")
    a.apply("CH1", on=True)
    b.status()
    with pytest.raises(ControlDenied, match="controlled by A"):
        b.apply("CH2", volts=1.0)


def test_override_switches_off_what_the_other_answers_for(supply):
    a, b = supply.client("A"), supply.client("B")
    a.apply("CH1", on=True)
    view = b.status()
    result = b.override(expected_controller=view.controller, expected_epoch=view.epoch)
    assert result.granted and not supply.sim.is_on("CH1") and result.auth.session == b.session
    b.apply("CH2", volts=1.0)


def test_an_on_is_refused_at_settings_other_than_shown(supply):
    a, b = supply.client("A"), supply.client("B")
    b.apply("CH1", volts=30)
    b.release()
    a.view()                                    # A decides on a fresh look, which (as far as A shows it) says 5 V
    refused(caught(lambda: a.apply("CH1", on=True, expect_volts=5.0, expect_amps=1.0)), "30")
    assert not supply.sim.is_on("CH1")
    a.apply("CH1", on=True, expect_volts=30.0, expect_amps=1.0)
    assert supply.sim.is_on("CH1")


def test_a_load_on_is_refused_at_another_level_than_shown(load):
    a = load.client()
    a.apply_load(level=2.0)
    refused(caught(lambda: a.apply_load(on=True, expected_mode="CC", expect_level=0.5)))
    assert not load.sim.is_on(LOAD_INPUT)


def test_only_the_profile_own_queries_go_through(supply):
    c = supply.client()
    assert c.query("*IDN?").startswith("Siglent")
    assert float(c.query("CH1:VOLTage?")) == pytest.approx(5.0)
    for cmd in ("OUTPut CH1,ON", "CH1:VOLTage 3", "*IDN?;OUTPut CH1,ON", "SYSTem:ERRor?"):
        with pytest.raises(DsoError, match="not one of"):
            c.query(cmd)


@pytest.mark.parametrize("op", ["scpi_write", "scpi_query_binary", "scpi_take_control", "scpi_safe_state",
                                "scpi_switch_off_own", "scpi_release_control", "scpi_on_release"])
def test_old_switching_ops_are_refused_on_a_protected_slot(supply, op):
    with pytest.raises(DsoError, match="protected|unknown op"):     # refused, or gone altogether
        supply.client()._remote._request({"op": op, "cmd": "OUTPut CH1,ON"})
    assert not supply.sim.is_on("CH1")


# ---- requests that do not say all they have to ---------------------------------------------------------
@pytest.mark.parametrize("op, fields, why", [
    ("out_apply", {"channel": "CH1", "on": True, "epoch": "now", "expires_in": 5.0}, "decided_ago"),  # "now", no age
    ("out_rearm", {"revision": 1, "expires_in": 5.0}, "expected_incarnation"),      # without its engine
    ("out_override", {"expected_controller": "x#1", "expected_epoch": 0}, "expected_incarnation"),
    ("out_acknowledge_off", {"channel": "CH3"}, "generation"),                      # without the OFF it is about
    ("out_acknowledge_off", {"channel": "CH3", "generation": 1}, "expected_incarnation"),    # ... its engine
    *(("out_told", {"on": on}, "") for on in (None, "CH1", [["CH1"]], [["CH1", "1"]], [["CH1", True]],
                                              [["CH1", 1, 2]], [[1, 1]], {"CH1": 1}, [["CH1", 99]], [["CH9", 1]])),
])
def test_a_request_without_what_it_was_decided_on_is_refused(supply, op, fields, why):
    with supply.raw() as send:
        reply = send(op, **fields)
        assert not reply["ok"] and why in reply["message"], reply
        assert not supply.sim.is_on("CH1")


_TIMES = {
    "now, without when": (lambda now: {"epoch": "now", "decided_ago": 0.0, "decided_at": None}, "decided_at"),
    "now, without a deadline": (lambda now: {"epoch": "now", "decided_ago": 0.0, "expires_in": None,
                                             "deadline_at": None}, "expires_in"),
    "not a number": (lambda now: {"expires_in": "soon"}, "expires_in"),
    "a deadline too large to read": (lambda now: {"decided_at": now - 2, "deadline_at": 10 ** 400}, "deadline_at"),
    "no decision time": (lambda now: {"decided_at": None}, "decided_at"),
    "no deadline": (lambda now: {"deadline_at": None}, "deadline_at"),
    "decided in the future": (lambda now: {"decided_at": now + 10, "deadline_at": now + 20}, "this computer's"),
    "a deadline before its decision": (lambda now: {"deadline_at": now - 1}, "this computer's"),
    "decided long ago, expired": (lambda now: {"decided_at": now - 151, "deadline_at": now - 1}, "time ran out"),
    "expired": (lambda now: expired(), "time ran out"),
}


@pytest.mark.parametrize("case", list(_TIMES))
def test_an_on_whose_time_cannot_be_read_whole_or_is_over_is_refused(supply, case):
    c, (late, why) = supply.client(), _TIMES[case]
    refused(request(c, "out_apply", channel="CH1", on=True,
                    **{"epoch": c.auth.epoch, **in_time(**late(time.perf_counter()))}), why)
    assert supply.sim.on_history("CH1") == []


@pytest.mark.parametrize("fields", [
    {"volts": "bad"}, {"amps": [1]}, {"epoch": "now", "volts": 1.0, "decided_ago": None}, {"volts": 10 ** 400},
    {"epoch": []}, {"volts": 1.0, "epoch": [1]}, {"volts": 30, "deadline_at": 10 ** 400}])
def test_an_off_goes_out_alone_whatever_else_the_request_says(supply, fields):
    c = supply.client()
    c.apply("CH1", on=True)
    before = supply.sim.setting("CH1")
    refused(request(c, "out_apply", channel="CH1", on=False, **{**in_time(epoch=c.auth.epoch), **fields}),
            "it was switched off")
    assert not supply.sim.is_on("CH1") and supply.sim.setting("CH1") == before


@pytest.mark.parametrize("fields", [{"expires_in": 10 ** 400}, {"deadline_at": 10 ** 400}, {"expires_in": -1.0},
                                    {"decided_at": 10 ** 400, "epoch": "now", "decided_ago": 0.0}])
def test_an_off_goes_out_whatever_its_time_fields_say(supply, fields):
    c = supply.client()
    c.apply("CH1", on=True)
    request(c, "out_apply", channel="CH1", on=False, **fields)
    wait_until(lambda: not supply.sim.is_on("CH1"))     # one whose time has passed is sent, not waited for


def test_a_load_input_goes_off_whatever_its_mode_field_says(load):
    c = load.client()
    c.apply_load(mode="CC", level=0.1, on=True)
    with pytest.raises((ValueError, DsoError), match="it was switched off"):
        c._call("out_apply_load", mode=7, on=False)
    assert not load.sim.is_on(LOAD_INPUT)


# ---- a request's id ------------------------------------------------------------------------------------
def test_a_repeated_operation_id_is_answered_from_the_first_result(supply):
    c = supply.client()
    first, again = (c.apply("CH1", volts=2.0, op_id="op-1") for _ in range(2))
    assert again.duplicate and not first.duplicate and supply.writes("CH1:VOLTage 2.0000") == 1


def test_a_repeated_request_does_not_bring_back_what_it_once_said(supply):
    d = supply.driver()
    a = d._backend
    a.apply("CH1", on=False, op_id="previous")
    d.set_output("CH1", True)
    d.status()
    assert a.apply("CH1", on=False, op_id="previous").duplicate and supply.sim.is_on("CH1")
    assert d.output_state("CH1").on is True and a.last_view.output("CH1").state == "on"


def test_two_safe_states_whose_ids_differ_only_after_64_characters_are_both_done(supply):
    c = supply.client()
    first = c.safe_state(request_id="x" * 64 + "1")
    c.acknowledge_off("CH3")
    c.rearm(first.revision)
    c.apply("CH1", on=True)
    second = c.safe_state(request_id="x" * 64 + "2")
    assert not second.duplicate and second.revision == first.revision + 1
    assert not supply.sim.is_on("CH1") and c.view().latched


def test_an_on_with_an_id_the_service_cannot_keep_whole_is_refused(supply):
    with pytest.raises(ValueError, match="op_id"):
        supply.client().apply("CH1", on=True, op_id="y" * 65)
    assert not supply.sim.is_on("CH1")


@pytest.mark.parametrize("on", [True, None, False])
def test_a_copy_of_a_request_whose_id_is_forgotten_is_not_done_again(supply, monkeypatch, on):
    """Also not by a program whose request had no end in sight."""
    monkeypatch.setattr(engine_module, "_IDS_KEPT", 70)
    a, now = supply.client(), time.perf_counter()
    copy = {"channel": "CH1", "on": on, "volts": 30, "epoch": "now", "decided_ago": 0.0, "op_id": "x",
            "expires_in": 1e6, "decided_at": now, "deadline_at": now + 1e6}
    first = apply_from(request(a, "out_apply", **copy)["result"])
    assert supply.sim.setting("CH1")[0] == 30 and not first.duplicate
    a.apply("CH1", volts=5, op_id="lower", auth="now")
    for i in range(70):
        a.apply("CH2", volts=5 + (i % 2), op_id=f"later-{i}", auth="now")
    refused(request(a, "out_apply", **copy), "too old")
    assert supply.sim.setting("CH1")[0] == 5


def test_an_off_that_says_it_was_decided_in_the_future_does_not_end_all_that_follows(supply, monkeypatch):
    monkeypatch.setattr(engine_module, "_IDS_KEPT", 1)
    a, now = supply.client(), time.perf_counter()
    request(a, "out_apply", channel="CH1", on=False, op_id="x", expires_in=5, decided_at=now + 1e6,
            deadline_at=now + 1e6)
    for i in range(3):
        a.apply("CH1", volts=5 + i, op_id=f"later-{i}", auth="now")
    assert supply.sim.setting("CH1")[0] == 7


# ---- a person's word that an output is off -------------------------------------------------------------
def test_a_confirmation_by_default_is_about_this_programs_own_last_off(supply):
    a = supply.client()
    a.apply("CH3", on=False)
    a.acknowledge_off("CH3")
    assert not a.view().output("CH3").needs_off


def test_a_generation_without_the_engine_it_was_seen_on_is_refused(supply):
    """An OFF's number holds only on the engine it was seen on: never filled in with another's."""
    a = supply.client()
    a.apply("CH3", on=False)
    gen = a.last_view.output("CH3").off_generation
    with pytest.raises(ValueError, match="incarnation"):
        a.acknowledge_off("CH3", generation=gen)
    assert a.view().output("CH3").needs_off
    a.acknowledge_off("CH3", generation=gen, incarnation=a.last_view.incarnation)
    assert not a.view().output("CH3").needs_off


# ---- Safe State ----------------------------------------------------------------------------------------
def _stopped(stop, rig) -> None:
    assert {r.channel: r.outcome for r in stop.results}["CH1"] == "confirmed" and not rig.sim.is_on("CH1")


def test_safe_state_latches_until_rearmed_by_revision(supply):
    a, b = supply.client("A"), supply.client("B")
    a.apply("CH1", on=True)
    stop = b.safe_state()
    _stopped(stop, supply)
    b.status()
    with pytest.raises(SafeStateLatched) as info:
        b.apply("CH1", on=True)
    assert info.value.revision == stop.revision
    with pytest.raises(StaleDecision):
        b.rearm(stop.revision + 1)
    b.rearm(stop.revision)
    b.acknowledge_off("CH3")
    b.apply("CH1", on=True)
    assert supply.sim.is_on("CH1")
    with pytest.raises(ControlEnded):
        a.apply("CH1", on=True)                 # the Safe State ended A's control for good


def test_the_urgent_connection_does_a_safe_state_and_nothing_else(supply):
    c = supply.client()
    with pytest.raises(DsoError, match="Safe State only"):
        c._call("out_apply", urgent=True, channel="CH1", on=True, epoch="now")
    assert not supply.sim.is_on("CH1")
    c._call("out_view", urgent=True)


def test_safe_state_goes_through_while_a_long_request_holds_the_main_connection(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    long = supply.paused_at("MEASure")
    worker, _ = in_thread(c.status)
    assert long.inside.wait(5)
    stopper, done = in_thread(c.safe_state)
    wait_until(lambda: supply.engine.view().pending_stops == 1, timeout=5)
    long.go.set()
    stopper.join(10)
    worker.join(10)
    _stopped(done[0], supply)


def test_a_safe_state_is_reported_without_waiting_for_the_main_connection(supply):
    d = supply.driver()
    d.set_output("CH1", True)
    with d._backend._normal:                    # a long request of this program on the main connection
        t, _ = in_thread(d.safe_state)
        t.join(5)
        assert not t.is_alive(), "the Safe State waited for the main connection before it reported"
    assert not supply.sim.is_on("CH1") and d.last_view.latched


def test_safe_state_goes_through_after_the_urgent_connection_was_lost(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    c._urgent.abort()                           # only the urgent connection is cut
    _stopped(c.safe_state(), supply)
    assert not c.lost


def test_a_safe_state_goes_out_after_the_session_was_lost_to_a_deadline(supply):
    a = supply.client("A", keep_outputs_on=True)
    a.apply("CH1", on=True)
    a.deadline_s = 0.2
    with supply.held("out_status"):
        refused(caught(a.status))
    supply.forgotten(a)
    a.deadline_s = 10.0
    stop = a.safe_state()
    assert not stop.failed and not supply.sim.is_on("CH1") and supply.engine.view().latched


def test_a_safe_state_asked_for_again_on_the_urgent_connection_after_the_session_ended_is_answered(supply):
    a, b = supply.client("A"), supply.client("B")
    first = a.safe_state(request_id="same")
    a._remote.abort()
    supply.forgotten(a)
    v = b.view()
    b.acknowledge_off("CH3")
    b.rearm(first.revision, incarnation=v.incarnation)
    b.apply("CH1", on=True, auth="now")
    again = a.safe_state(request_id="same")
    assert again.duplicate and again.revision == first.revision and supply.sim.is_on("CH1")


# ---- an ON is acknowledged by its program --------------------------------------------------------------
# It is left on after its program only if the program's side received the answer that said so, and said so in turn
# (`out_told`). Lost on the way there, or back, nothing stays on that a program was told had failed.
@pytest.fixture(params=["supply", "load"])
def either(request):
    """(the rig, its output, what brings that on, the operation)"""
    rig = request.getfixturevalue(request.param)
    if request.param == "load":
        return rig, LOAD_INPUT, lambda c: c.apply_load(on=True), "out_apply_load"
    return rig, "CH1", lambda c: c.apply("CH1", on=True), "out_apply"


def _gone(rig, c) -> None:
    c.abort()
    rig.settled()


@pytest.mark.parametrize("keep", [False, True])
def test_an_on_whose_answer_was_lost_goes_off(either, keep):
    rig, ch, bring_on, op = either
    c = rig.client("A", keep_outputs_on=keep, deadline_s=1.0)

    def lose_the_answer(real, *args):
        out = real(*args)
        wait_until(lambda: c.lost, timeout=10)      # its program has given up by the time this is answered
        return out
    rig.instead(op, lose_the_answer)
    refused(caught(lambda: bring_on(c)))
    _gone(rig, c)
    assert rig.sim.on_history(ch)[-1] is False, rig.sim.on_history(ch)
    assert rig.records() == {}


def test_an_on_whose_answer_arrived_is_kept_when_its_program_dies(either):
    rig, ch, bring_on, _op = either
    c = rig.client("A", keep_outputs_on=True)
    bring_on(c)
    _gone(rig, c)
    assert rig.sim.is_on(ch)


@pytest.mark.parametrize("arrived", [True, False])
def test_an_acknowledgement_that_is_not_answered_still_gives_the_program_its_result(supply, caplog, arrived):
    """The program must not hear that an ON failed which may be left on. If the acknowledgement did not arrive, it
    goes off: the connection was lost at that moment."""
    c = supply.client("A", keep_outputs_on=True)

    def cut(real, conn, h, payload):
        if arrived:
            real(conn, h, payload)
        supply.service._close_sock(conn.sock)       # the service's side of the connection ends here
        return {"ok": True}, b""
    supply.instead("out_told", cut)
    with caplog.at_level(logging.WARNING, logger="metrideck.outputs.client"):
        result = c.apply("CH1", on=True)
    assert result.output.state == "on"
    assert c.lost and any("CH1" in m for m in caplog.messages)
    _gone(supply, c)
    assert supply.sim.is_on("CH1") is arrived


def test_an_acknowledgement_has_its_own_short_time(supply, monkeypatch):
    monkeypatch.setattr(client_module, "TOLD_AT_LEAST_S", 0.2)
    monkeypatch.setattr(client_module, "TOLD_AT_MOST_S", 0.3)
    c = supply.client("A")                              # 150 s for a request
    with supply.held("out_told"):
        t, out = in_thread(lambda: c.apply("CH1", on=True))
        t.join(5)
        assert out and out[0].output.state == "on" and c.lost
    _gone(supply, c)
    assert not supply.sim.is_on("CH1")


@pytest.mark.parametrize("left, given", [(-0.5, 1.0), (0.2, 1.0), (2.5, 2.5), (100.0, 5.0)])
def test_it_takes_at_most_a_second_more_than_the_request_had(supply, monkeypatch, left, given):
    c, limits = supply.client("A"), []
    real = c._remote._request

    def asked(header, *args, **kw):
        limits.append((header["op"], kw.get("total_s")))
        return real(header, *args, **kw)
    monkeypatch.setattr(c._remote, "_request", asked)
    result = supply.engine.apply(c.session, supply.engine.auth(c.session), "CH1", on=True)
    c._acknowledge(c._remote, result.on, left)
    assert limits == [("out_told", given)]


def test_a_service_that_is_stopping_says_the_on_is_not_left_on(supply):
    c = supply.client("A", keep_outputs_on=True)

    def stopping(real, *args):
        supply.engine.end_all_sessions(timeout=10)
        return real(*args)
    supply.instead("out_told", stopping)
    with pytest.raises(Interrupted, match="not left on"):
        c.apply("CH1", on=True)
    assert not supply.sim.is_on("CH1")


def test_a_close_from_another_thread_does_not_overtake_the_acknowledgement(supply):
    c, closing = supply.client("A"), []

    def meanwhile(real, *args):
        closing.append(in_thread(c.close)[0])
        closing[0].join(0.3)                            # it waits its turn
        return real(*args)
    supply.instead("out_told", meanwhile)
    assert c.apply("CH1", on=True).output.state == "on"
    closing[0].join(10)
    assert supply.sim.is_on("CH1"), supply.sim.on_history("CH1")


def test_a_change_that_switches_nothing_on_is_not_acknowledged(supply):
    c, told = supply.client("A"), []
    supply.instead("out_told", lambda real, *a: (told.append([ch for ch, _gen in a[1]["on"]]), real(*a))[1])
    c.apply("CH1", volts=6)
    c.apply("CH1", on=False)
    c.status()
    assert told == []
    c.apply("CH1", on=True)
    assert told == [["CH1"]]


# ---- a program's end -----------------------------------------------------------------------------------
@pytest.mark.parametrize("keep", [False, True])
def test_a_dropped_connection_switches_off_what_it_answers_for_unless_it_opted_out(supply, keep):
    c = supply.client(keep_outputs_on=keep)
    c.apply("CH1", on=True)
    _gone(supply, c)
    assert supply.sim.is_on("CH1") is keep


def test_a_clean_close_leaves_them_on(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    assert c.close(clean=True) == []
    supply.settled()
    assert supply.sim.is_on("CH1")
    other = supply.client("B")
    other.status()
    other.apply("CH2", volts=1.0)               # nobody answers for CH1 any more: control is free


def _said(results) -> list:
    return [(r.channel, r.outcome) for r in results]


def test_an_unclean_close_switches_them_off_and_says_so(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    assert _said(c.close(clean=False)) == [("CH1", "confirmed")] and not supply.sim.is_on("CH1")


def test_closing_again_says_what_the_first_close_said(supply):
    """... and from a second thread, meanwhile, waits for it."""
    c = supply.client()
    c.apply("CH1", on=True)
    supply.sim.ignore(OFF1, 10)
    off = supply.paused_at(OFF1)
    first, out = in_thread(lambda: c.close(clean=False))
    assert off.inside.wait(5)
    second, out2 = in_thread(lambda: c.close(clean=False))
    second.join(0.2)
    assert not out + out2, "the second said something while the first was under way"
    off.go.set()
    first.join(10)
    second.join(10)
    assert _said(out[0]) == [("CH1", "failed")] and out2[0] == out[0] == c.close()


def test_a_close_that_timed_out_times_out_again(supply):
    c = supply.client(deadline_s=1.0)
    c.apply("CH1", on=True)
    off = supply.paused_at(OFF1)
    for _ in range(2):
        with pytest.raises(DsoError):
            c.close(clean=False)
    assert off.inside.is_set()
    off.go.set()


def test_a_block_that_closed_itself_ends_with_its_own_exception(supply):
    c = supply.client(deadline_s=1.0)
    c.apply("CH1", on=True)
    off = supply.paused_at(OFF1)
    with pytest.raises(ZeroDivisionError):
        with c:
            with pytest.raises(DsoError):
                c.close(clean=False)
            raise ZeroDivisionError
    off.go.set()


def test_a_client_that_was_dropped_closes_without_a_word(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    c.abort()
    assert c.close() == []


@pytest.mark.parametrize("side", ["client", "driver"])
def test_dropping_waits_for_nothing(supply, side):
    """It is a crash: not even the close under way holds it up, which then says that it does not know."""
    c = supply.client()
    c.apply("CH1", on=True)
    drop = c.abort
    if side == "driver":
        c = SupplyDriver(supply.profile, c)
        drop = c.abandon
    off = supply.paused_at(OFF1)
    t, out = in_thread(lambda: c.close(clean=False))
    assert off.inside.wait(5)
    t0 = time.perf_counter()
    drop()
    assert time.perf_counter() - t0 < 1
    t.join(5)
    refused(out[0])
    with pytest.raises(DsoError):
        c.close()
    off.go.set()
    wait_until(lambda: not supply.sim.is_on("CH1"), timeout=5)


def test_closing_keeps_to_a_short_deadline(supply):
    """There is no fixed poll interval on top of the deadline. The best of three: the PC may be busy once, or so
    busy that the deadline is over before anything was sent."""
    took = []
    for _ in range(3):
        a = supply.client(gives_up_after=0.05)
        with supply.held("bye") as bye:
            started = time.perf_counter()
            caught(a.close)
            seconds = time.perf_counter() - started
            if bye.inside.wait(2):
                took.append(seconds)
    assert took and min(took) < 0.2, took


# ---- the end of the service, or of the instrument's entry ----------------------------------------------
def test_stopping_the_service_switches_off_what_connected_programs_answer_for(supply):
    c, keep = supply.client(), supply.client("keeper", keep_outputs_on=True)
    c.apply("CH1", on=True)
    c.close(clean=True)                         # left on on purpose: stays on
    c = supply.client()
    keep.status()                               # look again: the first program's end changed things
    keep.apply("CH2", on=True)
    keep.close(clean=False)                     # opted out: stays on
    c.status()
    c.apply("CH1", volts=4.0)
    c.apply("CH3", on=True)
    supply.service.stop()
    assert not supply.sim.is_on("CH3")          # it was this program's, and the program was cut off
    assert supply.sim.is_on("CH1") and supply.sim.is_on("CH2")
    (entry,) = supply.records().values()        # CH3 cannot say it is off: somebody has to
    assert [r["channel"] for r in entry["records"]] == ["CH3"]
    supply.start()
    d = supply.client()
    # the restarted service sends CH3 OFF again, and still needs a person's word for it
    wait_until(lambda: supply.writes("OUTPut CH3,OFF") >= 2, timeout=5)
    assert d.view().blocked
    d.status()
    with pytest.raises(ControlDenied):
        d.apply("CH1", volts=1.0)
    d.acknowledge_off("CH3")
    wait_until(lambda: supply.records() == {}, timeout=5)
    d.status()
    d.apply("CH1", volts=1.0)


def test_stopping_the_service_switches_off_even_while_a_request_is_on_the_instrument(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    slow = supply.paused_at("MEASure")
    worker, _ = in_thread(c.status)
    assert slow.inside.wait(5)
    threading.Timer(3.0, slow.go.set).start()   # longer than the service waits for a connection's thread
    supply.service.stop()
    assert not supply.sim.is_on("CH1")
    worker.join(10)


def test_a_removed_supply_serves_its_sessions_until_they_end(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    del supply.configs[1]
    supply.service.reload_instruments()
    assert supply.slot.retiring and supply.slot.engine is not None
    c.apply("CH1", volts=2.0)                   # still served
    with pytest.raises(DsoError, match="no instrument named"):
        supply.client("late")
    c.close(clean=False)
    wait_until(lambda: "psu1" not in supply.service._slots, timeout=10)
    assert not supply.sim.is_on("CH1")


def test_a_slot_whose_engine_was_slow_to_stop_is_removed_once_it_has(supply, monkeypatch):
    real, tries = supply.engine.close, []

    def slow_close(timeout: float = 10.0) -> bool:
        tries.append(timeout)
        return len(tries) > 8 and real(timeout)
    monkeypatch.setattr(supply.engine, "close", slow_close)
    del supply.configs[1]
    supply.service.reload_instruments()
    wait_until(lambda: "psu1" not in supply.service._slots, timeout=10)
    assert len(tries) > 8


# ---- the records a restarted service finds -------------------------------------------------------------
def test_the_record_is_on_disk_while_an_output_is_answered_for(supply):
    c = supply.client()
    c.apply("CH1", on=True)
    (entry,) = supply.records().values()
    assert entry["model"] == "siglent-spd3303x" and entry["identity"].startswith("Siglent")
    assert [r["channel"] for r in entry["records"]] == ["CH1"]
    c.apply("CH1", on=False)
    wait_until(lambda: supply.records() == {}, timeout=5)


def test_a_restarted_service_switches_off_what_was_left_answered_for(supply):
    supply.client().apply("CH1", on=True)
    supply.dies()
    assert supply.sim.is_on("CH1") and supply.records()
    supply.start()
    wait_until(lambda: not supply.sim.is_on("CH1"), timeout=5)
    wait_until(lambda: supply.records() == {}, timeout=5)
    d = supply.client()
    d.status()
    d.apply("CH2", volts=1.0)


def test_a_restarted_service_does_not_touch_another_unit_at_the_same_address(supply):
    supply.client().apply("CH1", on=True)
    supply.dies()
    supply.sim.replace_unit(serial="OTHER-002")
    supply.sim.press("CH1", True)
    supply.start()
    d = supply.client()
    assert d.status().blocked and supply.sim.is_on("CH1")
    with pytest.raises(ControlDenied):
        d.apply("CH2", volts=1.0)


def test_a_restarted_service_keeps_the_safe_state_latch(load):
    c = load.client()
    stop = c.safe_state()
    c.close()
    (entry,) = load.records().values()
    assert entry["latch"]["revision"] == stop.revision and not entry["latch"]["pending"]
    load.service.stop()
    load.start()
    d = load.client()
    with pytest.raises(SafeStateLatched):
        d.apply_load(on=True)
    assert not load.sim.is_on(LOAD_INPUT)
    d.rearm(d.status().stop_revision)
    (entry,) = load.records().values()          # enabled again; its revision is kept, never to be used again
    assert entry["latch"] == {"revision": stop.revision, "pending": False, "latched": False}
    assert not entry["records"]
    d.apply_load(on=True)
    assert load.sim.is_on(LOAD_INPUT)


def test_after_a_damaged_record_it_is_locked_until_somebody_enables_it(supply):
    """Nobody knows what was on, or locked."""
    c = supply.client()
    c.apply("CH1", on=True)
    c.close()                                           # (left on on purpose)
    supply.service.stop()
    (supply.tmp_path / OBLIGATIONS_FILE).write_bytes(b"\x00" * 30)
    for _ in range(2):                                  # also if the service is restarted before anybody does
        supply.start()
        d = supply.client()
        with pytest.raises(SafeStateLatched):
            d.apply("CH2", volts=1.0)
        status = d.status()
        assert "damaged" in status.last_stop.by and supply.sim.is_on("CH1"), "it is locked, not switched"
        d.close()
        supply.service.stop()
    supply.start()
    d = supply.client()
    d.rearm(d.status().stop_revision)
    d.apply("CH2", volts=1.0)
    d.close()
    supply.service.stop()
    supply.start()
    supply.client().apply("CH2", volts=2.0)


# ---- an OFF that could not be delivered ----------------------------------------------------------------
@pytest.mark.parametrize("same_unit", [True, False])
def test_a_service_nobody_uses_stays_until_an_off_has_reached_the_instrument(supply, monkeypatch, same_unit):
    """But not if another unit answers at that address: the OFF is not for that one."""
    cable, supply.service._idle_s = Cable(supply, monkeypatch), 0.1
    a = supply.client("A")
    a.apply("CH1", on=True, auth="now")
    cable.plugged = False
    a.abort()
    assert not supply.service._stopped.wait(0.6)
    assert supply.sim.is_on("CH1") and supply.engine.has_undelivered()
    if not same_unit:
        supply.sim.serial = "SIM-777"
    cable.plugged = True
    assert supply.service._stopped.wait(10)
    assert supply.sim.is_on("CH1") is not same_unit
    assert bool(supply.records()) is not same_unit
