"""Eleventh review (X1, X2, X8, X10): what proves that an output is off.

* An OFF counts once two reads in a row say so. One false "OFF" from an instrument that ignored the command never
  ends who answers for the output, confirms an OFF, or lets a setting reach a live output.
* An output that reads ON again within `_OFF_HOLDS_S` of a confirmed OFF is switched off again: that OFF did not work
  (nobody can tell that from somebody pressing ON at the front panel in that time, who is overruled too). After that,
  an ON at the front panel is somebody's own doing, and stays.
* What switches several outputs off says what the last read says, not what each read said in its turn.

What the instrument really does is judged from the simulator (`on_history`, `setting`), never from the engine."""
from __future__ import annotations

import threading

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ControlDenied, DsoError, ScopeTimeout, UncertainExecution, VerificationFailed
from metrideck.outputs import engine as engine_module
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

from .test_acknowledged import Raw
from .test_control_and_ends import _catch
from .test_engine import Bench, Clock

OFF1, OFF2, STATE = "OUTPut CH1,OFF", "OUTPut CH2,OFF", "SYSTem:STATus?"
HOLDS = engine_module._OFF_HOLDS_S


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


def _lies_once(b, *, ignored: int = 1) -> None:
    """The next OFF of CH1 is ignored (`ignored` times), and the next state report says that all is off."""
    b.sim.ignore(OFF1, ignored)
    b.sim.reply(STATE, "0x00")


def _settled(b) -> None:
    """Whatever the engine still had to do has been done."""
    b.engine.status(b.session("observer"), measure=False)


def _live_writes(b, ch: str = "CH1") -> list[tuple[str, bool]]:
    """From now on: every setting of `ch` that reaches the instrument, and whether the output was on then."""
    seen: list[tuple[str, bool]] = []
    before = b.sim.hook

    def hook(cmd: str, conn) -> None:
        if cmd.startswith((f"{ch}:VOLTage ", f"{ch}:CURRent ")):
            seen.append((cmd, b.sim.outputs[ch].on))
        if before is not None:
            before(cmd, conn)
    b.sim.hook = hook
    return seen


# ---- two reads in a row -----------------------------------------------------------------------------------------
def test_one_false_off_does_not_confirm_an_off_the_instrument_ignored(bench):
    a = bench.session()
    bench.on(a)
    _lies_once(bench)
    assert bench.engine.apply(a, None, "CH1", on=False).output.state == "off"
    assert bench.sim.on_history("CH1") == [True, False] and bench.writes(OFF1) == 2


def test_an_off_that_is_ignored_throughout_stays_owed_whatever_one_reply_says(bench):
    a = bench.session()
    bench.on(a)
    _lies_once(bench, ignored=20)
    with pytest.raises(VerificationFailed):
        bench.engine.apply(a, None, "CH1", on=False)
    ch1 = bench.engine.view().output("CH1")
    assert ch1.needs_off and ch1.responsible_session == a and ch1.state == "on"


@pytest.mark.parametrize("ch, false", [("CH1", "0x00"), ("CH1", "0x20")])
def test_one_false_off_in_a_look_does_not_end_who_answers_for_it(bench, ch, false):
    a = bench.session()
    bench.on(a)
    bench.on(a, "CH2")
    bench.sim.reply(STATE, false)
    seen = bench.engine.status(bench.session("observer")).output(ch)
    assert (seen.state, seen.responsible_session) == ("on", a)
    bench.engine.end_session(a, clean=False)
    assert not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")


def test_an_output_known_to_be_off_is_asked_twice_before_something_is_changed_for_it():
    """It was off at the last look, and is on now (the front panel): one false OFF does not let the mode change."""
    b = Bench("siglent-sdl1020x")
    try:
        a = b.session()
        b.engine.apply_load(a, b.auth(a), mode="CC", level=0.5)
        b.engine.status(a)
        b.sim.press(LOAD_INPUT, True)
        b.sim.reply(b.engine.profile.state_query(LOAD_INPUT), "0")
        live = []

        def hook(cmd, _conn):
            if "FUNCtion" in cmd and not cmd.endswith("?"):
                live.append(b.sim.load_on)
        b.sim.hook = hook
        b.engine.apply_load(a, b.auth(a), mode="CR", level=10)
        assert live == [False]
    finally:
        b.engine.close()


