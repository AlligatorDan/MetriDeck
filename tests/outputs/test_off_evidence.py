"""What proves that an output is off, and what follows an OFF.

* An OFF counts once two reads in a row say so. One false "OFF" from an instrument that ignored the command never
  ends who answers for the output, confirms an OFF, or lets a setting reach a live output.
* An output that reads ON again within `_OFF_HOLDS_S` of a confirmed OFF is switched off again: that OFF did not work
  (nobody can tell that from somebody pressing ON at the front panel in that time, who is overruled too). In that time
  one reply is never enough, and what counts is when the output was first heard to be on again. After that, an ON at
  the front panel is somebody's own doing, and stays.
* What switches several outputs off says what the last read says, not what each read said in its turn.
* Settings and modes follow an explicit OFF only once it is proven.

What the instrument really does is judged from the simulator (`on_history`, `setting`), never from the engine."""
from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import ControlDenied, DsoError, ScopeTimeout, UncertainExecution, VerificationFailed
from metrideck.outputs import engine as engine_module

from .rig import HOLDS, LOAD_OFF, LOAD_STATE, OFF1, OFF2, ON1, STATE, VOLTS, Bench, asked, caught


def _lies_once(b, *, ignored: int = 1) -> None:
    """The next OFF of CH1 is ignored (`ignored` times), and the next state report says that all is off."""
    b.sim.ignore(OFF1, ignored)
    b.sim.reply(STATE, "0x00")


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


# ---- two reads in a row ---------------------------------------------------------------------------------------------
def test_one_false_off_does_not_confirm_an_off_the_instrument_ignored(bench):
    a = bench.session()
    bench.on(a)
    _lies_once(bench)
    assert bench.off(a).output.state == "off"
    assert bench.sim.on_history("CH1") == [True, False] and bench.writes(OFF1) == 2


def test_an_off_that_is_ignored_throughout_stays_owed_whatever_one_reply_says(bench):
    a = bench.session()
    bench.on(a)
    _lies_once(bench, ignored=20)
    with pytest.raises(VerificationFailed):
        bench.off(a)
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


@pytest.mark.parametrize("was_on", [True, False])
def test_a_mode_is_not_changed_on_a_live_load_that_once_says_it_is_off(load, was_on):
    """Where it was off at the last look, it was switched on at the front panel since."""
    a = load.session()
    load.set_load(a, mode="CC", level=0.5, on=was_on)
    if not was_on:
        load.engine.status(a)
        load.sim.press(LOAD_INPUT, True)
    live = []
    load.at(load.engine.profile.mode_write("CR"), lambda: live.append(load.sim.load_on))
    load.sim.reply(LOAD_STATE, "0")
    load.set_load(a, mode="CR", level=10)
    assert live == [False]
    assert load.sim.load_on is was_on       # (switched off for the change, and on again after it, if it was its own ON)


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


# ---- it reads ON again right after a confirmed OFF ------------------------------------------------------------------
def test_an_output_that_reads_on_again_right_after_its_off_is_switched_off_again(bench):
    a = bench.session()
    bench.on(a)
    bench.off(a)
    bench.clock.sleep(HOLDS - 0.5)
    bench.sim.press("CH1", True)
    bench.engine.status(bench.session("observer"), measure=False)
    bench.settle()
    assert bench.sim.on_history("CH1") == [True, False, True, False]
    ch1 = bench.engine.view().output("CH1")
    assert (ch1.state, ch1.responsible, ch1.needs_off) == ("off", None, False)
    bench.apply(a, volts=6)        # and all is as after any confirmed OFF


def test_an_output_switched_on_at_the_front_panel_later_than_that_stays_on(bench):
    a = bench.session()
    bench.on(a)
    bench.off(a)
    bench.clock.sleep(HOLDS + 0.5)
    bench.sim.press("CH1", True)
    bench.settle()
    bench.settle()
    assert bench.sim.on_history("CH1") == [True, False, True]
    ch1 = bench.engine.view().output("CH1")
    assert (ch1.state, ch1.responsible, ch1.needs_off) == ("on", None, False)


def test_an_output_nobody_switched_off_is_left_alone(bench):
    """Seen off at the instrument, then on: no OFF of ours, so nothing to send again."""
    a = bench.session()
    bench.on(a)
    bench.sim.press("CH1", False)
    bench.settle()
    bench.sim.press("CH1", True)
    bench.settle()
    bench.settle()
    assert bench.sim.on_history("CH1") == [True, False, True] and bench.writes(OFF1) == 0


