"""Tenth review, first half: who an owed OFF binds is typed, never read from a name (V8), and an OFF always has
somebody who answers for it until it is confirmed (V5, and W1: an output nobody answered for)."""
from __future__ import annotations

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ControlDenied, DsoError, ScopeTimeout, UncertainExecution, VerificationFailed

from .test_control_and_ends import _catch
from .test_engine import Bench

OFF1, STATE = "OUTPut CH1,OFF", "SYSTem:STATus?"


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


# ---- V8: an OFF somebody imposed is a barrier for everybody, whatever a program is called ------------------------
NAMES = ["A", "<script>", "<override>", "<safe_state>", "<several>", "previous-service", "", "#1"]


@pytest.mark.parametrize("name", NAMES)
def test_an_override_that_did_not_take_binds_the_program_it_was_taken_from(bench, name):
    e, a, other = bench.engine, bench.session(name), bench.session("B")
    bench.on(a)
    bench.sim.ignore(OFF1, 20)
    assert isinstance(_catch(lambda: e.apply(a, None, "CH1", on=False)), VerificationFailed)     # its own OFF
    taken = e.override(other, expected_controller=a, expected_epoch=e.view().epoch)
    assert not taken.granted
    before = bench.sim.setting("CH1")
    with pytest.raises(ControlDenied):
        e.apply(a, bench.auth(a), "CH1", volts=30, renew=True)
    assert bench.sim.setting("CH1") == before


@pytest.mark.parametrize("name", NAMES)
def test_a_programs_own_off_that_did_not_take_binds_the_others_and_not_itself(bench, name):
    e, a, other = bench.engine, bench.session(name), bench.session("B")
    bench.on(a)
    bench.sim.ignore(OFF1, 2)
    assert isinstance(_catch(lambda: e.apply(a, None, "CH1", on=False)), VerificationFailed)
    e.apply(a, bench.auth(a), "CH1", volts=6)           # its own: it may go on (it answers for it)
    with pytest.raises(ControlDenied):
        e.apply(other, bench.auth(other), "CH1", volts=30)


@pytest.mark.parametrize("first, second", [("A", "B"), ("<a>", "<b>"), ("A", "<b>"), ("<a>", "B"), ("A", "A")])
def test_an_off_two_programs_asked_for_binds_both(bench, first, second):
    e, a, other = bench.engine, bench.session(first), bench.session(second)
    bench.on(a)
    bench.sim.ignore(OFF1, 20)
    for s in (a, other):
        assert isinstance(_catch(lambda s=s: e.apply(s, None, "CH1", on=False)), VerificationFailed)
    for s in (a, other):
        with pytest.raises(ControlDenied):
            e.apply(s, bench.auth(s), "CH1", volts=30, renew=True)


@pytest.mark.parametrize("first", ["X", "A"])
def test_an_off_of_ones_own_does_not_take_the_place_of_one_that_did_not_hold(bench, first):
    """CH1 went off, and is on again. Before anybody saw that, a program asks for OFF itself and gets no answer. The OFF
    before it did not work, so it binds everybody: nothing is set on the output while it is on."""
    e, a, x = bench.engine, bench.session("A"), bench.session("X")
    s = {"A": a, "X": x}[first]
    bench.on(s)
    e.apply(s, None, "CH1", on=False)
    bench.sim.press("CH1", True)
    if first == "X":
        e.end_session(x, clean=True)
    bench.sim.ignore(OFF1)
    bench.sim.fail(STATE, when="reply", exc=ScopeTimeout("no answer"))
    assert isinstance(_catch(lambda: e.apply(a, None, "CH1", on=False)), DsoError)
    assert bench.sim.is_on("CH1")
    live = []
    bench.sim.hook = lambda cmd, _conn: live.append(cmd) if cmd.startswith("CH1:VOLTage ") and bench.sim.is_on("CH1") \
        else None
    _catch(lambda: e.apply(a, bench.auth(a), "CH1", volts=30))
    e.status(a, measure=False)
    assert not live and not bench.sim.is_on("CH1")


# ---- W1: whoever switches off an output nobody answers for answers for it until it is off ------------------------
def _left_on(bench):
    e, x = bench.engine, bench.session("X")
    bench.on(x)
    e.end_session(x, clean=True)
    assert bench.sim.is_on("CH1") and e.view().output("CH1").responsible is None


@pytest.mark.parametrize("clean", [True, False])
def test_an_off_that_did_not_take_on_an_output_nobody_answered_for_is_sent_again_at_the_end(bench, clean):
    e = bench.engine
    _left_on(bench)
    a = bench.session("A")
    bench.sim.ignore(OFF1, 2)
    assert isinstance(_catch(lambda: e.apply(a, None, "CH1", on=False)), VerificationFailed)
    results = e.end_session(a, clean=clean)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]
    assert not bench.sim.is_on("CH1")


def test_a_stale_block_sends_again_an_off_of_an_output_nobody_answered_for(bench):
    e = bench.engine
    _left_on(bench)
    a, other = bench.session("A"), bench.session("B")
    h = e.begin_preserve(a, bench.auth(a))
    bench.sim.ignore(OFF1, 2)
    assert isinstance(_catch(lambda: e.apply(a, None, "CH1", on=False)), VerificationFailed)
    e.apply(other, None, "CH2", on=False)               # stale from now on
    assert e.finish_preserve(a, h, normal=True).errors
    assert not bench.sim.is_on("CH1")