def test_what_was_known_on_another_connection_does_not_count(bench):
    s = bench.session()
    bench.engine.status(s, measure=False)
    bench.engine.link.drop("the cable")
    bench.sim.press("CH1", True)
    bench.sim.reply(STATE, "0x00")
    assert bench.engine.status(s, measure=False).output("CH1").state == "on"


def test_one_reply_saying_off_after_one_saying_on_is_still_one(bench):
    """CH2 is seen off, so it is asked again, and the second reply is false about CH1."""
    a = bench.session()
    bench.on(a)
    bench.on(a, "CH2")
    bench.engine.status(a, measure=False)
    bench.sim.press("CH2", False)
    replies = iter(["0x10", "0x00"])

    def hook(cmd: str, _conn) -> None:
        reply = next(replies, None) if cmd == STATE else None
        if reply is not None:
            bench.sim.reply(STATE, reply)
    bench.sim.hook = hook
    seen = bench.engine.status(a, measure=False)
    assert (seen.output("CH1").state, seen.output("CH2").state) == ("on", "off")


def test_an_output_that_is_off_is_asked_once_a_look(bench):
    s = bench.session()
    bench.engine.status(s, measure=False)
    before = bench.writes(STATE)
    for _ in range(5):
        bench.engine.status(s, measure=False)
    assert bench.writes(STATE) - before == 5


def test_a_mode_is_not_changed_on_a_live_load_that_once_says_it_is_off():
    b = Bench("siglent-sdl1020x")
    try:
        a = b.session()
        b.engine.apply_load(a, b.auth(a), mode="CC", level=0.5, on=True)
        state = b.engine.profile.state_query(LOAD_INPUT)
        live = []

        def hook(cmd, _conn):
            if "FUNCtion" in cmd and not cmd.endswith("?"):
                live.append(b.sim.load_on)
        b.sim.hook = hook
        b.sim.reply(state, "0")
        b.engine.apply_load(a, b.auth(a), mode="CR", level=10)
        assert live == [False] and b.sim.load_on        # switched off for the change, and on again after it
    finally:
        b.engine.close()


# ---- it reads ON again right after a confirmed OFF ---------------------------------------------------------------
def test_an_output_that_reads_on_again_right_after_its_off_is_switched_off_again(bench):
    a = bench.session()
    bench.on(a)
    bench.engine.apply(a, None, "CH1", on=False)
    bench.clock.sleep(HOLDS - 0.5)
    bench.sim.press("CH1", True)
    bench.engine.status(bench.session("observer"), measure=False)
    _settled(bench)
    assert bench.sim.on_history("CH1") == [True, False, True, False]
    ch1 = bench.engine.view().output("CH1")
    assert (ch1.state, ch1.responsible, ch1.needs_off) == ("off", None, False)
    bench.engine.apply(a, bench.auth(a), "CH1", volts=6)        # and all is as after any confirmed OFF


def test_an_output_switched_on_at_the_front_panel_later_than_that_stays_on(bench):
    a = bench.session()
    bench.on(a)
    bench.engine.apply(a, None, "CH1", on=False)
    bench.clock.sleep(HOLDS + 0.5)
    bench.sim.press("CH1", True)
    _settled(bench)
    _settled(bench)
    assert bench.sim.on_history("CH1") == [True, False, True]
    ch1 = bench.engine.view().output("CH1")
    assert (ch1.state, ch1.responsible, ch1.needs_off) == ("on", None, False)


def test_an_output_nobody_switched_off_is_left_alone(bench):
    """Seen off at the instrument, then on: no OFF of ours, so nothing to send again."""
    a = bench.session()
    bench.on(a)
    bench.sim.press("CH1", False)
    _settled(bench)
    bench.sim.press("CH1", True)
    _settled(bench)
    _settled(bench)
    assert bench.sim.on_history("CH1") == [True, False, True] and bench.writes(OFF1) == 0