@pytest.mark.parametrize("ended", [False, True])
def test_until_that_off_is_confirmed_nobody_changes_anything(bench, ended):
    """Also not the program whose own OFF it was: it was told that the output is off, and it is not."""
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    bench.off(a)
    if ended:
        e.end_session(a, clean=True)
    bench.sim.ignore(OFF1, 50)
    bench.sim.press("CH1", True)
    bench.settle()
    bench.settle()
    before = bench.sim.setting("CH1")
    for s in ([] if ended else [a]) + [other]:
        with pytest.raises(ControlDenied):
            bench.apply(s, volts=30, renew=True)
    assert bench.sim.setting("CH1") == before
    ch1 = e.view().output("CH1")
    assert ch1.state == "on" and ch1.needs_off
    assert (ch1.responsible, ch1.responsible_session) == ((None, None) if ended else ("A", a))
    bench.off(other, "CH2")               # others may still switch off
    bench.sim._faults.clear()
    bench.off(other)
    assert not bench.sim.is_on("CH1") and not e.view().output("CH1").needs_off


def test_the_change_that_finds_it_on_again_is_not_made(bench):
    """A switched CH1 off, and sets it up for later: it is on again. Nothing is set, and it goes off again."""
    a = bench.session("A")
    bench.on(a)
    bench.off(a)
    bench.sim.press("CH1", True)
    writes = _live_writes(bench)
    with pytest.raises(DsoError, match="not confirmed"):
        bench.apply(a, volts=30, amps=0.9)
    bench.settle()
    assert not writes and bench.sim.on_history("CH1") == [True, False, True, False]


def test_that_owed_off_is_on_record(raw):
    a = raw.session()
    raw.on(a)
    raw.off(a)
    raw.sim.ignore(OFF1, 50)
    raw.sim.press("CH1", True)
    raw.engine.status(raw.session("observer"), measure=False)
    raw.engine.status(raw.session("observer"), measure=False)
    assert [(x["channel"], x["needs_off"]) for x in raw.records[-1]] == [("CH1", True)]


def test_and_that_at_once_not_only_when_the_look_that_found_it_is_over(raw):
    """A service that dies in the rest of that look knows of it when it is back."""
    a = raw.session()
    raw.told(a, raw.on(a))
    raw.off(a)
    raw.sim.press("CH1", True)
    at_next = []
    raw.sim.hook = lambda cmd, _conn: at_next.append(raw.records[-1]) if cmd == VOLTS else None
    raw.engine.status(raw.session("observer"))
    assert [(r["channel"], r["needs_off"]) for r in at_next[0]] == [("CH1", True)]


@pytest.mark.parametrize("really", [True, False], ids=["it is on", "that reply was wrong"])
def test_one_reply_that_it_is_on_again_is_enough_to_send_its_off_again(bench, really):
    """The next reply is lost, so nothing is proven. But it was to be off, and OFF does no harm where it is. No setting
    reaches it before that."""
    a = bench.session()
    bench.on(a)
    bench.off(a)
    if really:
        bench.sim.press("CH1", True)
    else:
        bench.sim.reply(STATE, "0x10")
    looks = []

    def lost(cmd, _conn):
        if cmd == STATE:
            looks.append(cmd)
            if len(looks) == 2:
                bench.sim.fail(STATE, when="reply", exc=ScopeTimeout("no answer"))
    bench.sim.hook = lost
    assert isinstance(caught(lambda: bench.apply(a, on=True)), DsoError)
    assert len(looks) >= 2
    live = _live_writes(bench)
    caught(lambda: bench.apply(a, volts=4))
    assert not [cmd for cmd, on in live if on]
    bench.settle()
    assert bench.writes(OFF1) == 2 and not bench.sim.is_on("CH1")
    bench.apply(a, volts=3)       # nothing is owed any more
    assert bench.sim.setting("CH1")[0] == 3


def test_nor_is_it_left_on_when_the_on_that_found_it_on_again_is_cut_short(bench):
    """Its program asks for ON, and the last look before that finds the output on again. Its program has stopped waiting
    by then, so that ON is not done: nobody was told that the output is on, and it is to be off."""
    e, a = bench.engine, bench.session()
    bench.on(a)
    bench.off(a)
    bench.sim.press("CH1", True)
    looks, gave_up = [], threading.Event()

    def slow(cmd, _conn):
        if cmd == STATE:
            looks.append(cmd)
            if len(looks) == 2:
                gave_up.wait(10)
    bench.sim.hook = slow
    assert isinstance(caught(lambda: bench.apply(a, on=True, timeout=0.1)), DsoError)
    live = _live_writes(bench)
    gave_up.set()
    caught(lambda: bench.apply(a, volts=4))
    assert len(looks) >= 2 and not [cmd for cmd, on in live if on]
    e.end_session(a, clean=True)
    assert not bench.sim.is_on("CH1")


