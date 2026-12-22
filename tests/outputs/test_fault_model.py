"""What the output engine has to survive, all of it: the fault model (docs/design/output-safety-plan.md), run.

Each scenario is what programs do with a supply or a load. It is run once without a fault, and then once for every
fault of the model at every single exchange with the instrument:

* a command is ignored; it is carried out late (after the next exchange, after the third, or just before the profile's
  `late_command_window_s` is over), each late command for itself; the connection fails before it arrived, or after it was carried out;
* a reply is lost, or garbled; or it is wrong and would be believed (a state, a setting, a mode, the identity);
* the service dies, just before or just after that command arrived, or just before or after any write of its record, and
  is started again with what it had on record;
* the service's answer never reaches the program that asked.

All of that again on an instrument that ignores its first OFF, on one that ignores every OFF, and on one whose first
OFF works, but does not hold. And each wrong reply again together with a command that was ignored or came late, soon
after it or soon before it. A program either goes on after an error, or stops at it (an abnormal end). In every case:

1. An output that is on in the end is on because a program was told so and nobody has asked for it to be off since; or
   its OFF is owed, visibly and on record. After a restart: it had been left on by a program that ended, or its OFF is
   owed. And what a program was told is on stays on, until somebody asks for it to be off or that program ends
   abnormally. Exceptions: a late OFF that arrives after all; a request of that program that had to switch it off for a
   while, and fails; a restoration that says so. What a block switched on goes off with it, whatever becomes of the
   block. An ON told after an earlier one that may still land goes off at any end.
2. What is said to be off (an answer, a result `confirmed`) is off at that moment, what is said to be on is on, and a
   setting that is said to be made is made, and stays so until somebody asks for another. A block that is said to be
   restored has the settings from before it. Every state in every answer and every view is what the instrument said last,
   not a single reply that contradicts what was known, and nothing went out to that output since.
3. ON goes out once for each time it is asked for, only for that, and only at the settings that it was asked for with,
   decided on, or saved with. No setting reaches an output that was to be off while it is on (a program that was told
   that its own OFF failed may go on), and a load's mode is never changed while it is on. OFF goes to no output that a
   program was told is on, unless somebody asked for that.
4. An output that comes on again within 3 s of its confirmed OFF goes off, once a single true reply has said so, also if
   the service dies right after that; and a single wrong reply is not enough to hide it. An OFF that did not reach the
   instrument goes out once it can. And where the instrument obeys, and only one thing goes wrong, every output that is to
   be off is off in the end.
5. The engine goes on working, and every call has an outcome that is the engine's own.
6. All of this goes for an output that cannot report itself as well (CH3). It is never said to be on or off; a program is
   told that its ON went out, and a person who looks says that it is off, if it is. A block switches it off at its end.

That is some 130,000 runs. `METRIDECK_FAULTS=all` does them all, and has to be used for a change of the output engine (CI
does so as well). Without it the first two tests do every tenth of theirs, always the same ones.

Judged from the simulated instrument and from what went over the wire, never from what the engine thinks of it
(`world.py`). An instrument that goes on saying OFF while it is on is outside the model (docs/known-issues.md, K22): no
software can tell."""
from __future__ import annotations

import logging
import os
import zlib

import pytest

from metrideck.errors import DsoError
from metrideck.outputs import engine as engine_module

from .world import DIES, LOAD, SUPPLY, WRONG, World


# ---- what programs do ---------------------------------------------------------------------------------------------
def on_and_off(w: World) -> None:
    w.program("A", lambda s: (w.on(s, volts=12, amps=0.5), w.off(s)))


def left_on(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.set(s, volts=12, amps=0.5)))


def set_again_and_changed(w: World) -> None:
    w.program("A", lambda s: (w.on(s, volts=12), w.set(s, volts=12), w.set(s, volts=3)))


def left_on_and_switched_off_by_another(w: World) -> None:
    w.program("A", lambda s: w.on(s))
    w.program("B", lambda s: w.off(s))


def left_on_and_taken_over(w: World) -> None:
    w.program("A", lambda s: w.on(s))
    w.program("B", lambda s: (w.look(s), w.set(s, volts=9), w.on(s), w.off(s, "CH2")))


def looked_at_after_its_off(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.on(s, "CH2"), w.off(s), w.look(s), w.set(s, "CH2", volts=9)))