@pytest.mark.parametrize("ended", [False, True])
def test_until_that_off_is_confirmed_nobody_changes_anything(bench, ended):
    """Also not the program whose own OFF it was: it was told that the output is off, and it is not."""
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    e.apply(a, None, "CH1", on=False)
    if ended:
        e.end_session(a, clean=True)
    bench.sim.ignore(OFF1, 50)
    bench.sim.press("CH1", True)
    _settled(bench)
    _settled(bench)
    before = bench.sim.setting("CH1")
    for s in ([] if ended else [a]) + [other]:
        with pytest.raises(ControlDenied):
            e.apply(s, bench.auth(s), "CH1", volts=30, renew=True)
    assert bench.sim.setting("CH1") == before
    ch1 = e.view().output("CH1")
    assert ch1.state == "on" and ch1.needs_off
    assert (ch1.responsible, ch1.responsible_session) == ((None, None) if ended else ("A", a))
    e.apply(other, None, "CH2", on=False)               # others may still switch off
    bench.sim._faults.clear()
    e.apply(other, None, "CH1", on=False)
    assert not bench.sim.is_on("CH1") and not e.view().output("CH1").needs_off


def test_the_change_that_finds_it_on_again_is_not_made(bench):
    """A switched CH1 off, and sets it up for later: it is on again. Nothing is set, and it goes off again."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    e.apply(a, None, "CH1", on=False)
    bench.sim.press("CH1", True)
    writes = _live_writes(bench)
    with pytest.raises(DsoError, match="not confirmed"):
        e.apply(a, bench.auth(a), "CH1", volts=30, amps=0.9)
    _settled(bench)
    assert not writes and bench.sim.on_history("CH1") == [True, False, True, False]


def test_a_block_still_knows_it_as_the_on_it_switched_off(bench):
    """The OFF that is sent again does not take either: the cleanup of the block it was switched off in is about it."""
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, None, "CH1", on=False)
    bench.sim.press("CH1", True)
    bench.sim.ignore(OFF1, 4)                           # both attempts of the engine's own, each sent twice
    e.apply(other, None, "CH2", on=False)
    _settled(bench)
    assert bench.sim.is_on("CH1")
    e.finish_preserve(a, h, normal=True)
    assert not bench.sim.is_on("CH1")


def test_that_owed_off_is_on_record(bench):
    r = Raw()
    try:
        a = r.session()
        r.apply(a, on=True)
        r.apply(a, on=False)
        r.sim.ignore(OFF1, 50)
        r.sim.press("CH1", True)
        r.engine.status(r.session("observer"), measure=False)
        r.engine.status(r.session("observer"), measure=False)
        assert [(x["channel"], x["needs_off"]) for x in r.records[-1]] == [("CH1", True)]
    finally:
        r.engine.close()


def test_and_that_at_once_not_only_when_the_look_that_found_it_is_over():
    """A service that dies in the rest of that look knows of it when it is back."""
    b = Raw()
    try:
        a = b.session()
        b.told(a, b.apply(a, on=True))
        b.apply(a, on=False)
        b.sim.press("CH1", True)
        at_next = []
        b.sim.hook = lambda cmd, _conn: at_next.append(b.records[-1]) if cmd == "CH1:VOLTage?" else None
        b.engine.status(b.session("observer"))
        assert [(r["channel"], r["needs_off"]) for r in at_next[0]] == [("CH1", True)]
    finally:
        b.engine.close()


@pytest.mark.parametrize("really", [True, False], ids=["it is on", "that reply was wrong"])
def test_one_reply_that_it_is_on_again_is_enough_to_send_its_off_again(bench, really):
    """The next reply is lost, so nothing is proven. But it was to be off, and OFF does no harm where it is. No setting
    reaches it before that."""
    e, a = bench.engine, bench.session()
    bench.on(a)
    e.apply(a, bench.auth(a), "CH1", on=False)
    if really:
        bench.sim.press("CH1", True)
    else:
        bench.sim.reply(STATE, "0x10")
    asked = []

    def lost(cmd, _conn):
        if cmd == STATE:
            asked.append(cmd)
            if len(asked) == 2:
                bench.sim.fail(STATE, when="reply", exc=ScopeTimeout("no answer"))
    bench.sim.hook = lost
    assert isinstance(_catch(lambda: e.apply(a, bench.auth(a), "CH1", on=True)), DsoError)
    assert len(asked) >= 2
    live = _live_writes(bench)
    _catch(lambda: e.apply(a, bench.auth(a), "CH1", volts=4))
    assert not [cmd for cmd, on in live if on]
    _settled(bench)
    assert bench.writes(OFF1) == 2 and not bench.sim.is_on("CH1")
    e.apply(a, bench.auth(a), "CH1", volts=3)       # nothing is owed any more
    assert bench.sim.setting("CH1")[0] == 3


def test_nor_is_it_left_on_when_the_on_that_found_it_on_again_is_cut_short(bench):
    """Its program asks for ON, and the last look before that finds the output on again. Its program has stopped waiting
    by then, so that ON is not done: nobody was told that the output is on, and it is to be off."""
    e, a = bench.engine, bench.session()
    bench.on(a)
    e.apply(a, bench.auth(a), "CH1", on=False)
    bench.sim.press("CH1", True)
    asked, gave_up = [], threading.Event()

    def slow(cmd, _conn):
        if cmd == STATE:
            asked.append(cmd)
            if len(asked) == 2:
                gave_up.wait(10)
    bench.sim.hook = slow
    assert isinstance(_catch(lambda: e.apply(a, bench.auth(a), "CH1", on=True, timeout=0.1)), DsoError)
    live = _live_writes(bench)
    gave_up.set()
    _catch(lambda: e.apply(a, bench.auth(a), "CH1", volts=4))
    assert len(asked) >= 2 and not [cmd for cmd, on in live if on]
    e.end_session(a, clean=True)
    assert not bench.sim.is_on("CH1")


def test_a_change_of_mode_does_not_switch_a_load_on_again_that_was_to_be_off():
    """It came back on right after its OFF was confirmed, and its program changes the mode: that switches the input off
    first, and on again after it where it had been on. It was to be off."""
    b = Bench("siglent-sdl1020x")
    try:
        e, a = b.engine, b.session()
        e.apply_load(a, b.auth(a), mode="CC", level=0.5, on=True)
        e.apply_load(a, None, on=False)
        b.sim.press(LOAD_INPUT, True)
        assert e.apply_load(a, b.auth(a), mode="CR", level=10).output.state == "off"
        assert b.sim.load_mode == "CR" and b.sim.on_history(LOAD_INPUT) == [True, False, True, False]
    finally:
        b.engine.close()


@pytest.mark.parametrize("who", ["itself", "another"])
def test_an_on_that_was_asked_for_right_after_an_off_is_not_undone(bench, who):
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    e.apply(a, None, "CH1", on=False)
    if who == "another":
        e.end_session(a, clean=True)
        a = other
    bench.on(a)
    e.end_session(a, clean=True)                        # told, so it stays on, and nobody answers for it
    _settled(bench)
    _settled(bench)
    assert bench.sim.on_history("CH1") == [True, False, True]


def test_an_on_refused_at_its_last_check_does_not_forget_the_off_before_it(bench):
    """An ON that is reserved and then not sent leaves things as they were, also that the OFF was just confirmed."""
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    e.apply(a, None, "CH1", on=False)
    real = e._sync_obligations

    def refused():
        e._sync_obligations = real
        real()
        e.submit_apply(other, None, "CH2", on=False)
    e._sync_obligations = refused
    assert isinstance(_catch(lambda: bench.on(a)), DsoError)
    assert bench.writes("OUTPut CH1,ON") == 1
    bench.sim.press("CH1", True)
    _settled(bench)
    _settled(bench)
    assert not bench.sim.is_on("CH1")


# ---- several outputs switched off: what is said agrees with the last read -----------------------------------------
def _end(b, a):
    return b.engine.end_session(a, clean=False)


def _override(b, a):
    return b.engine.override(b.session("B"), expected_controller=a, expected_epoch=b.engine.view().epoch).results


def _safe_state(b, _a):
    return b.engine.safe_state(b.session("B")).results


PASSES = {"end": _end, "override": _override, "safe-state": _safe_state}


def _back_and_ignored(b, back: list) -> None:
    """CH1 is on again when CH2 is read back after its OFF, and no OFF takes from then on."""
    def hook(cmd, _conn):
        if cmd == STATE and b.writes(OFF2) and not back and b.engine._outputs["CH1"].state is False:
            back.append(cmd)
            b.sim.press("CH1", True)
            b.sim.ignore(OFF1, 50)
    b.sim.hook = hook


def test_a_stale_blocks_cleanup_says_what_the_last_read_says(bench):
    e, a, back = bench.engine, bench.session("A"), []
    h = e.begin_preserve(a, bench.auth(a))
    bench.on(a)
    bench.on(a, "CH2")
    e.apply(bench.session("B"), None, "CH3", on=False)
    _back_and_ignored(bench, back)
    errors = e.finish_preserve(a, h, normal=True).errors
    assert back and any(line.startswith("CH1") and "may still be ON" in line for line in errors), errors


def test_a_block_that_failed_says_what_the_last_read_says(bench):
    e, a, back = bench.engine, bench.session("A"), []
    h = e.begin_preserve(a, bench.auth(a))
    bench.on(a)
    bench.on(a, "CH2")
    _back_and_ignored(bench, back)
    errors = e.finish_preserve(a, h, normal=False).errors
    assert back and any(line.startswith("CH1") for line in errors), errors


def test_a_recovery_says_what_the_last_read_says(caplog):
    profile = Bench().profile
    sim, clock = SimInstrument(profile), Clock()
    sim.press("CH1", True)
    sim.press("CH2", True)
    e, back = None, []

    def hook(cmd, _conn):
        offs = [ev for ev in sim.trace if ev.kind == "recv" and ev.detail == OFF2]
        if cmd == STATE and offs and not back and not sim.outputs["CH1"].on:
            back.append(cmd)
            sim.press("CH1", True)
            sim.ignore(OFF1, 50)
    sim.hook = hook
    e = OutputEngine(compiled(profile), sim.connect, instrument_id="bench", clock=clock, sleep=clock.sleep,
                     inherited=[{"channel": "CH1", "session": "x"}, {"channel": "CH2", "session": "x"}])
    try:
        said = []
        e.add_listener(lambda v: said.append(v.error))
        e.query(e.open_session("observer"), "*IDN?")
        assert back and any("CH1 may still be ON" in (s or "") for s in [*said, e.view().error])
        assert e.view().output("CH1").needs_off
        said = [r.getMessage() for r in caplog.records if "after the restart" in r.getMessage()]
        assert said and all("CH1 failed" in line for line in said), said
    finally:
        e.close()


def _switch_each_other_on(b) -> None:
    """Whichever of CH1 and CH2 has just been switched off, the other one is on again at the next look."""
    turn: list[str] = []

    def hook(cmd, _conn):
        if cmd.startswith("OUTPut "):
            turn.append(cmd[7:10])
        elif cmd == STATE and turn and turn[-1] in ("CH1", "CH2"):
            other = "CH1" if turn[-1] == "CH2" else "CH2"
            if b.engine._outputs[other].state is False:
                b.sim.press(other, True)
    b.sim.hook = hook


def test_two_that_come_back_in_turn_are_not_both_confirmed(bench):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.on(a, "CH2")
    _switch_each_other_on(bench)
    assert "failed" in {r.outcome for r in e.end_session(a, clean=False)}


def test_an_output_that_keeps_coming_back_is_not_switched_off_without_end(bench):
    """Everything else still gets its turn, and what is still on stays owed."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.on(a, "CH2")
    _switch_each_other_on(bench)
    e.end_session(a, clean=False)
    e.status(bench.session("B"), measure=False, timeout=10)
    on = [ch for ch in ("CH1", "CH2") if bench.sim.is_on(ch)]
    assert on and all(e._outputs[ch].needs_off for ch in on)
    sent = bench.writes(OFF1) + bench.writes(OFF2)
    for _ in range(5):
        e.status(bench.session("B"), measure=False, timeout=10)
    assert bench.writes(OFF1) + bench.writes(OFF2) == sent <= 40
    bench.sim.hook = None
    assert not e.safe_state(bench.session("B")).failed
    assert not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")