def test_a_change_of_mode_does_not_switch_a_load_on_again_that_was_to_be_off(load):
    """It came back on right after its OFF was confirmed, and its program changes the mode: that switches the input off
    first, and on again after it where it had been on. It was to be off."""
    e, a = load.engine, load.session()
    load.set_load(a, mode="CC", level=0.5, on=True)
    e.apply_load(a, None, on=False)
    load.sim.press(LOAD_INPUT, True)
    assert load.set_load(a, mode="CR", level=10).output.state == "off"
    assert load.sim.load_mode == "CR" and load.sim.on_history(LOAD_INPUT) == [True, False, True, False]


@pytest.mark.parametrize("who", ["itself", "another"])
def test_an_on_that_was_asked_for_right_after_an_off_is_not_undone(bench, who):
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    bench.off(a)
    if who == "another":
        e.end_session(a, clean=True)
        a = other
    bench.on(a)
    e.end_session(a, clean=True)                        # told, so it stays on, and nobody answers for it
    bench.settle()
    bench.settle()
    assert bench.sim.on_history("CH1") == [True, False, True]


def test_an_on_refused_at_its_last_check_does_not_forget_the_off_before_it(bench):
    """An ON that is reserved and then not sent leaves things as they were, also that the OFF was just confirmed."""
    e, a, other = bench.engine, bench.session("A"), bench.session("B")
    bench.on(a)
    bench.off(a)
    real = e._sync_obligations

    def refused():
        e._sync_obligations = real
        real()
        e.submit_apply(other, None, "CH2", on=False)
    e._sync_obligations = refused
    assert isinstance(caught(lambda: bench.on(a)), DsoError)
    assert bench.writes(ON1) == 1
    bench.sim.press("CH1", True)
    bench.settle()
    bench.settle()
    assert not bench.sim.is_on("CH1")


# ---- several outputs switched off: what is said agrees with the last read -------------------------------------------
PASSES = {"end": lambda b, a: b.engine.end_session(a, clean=False),
          "override": lambda b, a: b.override(b.session("B"), a).results,
          "safe-state": lambda b, _a: b.engine.safe_state(b.session("B")).results}


@pytest.fixture
def both_on(bench):
    """CH1 and CH2 are on: `bench.a` switched them on."""
    bench.a = bench.session("A")
    bench.on(bench.a)
    bench.on(bench.a, "CH2")
    return bench


def _back_and_ignored(b, back: list) -> None:
    """CH1 is on again when CH2 is read back after its OFF, and no OFF takes from then on."""
    def hook(cmd, _conn):
        if cmd == STATE and b.writes(OFF2) and not back and b.engine._outputs["CH1"].state is False:
            back.append(cmd)
            b.sim.press("CH1", True)
            b.sim.ignore(OFF1, 50)
    b.sim.hook = hook


def test_a_recovery_says_what_the_last_read_says(both_on, caplog):
    left, back, said = both_on.dies(), [], []

    def hook(cmd, _conn):
        if cmd == STATE and both_on.writes(OFF2) and not back and not both_on.sim.is_on("CH1"):
            back.append(cmd)
            both_on.sim.press("CH1", True)
            both_on.sim.ignore(OFF1, 50)
    both_on.sim.hook = hook
    with both_on.restarted(**left) as e:
        e.add_listener(lambda v: said.append(v.error))
        e.query(e.open_session("observer"), "*IDN?")
        assert back and any("CH1 may still be ON" in (s or "") for s in [*said, e.view().error])
        assert e.view().output("CH1").needs_off
        said = [r.getMessage() for r in caplog.records if "after the restart" in r.getMessage()]
        assert said and all("CH1 failed" in line for line in said), said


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


def test_two_that_come_back_in_turn_are_not_both_confirmed(both_on):
    e, a = both_on.engine, both_on.a
    _switch_each_other_on(both_on)
    assert "failed" in {r.outcome for r in e.end_session(a, clean=False)}