def decided_on_old_settings(w: World) -> None:
    """The ON is decided on what the output had before."""
    w.program("A", lambda s: (w.look(s), w.set(s, volts=30, amps=2), w.on(s, expect_volts=5.0, expect_amps=2.0),
                              w.on(s, expect_volts=30.0, expect_amps=1.0), w.on(s)))


def off_with_settings(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.off(s, volts=30, amps=2), w.on(s, "CH2"), w.off(s, "CH2")))


def off_with_one_setting(w: World) -> None:
    w.program("A", lambda s: (w.on(s, volts=5, amps=0.5), w.off(s, volts=12)))


def goes_on_after_a_restart(w: World) -> None:
    """If the service died, that is."""
    w.program("A", lambda s: (w.set(s, volts=12), w.on(s), w.off(s)))
    w.restart()
    w.program("B", lambda s: (w.on(s, volts=3), w.set(s, volts=4)))


def on_again_after_its_off(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.off(s), w.on(s)))


def switched_on_again(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.off(s), w.on(s, volts=9), w.set(s, volts=4)))


def asked_twice_and_switched_off(w: World) -> None:
    """The first ON may have failed, and still land."""
    w.program("A", lambda s: (w.on(s), w.on(s), w.off(s)))


def crashes(w: World) -> None:
    def body(s):
        w.on(s)
        w.on(s, "CH2", volts=9)
        raise DsoError("a mistake in the script")
    w.program("A", body)


def restored(w: World) -> None:
    def body(s):
        w.on(s, volts=30)
        h = w.begin(s)
        w.set(s, volts=5)
        w.on(s, "CH2", volts=9)
        w.finish(s, h)
    w.program("A", body)


def restored_after_a_failure(w: World) -> None:
    def body(s):
        w.on(s, volts=30)
        h = w.begin(s)
        w.set(s, volts=5)
        w.on(s, "CH2", volts=9)
        w.finish(s, h, normal=False)
    w.program("A", body)


def switched_off_in_a_block(w: World) -> None:
    def body(s):
        w.on(s, volts=30)
        h = w.begin(s)
        w.set(s, volts=5)
        w.off(s)
        w.finish(s, h)
    w.program("A", body)


def off_and_on_in_a_block(w: World) -> None:
    def body(s):
        w.on(s)
        h = w.begin(s)
        w.off(s)
        w.on(s, volts=9)
        w.finish(s, h)
    w.program("A", body)


def never_finished(w: World) -> None:
    w.program("A", lambda s: (w.on(s), w.begin(s), w.off(s), w.on(s), w.on(s, "CH2")))


def cut_off_and_on_again(w: World) -> None:
    """Another program switches something off in the middle of a block, and the block's own goes on."""
    b = w.open("B")

    def body(s):
        w.on(s)
        h = w.begin(s)
        w.off(b)
        w.on(s, renew=True)
        w.on(s, "CH2")
        w.finish(s, h)
    w.program("A", body)
    w.end(b, clean=True)


def stale_block(w: World) -> None:
    b = w.open("B")

    def body(s):
        w.on(s)
        h = w.begin(s)
        w.off(s)
        w.off(b, "CH2")
        w.finish(s, h)
    w.program("A", body)
    w.end(b, clean=True)


def a_block_after_its_off(w: World) -> None:
    def body(s):
        w.on(s)
        w.off(s)
        h = w.begin(s)
        w.set(s, volts=9)
        w.finish(s, h)
    w.program("A", body)


def overridden(w: World) -> None:
    a, b = w.open("A"), w.open("B")
    w.stops, stops = False, w.stops
    w.on(a)
    w.on(a, "CH2")
    w.override(b)
    w.set(b, volts=30)
    w.set(a, volts=30, renew=True)
    w.stops = stops
    w.end(a, clean=True)
    w.end(b, clean=not stops)


def safe_state(w: World) -> None:
    a, b = w.open("A"), w.open("B")
    w.stops, stops = False, w.stops
    w.on(a)
    w.on(a, "CH2")
    w.safe_state(b)
    w.set(b, volts=30)
    w.stops = stops
    w.end(a, clean=True)
    w.end(b, clean=not stops)


# (an output that cannot say whether it is on: an ON is told once it went out, and only a person can tell that it is off)
def ch3_on_and_off(w: World) -> None:
    w.program("A", lambda s: (w.on(s, "CH3"), w.off(s, "CH3"), w.person(s, "CH3"), w.set(s, volts=12)))