def test_nor_by_offs_with_settings_that_find_it_on_again(bench):
    """Each explicit OFF goes out, however often it is asked for. What the engine adds by itself has one limit."""
    e, a, real, most = bench.engine, bench.session("A"), bench.engine._live, engine_module._AGAIN_AT_MOST
    bench.on(a)

    def live(ch):
        bench.sim.press("CH1", True)
        return real(ch)
    said = []
    for _ in range(most + 1):
        e._live = live
        said.append(str(_catch(lambda: e.apply(a, bench.auth(a), "CH1", on=False, volts=30))))
        e._live = real
        _settled(bench)
    assert bench.writes(OFF1) == most + 1 + most
    assert all("OFF is sent again" in line for line in said[:most])
    assert "OFF is not sent again by itself" in said[most], said
    assert bench.sim.is_on("CH1") and e.view().output("CH1").needs_off
    e.apply(a, None, "CH1", on=False)
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 5


def test_one_that_came_back_long_ago_is_sent_off_again(bench):
    e, a = bench.engine, bench.session("A")
    for _ in range(engine_module._AGAIN_AT_MOST + 2):
        bench.on(a)
        e.apply(a, None, "CH1", on=False)
        bench.sim.press("CH1", True)
        _settled(bench)
        _settled(bench)
        assert not bench.sim.is_on("CH1")
        bench.clock.sleep(engine_module._AGAIN_WITHIN_S)