def test_an_output_that_keeps_coming_back_is_not_switched_off_without_end(both_on):
    """Everything else still gets its turn, and what is still on stays owed."""
    e, a = both_on.engine, both_on.a
    _switch_each_other_on(both_on)
    e.end_session(a, clean=False)
    e.status(both_on.session("B"), measure=False, timeout=10)
    on = [ch for ch in ("CH1", "CH2") if both_on.sim.is_on(ch)]
    assert on and all(e._outputs[ch].needs_off for ch in on)
    sent = both_on.writes(OFF1) + both_on.writes(OFF2)
    for _ in range(5):
        e.status(both_on.session("B"), measure=False, timeout=10)
    assert both_on.writes(OFF1) + both_on.writes(OFF2) == sent <= 40
    both_on.sim.hook = None
    assert not e.safe_state(both_on.session("B")).failed
    assert not both_on.sim.is_on("CH1") and not both_on.sim.is_on("CH2")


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
        said.append(str(caught(lambda: bench.apply(a, on=False, volts=30))))
        e._live = real
        bench.settle()
    assert bench.writes(OFF1) == most + 1 + most
    assert all("OFF is sent again" in line for line in said[:most])
    assert "OFF is not sent again by itself" in said[most], said
    assert bench.sim.is_on("CH1") and e.view().output("CH1").needs_off
    bench.off(a)
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 5


def test_one_that_came_back_long_ago_is_sent_off_again(bench):
    a = bench.session("A")
    for _ in range(engine_module._AGAIN_AT_MOST + 2):
        bench.on(a)
        bench.off(a)
        bench.sim.press("CH1", True)
        bench.settle()
        bench.settle()
        assert not bench.sim.is_on("CH1")
        bench.clock.sleep(engine_module._AGAIN_WITHIN_S)


@pytest.mark.parametrize("name", PASSES)
@pytest.mark.parametrize("later", [0.0, HOLDS + 1])
def test_an_output_that_reads_on_again_while_the_others_go_off_is_switched_off_again(both_on, name, later):
    """CH1 is confirmed off, and is on again when CH2 is read back (the reply shows both), however long that took."""
    e, a = both_on.engine, both_on.a
    offs = []

    def hook(cmd, _conn):
        if cmd == OFF2:
            offs.append(cmd)
        if cmd == STATE and offs and not both_on.sim.outputs["CH1"].on and "back" not in offs:
            if e._outputs["CH1"].state is False:        # it has been confirmed off
                offs.append("back")
                both_on.clock.now += later
                both_on.sim.press("CH1", True)
    both_on.sim.hook = hook
    results = {r.channel: r.outcome for r in PASSES[name](both_on, a)}
    assert "back" in offs
    assert results["CH1"] == results["CH2"] == "confirmed"
    assert not both_on.sim.is_on("CH1") and not both_on.sim.is_on("CH2")
    assert not e.view().output("CH1").needs_off


@pytest.mark.parametrize("name", PASSES)
def test_one_that_stays_on_after_that_is_said_to_have_failed(both_on, name):
    e, a = both_on.engine, both_on.a
    back: list = []
    _back_and_ignored(both_on, back)
    results = {r.channel: r.outcome for r in PASSES[name](both_on, a)}
    assert back and results["CH1"] == "failed" and results["CH2"] == "confirmed"
    ch1 = e.view().output("CH1")
    assert both_on.sim.is_on("CH1") and ch1.needs_off


@pytest.mark.parametrize("name", PASSES)
def test_nor_is_it_said_to_be_off_if_nothing_was_heard_after_the_reply_that_showed_it(both_on, name):
    """One reply says that CH1 is on again, which is true, and the ones after that get lost: its OFF is owed from that
    reply on, so it is not said to be confirmed."""
    e, a = both_on.engine, both_on.a
    looks = []

    def hook(cmd, _conn):
        if cmd == STATE and both_on.writes(OFF2) and (looks or e._outputs["CH1"].state is False):
            looks.append(cmd)
            if len(looks) == 1:
                both_on.sim.press("CH1", True)
                both_on.sim.ignore(OFF1, 50)
            elif len(looks) <= 3:
                both_on.sim.fail(cmd, when="reply", exc=ScopeTimeout("no answer"))
    both_on.sim.hook = hook
    results = {r.channel: r.outcome for r in PASSES[name](both_on, a)}
    assert len(looks) >= 3 and both_on.sim.is_on("CH1") and e.view().output("CH1").needs_off
    assert results["CH1"] == "failed"