def test_a_restorations_off_of_an_output_nobody_answered_for_is_sent_again_at_the_end(bench):
    """The OFF is the restoration's own step, not one its program asked for: the same rule."""
    e = bench.engine
    _left_on(bench)
    a = bench.session("A")
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH2", volts=6)
    bench.sim.ignore(OFF1, 4)                           # both attempts, each sent twice
    assert e.finish_preserve(a, h, normal=True).errors
    assert bench.sim.is_on("CH1") and e.view().output("CH1").responsible_session == a
    assert [(r.channel, r.outcome) for r in e.end_session(a, clean=True)] == [("CH1", "confirmed")]
    assert not bench.sim.is_on("CH1")


def test_the_off_before_a_mode_change_of_a_load_nobody_answered_for_is_sent_again_at_the_end():
    b = Bench("siglent-sdl1020x")
    try:
        e, s = b.engine, b.sim
        x = b.session("X")
        e.apply_load(x, b.auth(x), on=True)
        e.end_session(x, clean=True)
        a = b.session("A")
        s.ignore(e.profile.switch_command(LOAD_INPUT, False), 2)
        assert isinstance(_catch(lambda: e.apply_load(a, b.auth(a), mode="CR", level=10)), VerificationFailed)
        assert s.is_on(LOAD_INPUT)
        assert [(r.channel, r.outcome) for r in e.end_session(a, clean=True)] == [(LOAD_INPUT, "confirmed")]
        assert not s.is_on(LOAD_INPUT)
    finally:
        b.engine.close()


def test_an_override_takes_over_an_off_that_did_not_take_on_an_output_nobody_answered_for(bench):
    e = bench.engine
    _left_on(bench)
    a, other = bench.session("A"), bench.session("B")
    e.apply(a, bench.auth(a), "CH2", volts=6)           # A controls it
    bench.sim.ignore(OFF1, 2)
    assert isinstance(_catch(lambda: e.apply(a, None, "CH1", on=False)), VerificationFailed)
    assert not e.release(a)                             # something it answers for may be on
    taken = e.override(other, expected_controller=a, expected_epoch=e.view().epoch)
    assert taken.granted and not bench.sim.is_on("CH1")


def test_an_off_that_took_leaves_nobody_answering(bench):
    e = bench.engine
    _left_on(bench)
    a = bench.session("A")
    e.apply(a, None, "CH1", on=False)
    view = e.view().output("CH1")
    assert view.state == "off" and view.responsible is None and not view.needs_off
    assert e.release(a)


# ---- V5: a block keeps track of an OFF that seemed done and was not ----------------------------------------------
@pytest.mark.parametrize("before", ["its own", "nobody's", "in the block"])
def test_a_stale_block_sends_again_an_off_that_only_seemed_done(bench, before):
    e, s = bench.engine, bench.sim
    if before == "nobody's":
        _left_on(bench)
    a, other = bench.session("A"), bench.session("B")
    if before == "its own":
        bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    if before == "in the block":
        bench.on(a)
    s.ignore(OFF1, 5)                                   # this one, and the engine's own when it sends it again
    s.reply("SYSTem:STATus?", "0x00", count=2)          # two false OFFs in a row: it seems done
    out = _catch(lambda: e.apply(a, bench.auth(a), "CH1", on=False, volts=30))
    assert isinstance(out, UncertainExecution), out
    e.status(other, measure=False)
    assert s.is_on("CH1") and bench.writes(OFF1) == 5
    e.apply(other, None, "CH2", on=False)
    assert e.finish_preserve(a, h, normal=True).errors
    assert not s.is_on("CH1"), s.on_history("CH1")


def test_a_block_that_ends_while_its_off_runs_still_sends_it_again(bench):
    """The block is already over (stale) when its OFF turns out not to have taken: its cleanup is about that ON."""
    e, s = bench.engine, bench.sim
    a, other = bench.session("A"), bench.session("B")
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    s.ignore(OFF1, 1)
    s.reply("SYSTem:STATus?", "0x00", count=2)
    seen, cleanup = [], []

    def hook(cmd, _conn):
        if cmd == "SYSTem:STATus?":
            seen.append(cmd)
            if len(seen) == 3:                          # the look after its two, which will read ON again
                e.submit_apply(other, None, "CH2", on=False)
                with e._lock:
                    snap, e._snapshot = e._snapshot, None
                assert snap.handle == h
                cleanup.append(e._submit_preserve_cleanup(snap))
    s.hook = hook
    f = e.submit_apply(a, bench.auth(a), "CH1", on=False, volts=30)
    assert isinstance(_catch(lambda: f.result(5)), UncertainExecution)
    cleanup[0].result(5)
    assert not s.is_on("CH1"), s.on_history("CH1")


def test_the_loads_input_too():
    b = Bench("siglent-sdl1020x")
    try:
        e, s = b.engine, b.sim
        a, other = b.session("A"), b.session("B")
        e.apply_load(a, b.auth(a), on=True)
        h = e.begin_preserve(a, b.auth(a))
        s.ignore(e.profile.switch_command(LOAD_INPUT, False), 5)
        s.reply(e.profile.state_query(LOAD_INPUT), "0", count=2)
        out = _catch(lambda: e.apply_load(a, b.auth(a), on=False, mode="CR", level=50))
        assert isinstance(out, UncertainExecution), out
        e.status(other, measure=False)
        assert s.is_on(LOAD_INPUT)
        with e._lock:
            e._disrupt("somebody else changed it")      # (a load has one output: any foreign OFF is of this one)
        assert e.finish_preserve(a, h, normal=True).errors
        assert not s.is_on(LOAD_INPUT), s.on_history(LOAD_INPUT)
    finally:
        b.engine.close()