@pytest.mark.parametrize("name", PASSES)
@pytest.mark.parametrize("later", [0.0, HOLDS + 1])
def test_an_output_that_reads_on_again_while_the_others_go_off_is_switched_off_again(bench, name, later):
    """CH1 is confirmed off, and is on again when CH2 is read back (the reply shows both), however long that took."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.on(a, "CH2")
    offs = []

    def hook(cmd, _conn):
        if cmd == OFF2:
            offs.append(cmd)
        if cmd == STATE and offs and not bench.sim.outputs["CH1"].on and "back" not in offs:
            if e._outputs["CH1"].state is False:        # it has been confirmed off
                offs.append("back")
                bench.clock.now += later
                bench.sim.press("CH1", True)
    bench.sim.hook = hook
    results = {r.channel: r.outcome for r in PASSES[name](bench, a)}
    assert "back" in offs
    assert results["CH1"] == results["CH2"] == "confirmed"
    assert not bench.sim.is_on("CH1") and not bench.sim.is_on("CH2")
    assert not e.view().output("CH1").needs_off


@pytest.mark.parametrize("name", PASSES)
def test_one_that_stays_on_after_that_is_said_to_have_failed(bench, name):
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.on(a, "CH2")
    back = []

    def hook(cmd, _conn):
        if cmd == STATE and bench.writes(OFF2) and not back and e._outputs["CH1"].state is False:
            back.append(cmd)
            bench.sim.press("CH1", True)
            bench.sim.ignore(OFF1, 50)
    bench.sim.hook = hook
    results = {r.channel: r.outcome for r in PASSES[name](bench, a)}
    assert back and results["CH1"] == "failed" and results["CH2"] == "confirmed"
    ch1 = e.view().output("CH1")
    assert bench.sim.is_on("CH1") and ch1.needs_off


@pytest.mark.parametrize("name", PASSES)
def test_nor_is_it_said_to_be_off_if_nothing_was_heard_after_the_reply_that_showed_it(bench, name):
    """One reply says that CH1 is on again, which is true, and the ones after that get lost: its OFF is owed from that
    reply on, so it is not said to be confirmed."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.on(a, "CH2")
    asked = []

    def hook(cmd, _conn):
        if cmd == STATE and bench.writes(OFF2) and (asked or e._outputs["CH1"].state is False):
            asked.append(cmd)
            if len(asked) == 1:
                bench.sim.press("CH1", True)
                bench.sim.ignore(OFF1, 50)
            elif len(asked) <= 3:
                bench.sim.fail(cmd, when="reply", exc=ScopeTimeout("no answer"))
    bench.sim.hook = hook
    results = {r.channel: r.outcome for r in PASSES[name](bench, a)}
    assert len(asked) >= 3 and bench.sim.is_on("CH1") and e.view().output("CH1").needs_off
    assert results["CH1"] == "failed"