@pytest.mark.parametrize("clean", [True, False])
def test_an_end_does_not_confirm_an_output_its_last_read_shows_on(raw, clean):
    a = raw.session(keep_outputs_on=True)
    raw.on(a)
    raw.on(a, "CH2")                      # neither acknowledged
    _lies_once(raw)
    results = raw.engine.end_session(a, clean=clean)
    assert [x.outcome for x in results] == ["confirmed", "confirmed"]
    assert not raw.sim.is_on("CH1") and not raw.sim.is_on("CH2") and raw.records[-1] == []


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
        bench.apply(a, on=False, volts=30)
    bench.settle()
    assert not writes and bench.sim.setting("CH1")[0] == 5
    assert bench.sim.on_history("CH1") == [True, False, True, False]


# ---- the seconds after an OFF ---------------------------------------------------------------------------------------
def _off_and_on_again(b, after: float) -> str:
    """CH1 is switched off, confirmed, and comes on again `after` seconds later."""
    a = b.session("A")
    b.on(a)
    b.off(a)
    b.clock.sleep(after)
    b.sim.press("CH1", True)
    return a


def test_one_false_off_does_not_hide_an_output_that_came_on_again(bench):
    a = _off_and_on_again(bench, 1.0)
    bench.sim.reply(STATE, "0x0000")
    bench.engine.status(a, measure=False)               # the only look in that time
    bench.clock.sleep(HOLDS)
    bench.engine.status(a, measure=False)
    assert bench.sim.on_history("CH1") == [True, False, True, False]


def test_no_setting_reaches_an_output_that_came_on_again_unseen(bench):
    """Nobody has looked since its OFF, and only its voltage is asked for."""
    a = _off_and_on_again(bench, 1.0)
    live = []
    bench.sim.hook = lambda cmd, _conn: live.append(cmd) if cmd.startswith("CH1:VOLTage ") and bench.sim.is_on("CH1") \
        else None
    refused = caught(lambda: bench.apply(a, volts=30))
    bench.engine.status(a, measure=False)
    assert isinstance(refused, DsoError) and not live
    assert bench.sim.setting("CH1")[0] == 5 and bench.sim.on_history("CH1") == [True, False, True, False]


def test_after_that_time_a_look_asks_once_again(bench):
    a = bench.session("A")
    bench.on(a)
    bench.off(a)
    assert asked(bench, STATE, lambda: bench.engine.status(a, measure=False)) == 2
    bench.clock.sleep(HOLDS)
    assert asked(bench, STATE, lambda: bench.engine.status(a, measure=False)) == 1


def test_a_setting_of_an_output_that_stayed_off_is_made(bench):
    a = bench.session("A")
    bench.on(a)
    bench.off(a)
    assert bench.apply(a, volts=30).output.v_set == 30


@pytest.mark.parametrize("second", ["slow", "lost"])
def test_an_on_heard_in_time_counts_however_long_the_second_reply_takes(bench, second):
    a = _off_and_on_again(bench, HOLDS - 0.2)
    looks = []

    def hook(cmd, _conn):
        if cmd == STATE:
            looks.append(cmd)
            if len(looks) == 2:
                bench.clock.sleep(1)
                if second == "lost":
                    bench.sim.fail(cmd, when="reply", exc=ScopeTimeout("no answer"))
    bench.sim.hook = hook
    bench.engine.status(a, measure=False)
    bench.engine.status(a, measure=False)
    assert len(looks) > 2 and bench.sim.on_history("CH1") == [True, False, True, False]


def test_it_is_on_record_before_it_is_asked_again(raw):
    """The service dies at the second question: the one that is started again knows of it."""
    a = _off_and_on_again(raw, 1.0)
    assert raw.records[-1] == []
    seen = []
    raw.sim.hook = lambda cmd, _conn: seen.append(list(raw.records[-1])) if cmd == STATE else None
    raw.engine.status(a, measure=False)
    assert seen[0] == [] and [(r["channel"], r["needs_off"]) for r in seen[1]] == [("CH1", True)]


def test_one_false_on_after_its_off_sends_nothing_and_leaves_nothing_owed(bench):
    a = bench.session("A")
    bench.on(a)
    bench.off(a)
    for _ in range(engine_module._AGAIN_AT_MOST + 1):       # (nor does it use up how often OFF is sent again)
        bench.sim.reply(STATE, "0x0010")
        assert asked(bench, OFF1, lambda: bench.engine.status(a, measure=False)) == 0
        assert not bench.engine.view().output("CH1").needs_off
    bench.sim.press("CH1", True)
    bench.engine.status(a, measure=False)
    bench.engine.status(a, measure=False)
    assert not bench.sim.is_on("CH1")