def ch3_left_on(w: World) -> None:
    w.program("A", lambda s: (w.on(s, "CH3"), w.on(s)))
    w.program("B", lambda s: (w.look(s), w.off(s, "CH3")))


def ch3_on_again(w: World) -> None:
    w.program("A", lambda s: (w.on(s, "CH3"), w.off(s, "CH3"), w.on(s, "CH3")))


def ch3_crashes(w: World) -> None:
    def body(s):
        w.on(s, "CH3")
        w.on(s)
        raise DsoError("a mistake in the script")
    w.program("A", body)


def ch3_looked_at_too_early(w: World) -> None:
    """Somebody says that it is off, while its ON may be on its way: that is no proof."""
    def body(s):
        w.on(s, "CH3")
        w.person(s, "CH3")
        raise DsoError("a mistake in the script")
    w.program("A", body)


def ch3_in_a_block(w: World) -> None:
    def body(s):
        w.on(s)
        h = w.begin(s)
        w.on(s, "CH3")
        w.set(s, volts=9)
        w.finish(s, h)
    w.program("A", body)


def ch3_and_a_safe_state(w: World) -> None:
    a, b = w.open("A"), w.open("B")
    w.stops, stops = False, w.stops
    w.on(a, "CH3")
    w.on(a)
    w.safe_state(b)
    w.on(b, "CH3")
    w.stops = stops
    w.end(a, clean=True)
    w.end(b, clean=not stops)


def a_load(w: World) -> None:
    def body(s):
        w.on(s, mode="CC", level=0.5)
        w.set(s, mode="CR", level=10)
        w.off(s, mode="CV", level=5)
        w.look(s)
        w.on(s)
    w.program("A", body)


def a_load_set_again_and_changed(w: World) -> None:
    def body(s):
        w.on(s, mode="CC", level=0.5)
        w.set(s, mode="CC", level=0.5)
        w.set(s, mode="CR", level=10)
        w.set(s, mode="CR", level=20)
    w.program("A", body)


def a_load_restored(w: World) -> None:
    def body(s):
        w.on(s, mode="CC", level=0.5)
        h = w.begin(s)
        w.set(s, mode="CR", level=10)
        w.finish(s, h)
        w.off(s)
    w.program("A", body)


def a_load_in_a_block(w: World) -> None:
    def body(s):
        w.set(s, mode="CC", level=0.5)
        h = w.begin(s)
        w.on(s, mode="CR", level=10)
        w.set(s, mode="CV", level=5)
        w.finish(s, h)
    w.program("A", body)


def a_load_that_another_left_on_in_a_block(w: World) -> None:
    def body(s):
        w.on(s, mode="CC", level=0.5)
        w.begin(s)
        w.program("B", lambda b: (w.off(b), w.on(b, mode="CC", level=0.5, renew=True)))
        w.set(s, mode="CR", level=10, renew=True)
        w.on(s, mode="CR", level=10, renew=True)
    w.program("A", body)


def a_load_changed_after_its_off(w: World) -> None:
    w.program("A", lambda s: (w.on(s, mode="CC", level=0.5), w.off(s), w.set(s, mode="CR", level=10)))


SCENARIOS = {f.__name__: (LOAD if f.__name__.startswith("a_load") else SUPPLY, f) for f in (
    on_and_off, left_on, set_again_and_changed, left_on_and_switched_off_by_another, left_on_and_taken_over,
    looked_at_after_its_off, decided_on_old_settings, off_with_settings, off_with_one_setting,
    goes_on_after_a_restart, on_again_after_its_off, switched_on_again, asked_twice_and_switched_off, crashes,
    restored, restored_after_a_failure, switched_off_in_a_block, off_and_on_in_a_block, never_finished,
    cut_off_and_on_again, stale_block, a_block_after_its_off, overridden, safe_state, ch3_on_and_off, ch3_left_on,
    ch3_on_again, ch3_crashes, ch3_looked_at_too_early, ch3_in_a_block, ch3_and_a_safe_state, a_load,
    a_load_set_again_and_changed, a_load_restored, a_load_in_a_block, a_load_changed_after_its_off,
    a_load_that_another_left_on_in_a_block)}
BASES = ("obeys", "first-off-ignored", "every-off-ignored", "first-off-does-not-hold")