@pytest.mark.parametrize("clean", [True, False])
def test_an_end_does_not_confirm_an_output_its_last_read_shows_on(clean):
    """X10."""
    r = Raw()
    try:
        a = r.session(keep_outputs_on=True)
        r.apply(a, on=True)
        r.apply(a, "CH2", on=True)                      # neither acknowledged
        _lies_once(r)
        results = r.engine.end_session(a, clean=clean)
        assert [x.outcome for x in results] == ["confirmed", "confirmed"]
        assert not r.sim.is_on("CH1") and not r.sim.is_on("CH2") and r.records[-1] == []
    finally:
        r.engine.close()


# ---- X1: a restoration --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("off_in_block", [False, True])
@pytest.mark.parametrize("fault", ["one-false-reply", "comes-back"])
def test_a_restoration_changes_no_setting_of_an_output_that_is_on(bench, off_in_block, fault):
    e, a = bench.engine, bench.session("A")
    bench.on(a, volts=30)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=5)
    if off_in_block:
        bench.sim.ignore(OFF1, 2)
        assert isinstance(_catch(lambda: e.apply(a, bench.auth(a), "CH1", on=False)), VerificationFailed)
    done = []

    def hook(cmd, _conn):
        if fault == "one-false-reply" and cmd == OFF1 and not done:
            done.append(cmd)
            _lies_once(bench)
        elif fault == "comes-back" and cmd == OFF2 and not done:
            done.append(cmd)
            bench.sim.press("CH1", True)
    bench.sim.hook = hook
    writes = _live_writes(bench)
    report = e.finish_preserve(a, h, normal=True)
    assert done and writes and not [w for w in writes if w[1]], writes
    assert not report.errors and bench.sim.setting("CH1")[0] == 30
    assert bench.sim.is_on("CH1") is not off_in_block
    e.end_session(a, clean=True)
    assert bench.sim.is_on("CH1") is not off_in_block