def test_nor_does_it_stop_the_change_it_came_in(bench):
    a = bench.session("A")
    bench.on(a)
    bench.off(a)
    bench.sim.reply(STATE, "0x0010")
    assert bench.apply(a, volts=6, amps=0.5).output.v_set == 6


# ---- settings or a mode follow an explicit OFF only once it is proven -----------------------------------------------
@pytest.mark.parametrize("lag", [30, 4, 5])
def test_a_load_whose_off_is_not_proven_does_not_change_mode(load, lag):
    a = load.session("A")
    load.sim.lag(LOAD_INPUT, reads=lag)
    load.sim.ignore(LOAD_OFF, count=10)
    caught(lambda: load.set_load(a, on=True))
    out = caught(lambda: load.set_load(a, on=False, mode="CR", level=50))
    assert isinstance(out, Exception), out
    assert "it was switched off" not in str(out)
    assert load.sim.load_mode == "CC"
    assert load.engine.view().output(LOAD_INPUT).needs_off


def test_a_supply_whose_off_is_not_proven_does_not_change_its_settings(bench):
    a = bench.session("A")
    bench.sim.lag("CH1", reads=30)
    bench.sim.ignore(OFF1, 10)
    caught(lambda: bench.on(a))
    out = caught(lambda: bench.apply(a, on=False, volts=30))
    assert isinstance(out, UncertainExecution), out
    assert "may still be ON" in str(out)
    assert bench.sim.setting("CH1")[0] == 5.0
    assert bench.writes("CH1:VOLTage 30.0000") == 0


def test_a_proven_off_with_settings_still_changes_them(bench):
    a = bench.session("A")
    bench.on(a)
    bench.apply(a, on=False, volts=9)
    assert not bench.sim.is_on("CH1") and bench.sim.setting("CH1")[0] == 9.0


def test_an_off_with_a_mode_change_never_switches_the_input_back_on(load):
    a = load.session("A")
    load.set_load(a, on=True)
    load.set_load(a, on=False, mode="CR", level=50)
    assert not load.sim.is_on(LOAD_INPUT) and load.sim.load_mode == "CR"
    assert load.sim.on_history(LOAD_INPUT) == [True, False]


@pytest.mark.parametrize("false_offs, said", [(1, VerificationFailed), (2, UncertainExecution),
                                              (3, UncertainExecution)])
def test_an_off_with_settings_changes_nothing_if_any_check_reads_it_live(bench, false_offs, said):
    e, a, s = bench.engine, bench.session(), bench.sim
    bench.on(a)
    before = s.setting("CH1")
    s.ignore(OFF1, 10)
    for _ in range(false_offs):
        s.reply(STATE, "0x00")
    out = caught(lambda: bench.apply(a, on=False, volts=30, amps=0.9))
    assert isinstance(out, said), out
    assert s.setting("CH1") == before, s.setting("CH1")
    view = e.view().output("CH1")
    assert view.needs_off and view.responsible_session == a, view


def test_a_settable_output_that_cannot_report_itself_gets_no_settings_after_an_off(bench):
    b = Bench(profile=replace(bench.profile, commands={k: v for k, v in bench.profile.commands.items()
                                                       if k != "read_output_state"}))
    try:
        a = b.session("A")
        b.on(a)
        b.sim.ignore(OFF1, 10)
        out = caught(lambda: b.apply(a, on=False, volts=30))
        assert isinstance(out, UncertainExecution), out
        assert b.sim.setting("CH1")[0] != 30.0
    finally:
        b.engine.close()


def test_a_load_that_reads_on_again_after_its_off_is_answered_for(load):
    a = load.session()
    load.set_load(a, on=True)
    load.sim.ignore(LOAD_OFF, 10)
    load.sim.reply(LOAD_STATE, "0")
    out = caught(lambda: load.set_load(a, on=False, mode="CR", level=50))
    assert isinstance(out, Exception), out
    assert load.sim.load_mode == "CC"
    if load.sim.load_on:
        o = load.engine.view().output(LOAD_INPUT)
        assert o.needs_off and o.responsible_session == a
        load.engine.end_session(a, clean=False)
        assert load.sim.on_history(LOAD_INPUT)[-1] is False or o.needs_off