def run(name: str, base: str, **kw) -> World:
    model, scenario = SCENARIOS[name]
    w = World(model, base, **kw)
    w.has_to_obey = base == "obeys" and len(kw.get("faults", ())) + ("dies_at" in kw) + ("lost_answer" in kw) <= 1
    try:
        scenario(w)
    except Exception as exc:  # noqa: BLE001 - nothing but the engine's own errors, and those are handled
        w.problems.append(f"the scenario raised {exc!r}")
    w.settle()
    return w


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """Every fault is logged: here that is only a lot of text. And an OFF waits for its record as long as that takes, and
    one that did not arrive for the next time that anything does, so that a run is the same each time."""
    monkeypatch.setattr(engine_module, "_RECORD_FIRST_S", 60.0)
    monkeypatch.setattr(engine_module, "_RETRY_S", (3600.0,))
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


def _chosen(*which) -> bool:
    return os.environ.get("METRIDECK_FAULTS") == "all" or zlib.crc32(repr(which).encode()) % 10 == 0


def _none_wrong(wrong: list[str]) -> None:
    assert not wrong, f"{len(wrong)} of them:\n" + "\n".join(wrong[:12])


ALL = pytest.mark.parametrize("name", SCENARIOS)
ON_EACH = pytest.mark.parametrize("base", BASES)
STOPS = pytest.mark.parametrize("stops", [False, True], ids=["goes-on", "stops"])


@STOPS
@ON_EACH
@ALL
def test_every_fault_of_the_model_at_every_exchange(name, base, stops):
    plain = run(name, base, stops=stops)
    assert not plain.problems, plain.problems
    wrong = []
    for at, faults in enumerate(plain.options):
        for fault in [f for f in faults if _chosen(name, base, stops, at, f)]:
            w = run(name, base, stops=stops, faults={at: fault})
            if w.problems:
                wrong.append(f"{fault} at {at} ({plain.sent[at]}): {'; '.join(w.problems)}")
    _none_wrong(wrong)


@STOPS
@ALL
def test_every_wrong_reply_or_death_close_to_a_command_that_was_not_carried_out_in_time(name, stops):
    """One thing that goes wrong, and one reply that hides it, or that the command went out for; or the service dies
    soon after it."""
    plain, wrong = run(name, "obeys", stops=stops), []

    def those(faults: tuple[str, ...], lies: bool) -> list[str]:
        return [f for f in faults if (f.startswith(WRONG) if lies else f in ("ignored", "late-1", "late-limit"))]

    def others(faults: tuple[str, ...], lies: bool) -> list[str]:
        return those(faults, True) + [f for f in faults if f in DIES] if not lies else those(faults, False)
    for at, faults in enumerate(plain.options):
        for lies in (False, True):
            for fault in [f for f in those(faults, lies) if _chosen(name, stops, at, f)]:
                first = run(name, "obeys", stops=stops, faults={at: fault})
                for then in range(at + 1, min(at + 10, len(first.options))):
                    for other in others(first.options[then], lies):
                        w = run(name, "obeys", stops=stops, faults={at: fault, then: other})
                        if w.problems:
                            wrong.append(f"{fault} at {at} ({first.sent[at]}), {other} at {then} ({first.sent[then]}): "
                                         f"{'; '.join(w.problems)}")
    _none_wrong(wrong)


@STOPS
@ON_EACH
@ALL
def test_a_service_that_dies_at_every_write_of_its_record(name, base, stops):
    wrong = []
    for at in range(run(name, base, stops=stops).records):
        for how in DIES:
            w = run(name, base, stops=stops, dies_at=(at, how))
            if w.problems:
                wrong.append(f"{how} write {at}: {'; '.join(w.problems)}")
    _none_wrong(wrong)


@pytest.mark.parametrize("keeps", [False, True], ids=["", "keeps"])
@ON_EACH
@ALL
def test_every_answer_that_never_arrives(name, base, keeps):
    """`keeps`: with `keep_outputs_on`."""
    plain, wrong = run(name, base, keeps=keeps), []
    assert not plain.problems, plain.problems
    for at in range(plain.answers):
        w = run(name, base, keeps=keeps, lost_answer=at)
        if w.problems:
            wrong.append(f"answer {at}: {'; '.join(w.problems)}")
    _none_wrong(wrong)