def test_an_output_that_comes_on_while_another_is_restored_gets_no_settings_either(bench):
    e, a = bench.engine, bench.session("A")
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=6)
    e.apply(a, bench.auth(a), "CH2", volts=6)
    writes: list[tuple[str, bool]] = []

    def hook(cmd, _conn):
        if cmd == "CH1:VOLTage 5.0000":
            bench.sim.press("CH2", True)
        elif cmd.startswith("CH2:VOLTage "):
            writes.append((cmd, bench.sim.outputs["CH2"].on))
    bench.sim.hook = hook
    assert not e.finish_preserve(a, h, normal=True).errors
    assert writes and not [w for w in writes if w[1]], writes
    assert bench.sim.on_history("CH2") == [True, False] and bench.sim.setting("CH2")[0] == 5


@pytest.mark.parametrize("off_in_block", [False, True])
def test_a_restoration_says_so_if_an_output_comes_back_on_and_stays_on(bench, off_in_block):
    e, a = bench.engine, bench.session("A")
    bench.on(a, volts=30)
    h = e.begin_preserve(a, bench.auth(a))
    e.apply(a, bench.auth(a), "CH1", volts=5)
    if off_in_block:
        e.apply(a, bench.auth(a), "CH1", on=False)

    def hook(cmd, _conn):
        if cmd == OFF2:
            bench.sim.hook = None
            bench.sim.press("CH1", True)
            bench.sim.ignore(OFF1, 50)
    bench.sim.hook = hook
    report = e.finish_preserve(a, h, normal=True)
    assert any(line.startswith("CH1") for line in report.errors), report
    assert not [n for n in report.notes if "stays off" in n]
    assert bench.sim.setting("CH1")[0] == 5 and e.view().output("CH1").needs_off


@pytest.mark.parametrize("ignored", [0, 50])
def test_a_restoration_does_not_report_done_with_an_output_back_on(bench, ignored):
    """CH1 was off before the block and is off again; while CH2 is switched back on, CH1 comes on."""
    e, a = bench.engine, bench.session("A")
    bench.on(a, "CH2")
    h = e.begin_preserve(a, bench.auth(a))
    bench.on(a)

    def hook(cmd, _conn):
        if cmd == "OUTPut CH2,ON":
            bench.sim.hook = None
            bench.sim.press("CH1", True)
            bench.sim.ignore(OFF1, ignored)
    bench.sim.hook = hook
    report = e.finish_preserve(a, h, normal=True)
    if ignored:
        assert any(line.startswith("CH1") for line in report.errors), report
        assert e.view().output("CH1").needs_off
    else:
        assert not report.errors and bench.sim.is_on("CH2") and not bench.sim.is_on("CH1")


