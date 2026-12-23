"""An ON stays on after its program only if the program acknowledged that very ON. The engine presumes nothing: what
it returned, or what a caller waited for, is not acknowledged by that."""
from __future__ import annotations

import time

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import Interrupted, UncertainExecution, VerificationFailed
from metrideck.outputs import engine as engine_module
from metrideck.outputs.driver import LocalBackend

from .rig import ENDS, LOAD_OFF, LOAD_STATE, OFF1, ON1, STATE, Pause, caught


# ---- the rule -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("keep, clean", ENDS)
def test_an_on_its_program_did_not_acknowledge_goes_off_at_every_end(raw, keep, clean):
    a = raw.session(keep_outputs_on=keep)
    assert raw.on(a).on == (("CH1", 1),)
    results = raw.engine.end_session(a, clean=clean)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]
    assert not raw.sim.is_on("CH1") and raw.records[-1] == []


@pytest.mark.parametrize("keep, clean", ENDS)
def test_an_on_its_program_acknowledged_is_left_on(raw, keep, clean):
    a = raw.session(keep_outputs_on=keep)
    raw.told(a, raw.on(a))
    assert raw.engine.end_session(a, clean=clean) == []
    assert raw.sim.is_on("CH1") and raw.records[-1] == []


@pytest.mark.parametrize("keep, clean", ENDS)
def test_one_with_an_earlier_on_still_in_doubt_goes_off_acknowledged_or_not(raw, keep, clean):
    """The link failed with the first ON on its way. The second found the output on, and was acknowledged; the first
    may still arrive, also after somebody switched it off, so somebody has to answer for it."""
    a = raw.session(keep_outputs_on=keep)
    raw.sim.fail(ON1, when="after", exc=OSError("gone"))
    with pytest.raises(UncertainExecution):
        raw.on(a)
    raw.told(a, raw.on(a))
    assert raw.sim.on_history("CH1") == [True] and raw.engine.view().output("CH1").uncertain
    assert [r.channel for r in raw.engine.end_session(a, clean=clean)] == ["CH1"]
    assert not raw.sim.is_on("CH1")


# ---- a later request that its caller did not hear the end of changes nothing about that -----------------------------
@pytest.mark.parametrize("keep, clean", ENDS)
@pytest.mark.parametrize("second", [{"on": True}, {"volts": 6}, {"on": True, "volts": 6}])
def test_a_second_timeout_does_not_make_the_first_on_a_told_one(raw, second, keep, clean):
    a = raw.session(keep_outputs_on=keep)
    raw.times_out(a, on=True)
    raw.times_out(a, **second)
    raw.engine.end_session(a, clean=clean)
    assert raw.sim.on_history("CH1") == [True, False] and raw.records[-1] == []


def test_a_change_that_did_not_ask_for_on_does_not_tell_of_one(raw):
    a = raw.session()
    raw.times_out(a, on=True)
    result = raw.apply(a, volts=6)
    assert result.on == ()
    raw.engine.end_session(a, clean=True)
    assert not raw.sim.is_on("CH1")


def test_the_on_asked_for_again_and_acknowledged_is_left_on(raw):
    a = raw.session()
    raw.times_out(a, on=True)
    again = raw.on(a)                       # it reads ON already: nothing is sent, and that is told
    assert again.on == (("CH1", 1),) and raw.sim.on_history("CH1") == [True]
    raw.told(a, again)
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1")


# ---- it is about one ON, of one program -----------------------------------------------------------------------------
def test_an_earlier_ons_acknowledgement_says_nothing_of_a_later_one(raw):
    a = raw.session()
    first = raw.on(a)
    raw.told(a, first)
    raw.off(a)
    assert raw.on(a).on == (("CH1", 2),)
    raw.told(a, first)                                  # again, late
    raw.engine.end_session(a, clean=True)
    assert raw.sim.on_history("CH1") == [True, False, True, False]


def test_what_can_be_acknowledged_does_not_grow_without_end(raw, monkeypatch):
    """A program that switches all day: only its latest ONs can still be acknowledged."""
    monkeypatch.setattr(engine_module, "_IDS_KEPT", 3)
    a = raw.session()
    answers = []
    for _ in range(6):
        answers.append(raw.on(a))
        raw.off(a)
    answers.append(raw.on(a))
    assert isinstance(caught(lambda: raw.told(a, answers[0])), ValueError)
    raw.told(a, answers[-2])
    raw.told(a, answers[-1])
    assert len(raw.engine._sessions[a].offered) == 3
    assert raw.engine.end_session(a, clean=True) == [] and raw.sim.is_on("CH1")


