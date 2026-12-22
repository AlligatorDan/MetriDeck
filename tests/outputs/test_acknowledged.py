"""Tenth review: an ON stays on after its program only if the program acknowledged that very ON (V1, V3, V6). The
engine presumes nothing: what it returned, or what a caller waited for, is not acknowledged by that."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import Interrupted, UncertainExecution, VerificationFailed
from metrideck.outputs import engine as engine_module
from metrideck.outputs.driver import LocalBackend
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

from .test_control_and_ends import _catch
from .test_engine import Clock

ENDS = [pytest.param(False, True, id="clean"), pytest.param(True, False, id="kept"),
        pytest.param(True, True, id="clean-kept")]       # keep_outputs_on, clean: the ends that leave things on


class Raw:
    """The engine alone: nobody acknowledges anything unless a test does."""

    def __init__(self, model: str = "siglent-spd3303x") -> None:
        self.profile = REGISTRY.get(model).profile
        self.sim = SimInstrument(self.profile)
        self.clock = Clock()
        self.records: list[list[dict]] = []
        self.engine = OutputEngine(compiled(self.profile), self.sim.connect, instrument_id="bench", clock=self.clock,
                                   sleep=self.clock.sleep, on_state=lambda rs, _latch: self.records.append(rs))

    def session(self, name: str = "A", **kw) -> str:
        return self.engine.open_session(name, pid=1, **kw)

    def apply(self, session: str, ch: str = "CH1", **kw):
        return self.engine.apply(session, self.engine.auth(session), ch, **kw)

    def told(self, session: str, result) -> None:
        self.engine.acknowledge_on(session, result.on)

    def times_out(self, session: str, **kw) -> None:
        """A change that is done, whose caller stops waiting just before that is decided."""
        e, inside, go, real = self.engine, threading.Event(), threading.Event(), self.engine._commit

        def held(job, ch):
            inside.set()
            assert go.wait(5)
            return real(job, ch)
        e._commit = held
        try:
            out = _catch(lambda: self.apply(session, timeout=0.05, **kw))
            assert inside.is_set() and isinstance(out, UncertainExecution), out
        finally:
            go.set()
            e._commit = real
        e.status(self.session("observer"))


@pytest.fixture
def raw():
    b = Raw()
    yield b
    b.engine.close()


@pytest.fixture
def load():
    b = Raw("siglent-sdl1020x")
    yield b
    b.engine.close()


# ---- the rule --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("keep, clean", ENDS)
def test_an_on_its_program_did_not_acknowledge_goes_off_at_every_end(raw, keep, clean):
    a = raw.session(keep_outputs_on=keep)
    assert raw.apply(a, on=True).on == (("CH1", 1),)
    results = raw.engine.end_session(a, clean=clean)
    assert [(r.channel, r.outcome) for r in results] == [("CH1", "confirmed")]
    assert not raw.sim.is_on("CH1") and raw.records[-1] == []


@pytest.mark.parametrize("keep, clean", ENDS)
def test_an_on_its_program_acknowledged_is_left_on(raw, keep, clean):
    a = raw.session(keep_outputs_on=keep)
    raw.told(a, raw.apply(a, on=True))
    assert raw.engine.end_session(a, clean=clean) == []
    assert raw.sim.is_on("CH1") and raw.records[-1] == []


@pytest.mark.parametrize("keep, clean", ENDS)
def test_one_with_an_earlier_on_still_in_doubt_goes_off_acknowledged_or_not(raw, keep, clean):
    """The link failed with the first ON on its way. The second found the output on, and was acknowledged; the first
    may still arrive, also after somebody switched it off, so somebody has to answer for it."""
    a = raw.session(keep_outputs_on=keep)
    raw.sim.fail("OUTPut CH1,ON", when="after", exc=OSError("gone"))
    with pytest.raises(UncertainExecution):
        raw.apply(a, on=True)
    raw.told(a, raw.apply(a, on=True))
    assert raw.sim.on_history("CH1") == [True] and raw.engine.view().output("CH1").uncertain
    assert [r.channel for r in raw.engine.end_session(a, clean=clean)] == ["CH1"]
    assert not raw.sim.is_on("CH1")


def test_acknowledged_or_not_an_abnormal_end_switches_off(raw):
    a = raw.session()
    raw.told(a, raw.apply(a, on=True))
    raw.engine.end_session(a, clean=False)
    assert not raw.sim.is_on("CH1")


# ---- V1: a later request that its caller did not hear the end of changes nothing about that --------------------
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
    again = raw.apply(a, on=True)                       # it reads ON already: nothing is sent, and that is told
    assert again.on == (("CH1", 1),) and raw.sim.on_history("CH1") == [True]
    raw.told(a, again)
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1")


# ---- it is about one ON, of one program -------------------------------------------------------------------------
def test_an_earlier_ons_acknowledgement_says_nothing_of_a_later_one(raw):
    a = raw.session()
    first = raw.apply(a, on=True)
    raw.told(a, first)
    raw.apply(a, on=False)
    assert raw.apply(a, on=True).on == (("CH1", 2),)
    raw.told(a, first)                                  # again, late
    raw.engine.end_session(a, clean=True)
    assert raw.sim.on_history("CH1") == [True, False, True, False]


def test_a_late_acknowledgement_does_not_undo_a_newer_one(raw):
    a = raw.session()
    first = raw.apply(a, on=True)
    raw.apply(a, on=False)
    raw.told(a, raw.apply(a, on=True))
    raw.told(a, first)
    raw.engine.end_session(a, clean=True)
    assert raw.sim.is_on("CH1")


def test_what_can_be_acknowledged_does_not_grow_without_end(raw, monkeypatch):
    """A program that switches all day: only its latest ONs can still be acknowledged."""
    monkeypatch.setattr(engine_module, "_IDS_KEPT", 3)
    a = raw.session()
    answers = []
    for _ in range(6):
        answers.append(raw.apply(a, on=True))
        raw.apply(a, on=False)
    answers.append(raw.apply(a, on=True))
    assert isinstance(_catch(lambda: raw.told(a, answers[0])), ValueError)
    raw.told(a, answers[-2])
    raw.told(a, answers[-1])
    assert len(raw.engine._sessions[a].offered) == 3
    assert raw.engine.end_session(a, clean=True) == [] and raw.sim.is_on("CH1")


def test_one_program_cannot_acknowledge_anothers_on(raw):
    a, other = raw.session("A"), raw.session("B")
    result = raw.apply(a, on=True)
    with pytest.raises(ValueError, match="was not told"):
        raw.told(other, result)
    raw.engine.end_session(a, clean=True)
    assert not raw.sim.is_on("CH1")


@pytest.mark.parametrize("bad", [("CH9", 1), ("CH1", 0), ("CH1", 2), ("CH1", True), ("CH1", -1), ("CH1", "1"),
                                 ("CH1", 1.0), ("CH1", None)])
def test_what_is_not_an_on_of_the_engine_is_not_taken_and_changes_nothing(raw, bad):
    a = raw.session()
    raw.apply(a, on=True)
    with pytest.raises(ValueError):
        raw.engine.acknowledge_on(a, [("CH1", 1), bad])
    raw.engine.end_session(a, clean=True)
    assert not raw.sim.is_on("CH1")


def test_a_program_that_has_ended_is_told_that_it_is_not_left_on(raw):
    a = raw.session()
    result = raw.apply(a, on=True)
    raw.engine.end_session(a, clean=True)
    with pytest.raises(Interrupted, match="not left on"):
        raw.told(a, result)


def test_a_duplicate_answer_says_the_same_on(raw):
    a = raw.session()
    first = raw.apply(a, on=True, op_id="x")
    again = raw.engine.apply(a, first.auth, "CH1", on=True, op_id="x")
    assert again.duplicate and again.on == first.on


def test_an_acknowledgement_waits_for_nothing(raw):
    """Not for the job running now, nor for a write on its way."""
    a = raw.session()
    result = raw.apply(a, on=True)
    entered, go = threading.Event(), threading.Event()

    def hold(_cmd, _conn):
        entered.set()
        go.wait(5)
    raw.sim.hook = hold
    f = raw.engine.submit_apply(a, raw.engine.auth(a), "CH1", volts=6)
    try:
        assert entered.wait(5)
        t0 = time.perf_counter()
        raw.told(a, result)
        assert time.perf_counter() - t0 < 1
    finally:
        raw.sim.hook = None
        go.set()
    f.result(5)


# ---- V3: a restoration ----------------------------------------------------------------------------------------
def test_a_restoration_acknowledged_is_left_on_whatever_was_not_told_before_it(raw):
    a, e = raw.session(), raw.engine
    raw.times_out(a, on=True)                           # gen 1, never told
    h = e.begin_preserve(a, e.auth(a))
    raw.apply(a, "CH2", volts=6)
    report = e.finish_preserve(a, h, normal=True)
    assert not report.errors and report.on == (("CH1", 2),)
    raw.told(a, report)
    e.end_session(a, clean=True)
    assert raw.sim.on_history("CH1") == [True, False, True]


@pytest.mark.parametrize("keep, clean", ENDS)
def test_a_restoration_not_acknowledged_goes_off(raw, keep, clean):
    """The ON before the block was acknowledged; the one of the restoration was not."""
    a, e = raw.session(keep_outputs_on=keep), raw.engine
    raw.told(a, raw.apply(a, on=True))
    h = e.begin_preserve(a, e.auth(a))
    raw.apply(a, "CH2", volts=6)
    assert e.finish_preserve(a, h, normal=True).on
    e.end_session(a, clean=clean)
    assert not raw.sim.is_on("CH1")


def test_a_block_that_changed_nothing_leaves_the_on_before_it_as_told_as_it_was(raw):
    a, e = raw.session(), raw.engine
    raw.told(a, raw.apply(a, on=True))
    h = e.begin_preserve(a, e.auth(a))
    assert e.finish_preserve(a, h, normal=True).on == ()
    e.end_session(a, clean=True)
    assert raw.sim.on_history("CH1") == [True]


@pytest.mark.parametrize("keep, clean", ENDS)
def test_an_end_before_its_restoration_did_anything_switches_off_what_that_was_about(raw, keep, clean):
    """On since before the block, and acknowledged, but the block changed its settings and nothing put them back."""
    a, e, ends = raw.session(keep_outputs_on=keep), raw.engine, []
    raw.told(a, raw.apply(a, on=True))
    h = e.begin_preserve(a, e.auth(a))
    raw.apply(a, volts=6)

    def end(_cmd, _conn):
        raw.sim.hook = None
        ends.append(e._submit_end(a, clean=clean))
    raw.sim.hook = end                                  # at the first thing the restoration reads
    assert e.finish_preserve(a, h, normal=True).errors
    assert [(r.channel, r.outcome) for r in ends[0].result(5)] == [("CH1", "confirmed")]
    assert raw.sim.on_history("CH1") == [True, False] and raw.sim.setting("CH1")[0] == 6


def test_a_restoration_with_errors_tells_of_no_on(raw):
    a, e, s = raw.session(), raw.engine, raw.sim
    for ch in ("CH1", "CH2"):
        raw.told(a, raw.apply(a, ch, on=True))
    h = e.begin_preserve(a, e.auth(a))
    raw.apply(a, volts=6)

    def arm(cmd, _conn):
        if cmd == "OUTPut CH1,ON":
            s.hook = None
            s.ignore("OUTPut CH1,OFF", 10)
            s.ignore("OUTPut CH2,ON", 1)
    s.hook = arm
    report = e.finish_preserve(a, h, normal=True)
    assert report.errors and report.on == ()


# ---- a load switched back on after a mode change ----------------------------------------------------------------
@pytest.mark.parametrize("acknowledged", [True, False])
def test_a_load_switched_back_on_after_a_mode_change_is_a_new_on(load, acknowledged):
    a, e = load.session(), load.engine
    load.told(a, e.apply_load(a, e.auth(a), on=True))
    changed = e.apply_load(a, e.auth(a), mode="CR", level=50)
    assert load.sim.on_history(LOAD_INPUT) == [True, False, True]
    assert changed.on == ((LOAD_INPUT, 2),)
    if acknowledged:
        load.told(a, changed)
    e.end_session(a, clean=True)
    assert load.sim.is_on(LOAD_INPUT) is acknowledged


# ---- an ON that found the output on already is decided by the same rule -------------------------------------------
@pytest.mark.parametrize("what", ["deadline", "off", "end"])
@pytest.mark.parametrize("before", ["left on by another", "its own"])
def test_an_on_that_was_on_already_is_not_told_if_it_may_not_be(raw, what, before):
    e = raw.engine
    x, other = raw.session("X"), raw.session("B")
    raw.told(x, raw.apply(x, on=True))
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
        raw.apply(a, on=True, deadline=time.perf_counter() + 30)
    if late[0] is not None:
        late[0].result(5)
    if what == "off":
        assert not raw.sim.is_on("CH1")
    elif before == "its own" and what == "end":         # what it was told before it still knows
        assert raw.sim.on_history("CH1") == [True]


# ---- an ON whose outcome was refused was never told ---------------------------------------------------------------
def test_an_on_that_read_off_says_nothing_is_on(raw):
    a = raw.session()
    raw.sim.ignore("OUTPut CH1,ON", 1)
    with pytest.raises(VerificationFailed):
        raw.apply(a, on=True)
    assert [(r.channel, r.outcome) for r in raw.engine.end_session(a, clean=True)] == [("CH1", "unconfirmed")]


# ---- the program in this process ----------------------------------------------------------------------------------
def test_a_local_program_acknowledges_what_it_receives(raw):
    p = LocalBackend(raw.engine, name="A", owns_engine=False)
    p.apply("CH1", on=True)
    h = p.begin_preserve()
    p.apply("CH2", volts=6)
    assert not p.finish_preserve(h, normal=True).errors
    assert p.close() == [] and raw.sim.is_on("CH1")


def test_a_local_load_program_acknowledges_what_it_receives(load):
    p = LocalBackend(load.engine, name="A", owns_engine=False)
    p.apply_load(on=True)
    assert p.close() == [] and load.sim.is_on(LOAD_INPUT)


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