# ---- X2: an OFF and an Override at the same time ------------------------------------------------------------------
@pytest.mark.parametrize("first", ["its own OFF", "the override"])
def test_an_overrides_off_binds_the_program_it_was_taken_from_whatever_else_asked_for_it(bench, first):
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    taken: list = []
    admitted = threading.Event()
    e.add_listener(lambda v: admitted.set() if v.controller is None else None)

    def take() -> None:
        taken.append(e.override(other, expected_controller=a, expected_epoch=e.view().epoch))
    t = threading.Thread(target=take)

    def meanwhile() -> None:
        if first == "its own OFF":
            t.start()
            assert admitted.wait(5)
        else:
            e.submit_apply(a, None, "CH1", on=False)
        bench.sim.reply(STATE, "0x00")
    bench.at(OFF1, meanwhile)
    bench.sim.ignore(OFF1, 50)
    if first == "its own OFF":
        assert isinstance(_catch(lambda: e.apply(a, bench.auth(a), "CH1", on=False, volts=6)), DsoError)
    else:
        t.start()
    t.join(10)
    _settled(bench)
    assert not taken[0].granted and taken[0].open == ("CH1",)
    with pytest.raises(ControlDenied):
        e.apply(a, bench.auth(a), "CH1", volts=30, renew=True)
    assert bench.sim.setting("CH1")[0] == 5 and bench.sim.is_on("CH1")


def test_an_imposed_off_binds_everybody_also_where_a_personal_one_is_already_owed(bench):
    """However the personal demand got there: whoever imposes an OFF when it runs makes it everybody's."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    bench.sim.ignore(OFF1, 2)
    assert isinstance(_catch(lambda: e.apply(a, None, "CH1", on=False)), VerificationFailed)
    assert e._outputs["CH1"].off.exempt == a
    bench.sim.ignore(OFF1, 50)
    other = bench.session("B")
    job = engine_module._Job(engine_module.OFF, "override", lambda _j: e._switch_off_verified("CH1"), None, other)
    assert e._submit(job).result(10).outcome == "failed"
    assert e._outputs["CH1"].off.exempt is None


# ---- X8: a bare OFF in a block that ends up stale -----------------------------------------------------------------
@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("fault", ["one-false-reply", "comes-back"])
def test_a_bare_off_in_a_block_that_did_not_take_is_sent_again(bench, before, fault):
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    if before:
        bench.on(a)
    h = e.begin_preserve(a, bench.auth(a))
    if not before:
        bench.on(a)
    if fault == "one-false-reply":
        _lies_once(bench)
    e.apply(a, None, "CH1", on=False)
    if fault == "comes-back":
        bench.sim.press("CH1", True)
    e.apply(other, None, "CH2", on=False)
    e.finish_preserve(a, h, normal=True)
    e.end_session(a, clean=True)
    _settled(bench)
    assert not bench.sim.is_on("CH1")


@pytest.mark.parametrize("later", [0.0, HOLDS + 1])
def test_settings_that_follow_an_off_are_not_written_if_the_output_is_on_again(bench, later):
    """An OFF with settings: the output comes back on after its OFF was confirmed. Nothing is written, it says so, and
    the OFF goes out again by itself, however long the instrument took in between."""
    e, a = bench.engine, bench.session("A")
    bench.on(a)
    writes = _live_writes(bench)
    real = e._live

    def live(ch):
        e._live = real
        bench.clock.now += later
        bench.sim.press("CH1", True)
        return real(ch)
    e._live = live
    with pytest.raises(UncertainExecution, match="ON again"):
        e.apply(a, bench.auth(a), "CH1", on=False, volts=30)
    _settled(bench)
    assert not writes and bench.sim.setting("CH1")[0] == 5
    assert bench.sim.on_history("CH1") == [True, False, True, False]