@pytest.mark.parametrize("told", [False, True])
def test_one_program_cannot_acknowledge_anothers_on(raw, told):
    a, other = raw.session("A"), raw.session("B")
    result = raw.on(a)
    with pytest.raises(ValueError, match="was not told"):
        raw.told(other, result)
    if told:
        raw.told(a, result)
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1") is told


@pytest.mark.parametrize("bad", [("CH2", 1), ("CH9", 1), ("CH1", 0), ("CH1", 2), ("CH1", True), ("CH1", -1),
                                 ("CH1", "1"), ("CH1", 1.0), ("CH1", None)])
def test_what_is_not_an_on_of_the_engine_is_not_taken_and_changes_nothing(raw, bad):
    a = raw.session()
    raw.on(a)
    with pytest.raises(ValueError):
        raw.engine.acknowledge_on(a, [("CH1", 1), bad])
    raw.engine.end_session(a, clean=True)
    assert not raw.sim.is_on("CH1")


def test_a_program_that_has_ended_is_told_that_it_is_not_left_on(raw):
    a = raw.session()
    result = raw.on(a)
    raw.engine.end_session(a, clean=True)
    with pytest.raises(Interrupted, match="not left on"):
        raw.told(a, result)


def test_a_duplicate_answer_says_the_same_on(raw):
    a = raw.session()
    first = raw.on(a, op_id="x")
    again = raw.engine.apply(a, first.auth, "CH1", on=True, op_id="x")
    assert again.duplicate and again.on == first.on


def test_an_acknowledgement_waits_for_nothing(raw):
    """Not for the job running now, nor for a write on its way."""
    a, pause = raw.session(), Pause()
    result = raw.on(a)
    raw.sim.hook = pause
    f = raw.engine.submit_apply(a, raw.auth(a), "CH1", volts=6)
    assert pause.inside.wait(5)
    t0 = time.perf_counter()
    raw.told(a, result)
    took = time.perf_counter() - t0
    pause.go.set()
    f.result(5)
    assert took < 1


# ---- a load switched back on after a mode change --------------------------------------------------------------------
@pytest.mark.parametrize("acknowledged", [True, False])
def test_a_load_switched_back_on_after_a_mode_change_is_a_new_on(raw_load, acknowledged):
    b, a = raw_load, raw_load.session()
    b.told(a, b.set_load(a, on=True))
    changed = b.set_load(a, mode="CR", level=50)
    assert b.sim.on_history(LOAD_INPUT) == [True, False, True]
    assert changed.on == ((LOAD_INPUT, 2),)
    if acknowledged:
        b.told(a, changed)
    b.engine.end_session(a, clean=True)
    assert b.sim.is_on(LOAD_INPUT) is acknowledged


# ---- an ON that found the output on already is decided by the same rule ---------------------------------------------
@pytest.mark.parametrize("what", ["deadline", "off", "end"])
@pytest.mark.parametrize("before", ["left on by another", "its own"])
def test_an_on_that_was_on_already_is_not_told_if_it_may_not_be(raw, what, before):
    e = raw.engine
    x, other = raw.session("X"), raw.session("B")
    raw.told(x, raw.on(x))
    if before == "left on by another":
        e.end_session(x, clean=True)
        a = raw.session("A")
    else:
        a = x
    real, late = e._commit, []

    def commit(job, ch):
        if not late:
            if what == "deadline":
                late.append(None)
                job.deadline = time.perf_counter() - 1
            elif what == "off":
                late.append(e.submit_apply(other, None, "CH1", on=False))
            else:
                late.append(e._submit_end(a, clean=True))
        return real(job, ch)
    e._commit = commit
    with pytest.raises(Interrupted):
        raw.on(a, deadline=time.perf_counter() + 30)
    if late[0] is not None:
        late[0].result(5)
    if what == "off":
        assert not raw.sim.is_on("CH1")
    elif before == "its own" and what == "end":         # what it was told before it still knows
        assert raw.sim.on_history("CH1") == [True]


# ---- an ON whose outcome was refused was never told -----------------------------------------------------------------
def test_an_on_that_read_off_says_nothing_is_on(raw):
    a = raw.session()
    raw.sim.ignore(ON1, 1)
    with pytest.raises(VerificationFailed):
        raw.on(a)
    assert [(r.channel, r.outcome) for r in raw.engine.end_session(a, clean=True)] == [("CH1", "unconfirmed")]


# ---- the program in this process ------------------------------------------------------------------------------------
def test_a_local_load_program_acknowledges_what_it_receives(raw_load):
    p = LocalBackend(raw_load.engine, name="A", owns_engine=False)
    p.apply_load(on=True)
    assert p.close() == [] and raw_load.sim.is_on(LOAD_INPUT)


def test_a_local_program_whose_end_came_first_is_told_it_is_not_left_on(raw):
    """Two threads of one program: its end is asked for after the ON was decided, before the call returned."""
    p = LocalBackend(raw.engine, name="A", owns_engine=False)
    e, real, ends = raw.engine, raw.engine.apply, []

    def apply(*a, **kw):
        out = real(*a, **kw)
        ends.append(e._submit_end(p.session, clean=True))
        return out
    e.apply = apply
    with pytest.raises(Interrupted, match="not left on"):
        p.apply("CH1", on=True)
    ends[0].result(5)
    assert not raw.sim.is_on("CH1")


# ---- an ON that was never told --------------------------------------------------------------------------------------
def test_an_on_that_was_not_told_cannot_be_acknowledged(raw):
    a = raw.session("A")
    raw.times_out(a, on=True)                           # switched on, and its caller was not told so
    with pytest.raises(ValueError, match="was not told"):
        raw.engine.acknowledge_on(a, [("CH1", 1)])
    raw.engine.end_session(a, clean=True)
    assert not raw.sim.is_on("CH1")


def test_an_acknowledgement_may_come_late_and_more_than_once(raw):
    a = raw.session("A")
    first = raw.on(a)
    raw.off(a)
    second = raw.on(a)
    for got in (second, first, second, first):
        raw.told(a, got)
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1")


# ---- the end of a program while its ON is still under way -----------------------------------------------------------
def _on_being_read_back(b, a):
    """An ON of `a` that has gone out, and is just being read back."""
    pause = Pause()
    b.sim.hook = lambda cmd, _conn: pause() if cmd == STATE and b.sim.is_on("CH1") else None
    f = b.engine.submit_apply(a, b.auth(a), "CH1", on=True)
    assert pause.inside.wait(5)
    return f, pause.go


@pytest.mark.parametrize("how", ["clean", "kept", "told later"])
def test_an_on_cut_short_after_it_went_out_goes_off_unless_its_program_was_told_later(bench, how):
    """The program was told it was cut short, not that it is on: it did not leave it on."""
    a = bench.session(keep_outputs_on=how == "kept")
    f, go = _on_being_read_back(bench, a)
    stop = bench.engine.submit_apply(bench.session("B"), None, "CH2", on=False)
    go.set()
    assert isinstance(caught(lambda: f.result(5)), Interrupted)
    stop.result(5)
    if how == "told later":
        bench.on(a, renew=True)             # on again, and told so
    bench.engine.end_session(a, clean=how != "kept")
    bench.settle()
    assert bench.sim.is_on("CH1") is (how == "told later"), bench.sim.on_history("CH1")


@pytest.mark.parametrize("told_before", [False, True])
def test_an_on_whose_program_ends_while_it_is_read_back_leaves_only_an_earlier_one(bench, told_before):
    """Where it was on already, nothing went out for it, and the ON before it was told."""
    a = bench.session()
    if told_before:
        bench.on(a)
    f, go = _on_being_read_back(bench, a)
    end = bench.engine._submit_end(a, clean=True)
    go.set()
    caught(lambda: f.result(5))
    end.result(5)
    bench.settle()
    assert bench.sim.on_history("CH1") == ([True] if told_before else [True, False])


@pytest.mark.parametrize("model", ["bench", "load"])
def test_an_output_answered_for_again_after_its_program_ended_is_switched_off_by_the_service(request, model):
    b, is_load = request.getfixturevalue(model), model == "load"
    e, a, s = b.engine, b.session(), b.sim
    ch, state, off = (LOAD_INPUT, LOAD_STATE, LOAD_OFF) if is_load else ("CH1", STATE, OFF1)
    b.set_load(a, on=True) if is_load else b.on(a)
    s.ignore(off, 1)
    s.reply(state, "0" if is_load else "0x00", count=2)     # two false OFFs: its program no longer answers for it
    looks, ends = [], []

    def hook(cmd, _conn):
        if cmd == state:
            looks.append(cmd)
            if len(looks) == 3:                             # it reads ON again: the program ends right then
                ends.append(e._submit_end(a, clean=True))
    s.hook = hook
    out = caught(lambda: b.set_load(a, on=False, mode="CR", level=50) if is_load else b.apply(a, on=False, volts=30))
    assert isinstance(out, UncertainExecution) and ends
    ends[0].result(5)
    s.hook = None
    b.settle()
    view = e.view().output(ch)
    assert e._thread.is_alive() and not s.is_on(ch), (s.on_history(ch), view)
    assert view.state == "off" and not view.needs_off, view
