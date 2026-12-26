"""A person stops a script from the window at any time, whatever it is doing, and whatever goes wrong just then. In real time.

A number stands for one bench, a script that switches its instruments in any order, and the moment it is stopped. The rules,
held against what the outputs really did:

* **Everything it has is off, or named**, and what is said to be off is off. Once an instrument answers again, it goes off.
* **Supplies and loads first.** A relay waits for them, and for 2 s at most.
* **It stays stopped.** Nothing the script sends from then on changes an output, and it is told why.
* **Nobody else is affected**: another program goes on, with everything as it was."""
from __future__ import annotations

import os
import random
import threading
import time

import pytest

from metrideck.auxio.contact import steady
from metrideck.errors import ControlEnded, DsoError, StaleDecision, UncertainExecution
from metrideck.outputs.client import OutputClient
from metrideck.service import bench as bench_module
from metrideck.service.stopped import allow_again, stop_program

from . import test_bench_safe
from .conftest import wait_until
from .test_bench_safe import ONE_OUTPUT, WITH_A_BLIND_ONE, Bench

make_bench = test_bench_safe.make_bench             # a fixture
MANY = int(os.environ.get("METRIDECK_RANDOM_PROGRAM_STOPS", "80"))
SPARE_S = 1.5                                       # a busy PC
SCRIPT, OTHER = 4120, 4121
POWER, BOARDS = ("psu1", "load1"), ("fixture", "module")
SAFE = {"dut_power": "off", "fan": 100}
WHAT = ("on", "on", "on", "off", "setting", "other")    # what a program does with an instrument


class Program:
    """With some of the instruments, as one process."""

    def __init__(self, case: Case, pid: int, name: str, idents: list[str]) -> None:
        self.case, self.name, self.idents, self.clients = case, name, idents, {}
        self.keep = case.r.random() < 0.4
        with case.as_process(pid):
            for ident in idents:
                if ident in POWER:
                    self.clients[ident] = c = OutputClient.connect(case.bench.rig.endpoint, ident, name=name,
                                                                   keep_outputs_on=self.keep)
                    case.bench._programs.append(c)
                    c.status()
                else:
                    self.clients[ident] = case.bench.rig.client(name, instrument=ident, keep_outputs_on=self.keep)

    def switch_on(self, ident: str, r: random.Random) -> None:
        c = self.clients[ident]
        if ident == "load1":
            c.apply_load(mode="CC", level=0.5, on=True)
        elif ident == "psu1":
            c.apply(r.choice(self.case.channels("psu1")), on=True)
        else:
            c.set("dut_power", "on")

    def change(self, ident: str, r: random.Random, what: str) -> None:
        """Any change but one that opens a relay: that is what is looked at."""
        c = self.clients[ident]
        if what == "on":
            self.switch_on(ident, r)
        elif ident == "load1":
            c.apply_load(on=False) if what == "off" else c.apply_load(level=r.choice([0.2, 0.7])) if what == "setting" else \
                c.set_keep_outputs_on(True)
        elif ident == "psu1":
            c.apply(r.choice(self.case.channels("psu1")), on=False) if what == "off" else \
                c.apply("CH1", volts=r.choice([2.0, 3.0])) if what == "setting" else c.set_keep_outputs_on(True)
        elif what == "other":
            c.run("move", {"steps": 5})
        else:
            c.set("fan", r.choice([20, 40, 60]))


class Script(Program):
    """It goes on whatever it is told, on one or two threads."""

    def __init__(self, case: Case, idents: list[str]) -> None:
        super().__init__(case, SCRIPT, "ripple_test.py", idents)
        # from when to when, of what, what for, and what came
        self.asked: list[tuple[float, float, str, str, Exception | None]] = []
        self.closed: set[str] = set()               # those it has closed itself: what it left on there is as it wants it
        self.over = threading.Event()
        self.threads = [threading.Thread(target=self._runs, args=(random.Random(case.number * 10 + n),), daemon=True)
                        for n in range(case.r.choice([1, 1, 2]))]

    def _runs(self, r: random.Random) -> None:
        while not self.over.is_set():
            ident = r.choice(self.idents)
            if r.random() < 0.01 and len(self.idents) > 1:
                self.closed.add(ident)
                try:
                    self.clients[ident].close()
                except DsoError as exc:
                    self.case.say(f"closing {ident}: {exc}")
            elif ident not in self.closed:
                self.tries(ident, r)
            time.sleep(r.choice([0.0, 0.0, 0.01, 0.03]))

    def tries(self, ident: str, r: random.Random) -> None:
        at, what, came = steady(), r.choice(WHAT), None
        try:
            self.change(ident, r, what)
        except (DsoError, ValueError) as exc:
            came = exc
        self.asked.append((at, steady(), ident, what, came))


class Case:
    def __init__(self, number: int, make_bench, as_process) -> None:
        self.number, self.as_process = number, as_process
        self.r = r = random.Random(number)
        self.bench: Bench = make_bench(supply=r.choice([ONE_OUTPUT, WITH_A_BLIND_ONE]))
        self.story: list[str] = []
        self.let_go = threading.Event()
        self.bench._held.append(self.let_go)
        everything = [*POWER, *BOARDS]
        r.shuffle(everything)
        many = r.randint(1, 4)
        self.script = Script(self, everything[:many])
        self.other = Program(self, OTHER, "soak.py", everything[many:])
        self.wrong: dict[str, str] = {}             # what is wrong with an instrument of the script
        self.say(f"script: {self.script.idents}{', keeps it on' if self.script.keep else ''}")

    def say(self, what: str) -> None:
        self.story.append(what)

    def channels(self, ident: str) -> list[str]:
        return [*self.bench.rig.power[ident].outputs] or ["input"]

    def view(self, ident: str):
        slot = self.bench.rig.service._slots[ident]
        return (slot.board or slot.engine).view()

    # ---- what the outputs do -------------------------------------------------------------------------------------
    def away(self, idents) -> set[tuple[str, str]]:
        """What is on, or not at its safe value, there."""
        rig, found = self.bench.rig, set()
        for ident in idents:
            if ident in POWER:                      # (`is_on` would wait for one that hangs)
                sim = rig.power[ident]
                found |= {(ident, ch) for ch in self.channels(ident) if (sim.outputs[ch].on if sim.outputs else sim.load_on)}
            else:
                found |= {(ident, name) for name, value in rig.boards[ident].outputs.items() if value != SAFE[name]}
        return found

    def power_on_at(self, at: float, idents) -> set[tuple[str, str]]:
        on = self.away([ident for ident in idents if ident in POWER])
        for ident in idents:
            for when, channel, what in reversed(self.bench.rig.power[ident].changes if ident in POWER else []):
                if when > at:
                    (on.add if what == "off" else on.discard)((ident, channel))
        return on

    # ---- what goes wrong -----------------------------------------------------------------------------------------
    def goes_wrong(self) -> None:
        for ident in self.script.idents:
            what = self.r.choice(["fine", "fine", "fine", "slow", *(["hangs", "lost"] if ident in POWER else ["silent", "cable"])])
            if what == "fine":
                continue
            self.say(f"{ident} is {what}")
            self.wrong[ident] = what
            if ident in BOARDS:
                board = self.bench.rig.boards[ident]
                if what == "slow":
                    board.delay = 0.1
                elif what == "silent":
                    board.silent = True
                else:
                    board.unplug()
                continue

            def hook(_cmd, conn, what=what) -> None:
                if what == "lost":
                    conn.lost = True
                else:
                    self.let_go.wait(0.15 if what == "slow" else 30.0)
            self.bench.rig.power[ident].hook = hook

    def all_is_well_again(self) -> None:
        self.let_go.set()
        for sim in self.bench.rig.power.values():
            sim.hook = None
        for board in self.bench.rig.boards.values():
            board.silent, board.delay = False, 0.002
            board.plug_in()

    # ---- the stop ------------------------------------------------------------------------------------------------
    def stop(self):
        """As the window does: it has just seen what the script controls."""
        until = steady() + 5
        while steady() < until:
            views = {ident: self.view(ident) for ident in self.script.idents}
            mine = [ident for ident, view in views.items() if view.controller is not None]
            if not mine:
                time.sleep(0.01)
                continue
            ident = self.r.choice(mine)
            try:
                return stop_program(ident, views[ident].controller, SCRIPT)
            except StaleDecision as exc:
                self.say(str(exc))
        return None

    def run(self) -> None:
        r, script = self.r, self.script
        for ident in self.other.idents:
            self.other.switch_on(ident, r)
        others = self.away(self.other.idents)
        for ident in script.idents:
            if r.random() < 0.8:
                script.switch_on(ident, r)
        for thread in script.threads:
            thread.start()
        time.sleep(r.uniform(0.0, 0.4))
        self.goes_wrong()
        time.sleep(r.choice([0.0, 0.0, 0.05, 0.3]))
        done = self.stop()
        answered = steady()
        if done is None:
            assert not any(self.view(ident).controller for ident in script.idents), "it cannot be stopped"
            return
        marked = done.program.at + (steady() - time.time())
        mine = [ident for ident in script.idents if ident not in script.closed]
        self.say(f"stopped at {marked:.3f}, answered at {answered:.3f}: "
                 f"{[(x.instrument, x.channel, x.outcome) for x in done.results]}")
        self.is_off_or_named(done.results, mine)
        self.in_the_right_order(marked, mine)
        time.sleep(0.15)
        assert self.away(self.other.idents) == others, "another program's outputs have changed"
        for ident in self.other.idents:
            self.other.change(ident, r, r.choice(WHAT))
        self.stays_stopped(marked, answered, mine)
        if r.random() < 0.3:
            self.is_allowed_again(mine)

    def is_off_or_named(self, results, mine: list[str]) -> None:
        outcomes = {(x.instrument, x.channel): x.outcome for x in results}
        away = self.away(mine)
        for key in away:
            assert outcomes.get(key) in ("failed", "unconfirmed"), f"{key} is on, and the result is {outcomes.get(key)}"
        for (ident, channel), outcome in outcomes.items():
            fine = ident not in self.wrong or self.wrong[ident] == "slow"
            blind = (ident, channel) == ("psu1", "CH3")
            assert outcome == ("unconfirmed" if blind else "confirmed") or not fine, f"{ident} {channel} is {outcome}"
        assert [x.outcome for x in results] == sorted((x.outcome for x in results),
                                                      key=["failed", "unconfirmed", "confirmed"].index)

    def in_the_right_order(self, marked: float, mine: list[str]) -> None:
        for ident in mine:
            if ident not in BOARDS or self.wrong.get(ident) in ("silent", "cable"):
                continue
            opened = [at for at, name, value in self.bench.rig.boards[ident].history
                      if at > marked and name == "dut_power" and value == "off"]
            if not opened:
                continue
            on, waited = self.power_on_at(opened[0], mine), opened[0] - marked
            assert not on or waited > 1.9, f"{ident} opens its relay after {waited:.2f} s, with {on} still on"
            slow = 1.0 if self.wrong.get(ident) == "slow" else 0.0
            assert waited < 2.0 + slow + SPARE_S, f"{ident} opens its relay after {waited:.2f} s"

    def stays_stopped(self, marked: float, answered: float, mine: list[str]) -> None:
        script = self.script
        self.all_is_well_again()
        wait_until(lambda: not self.away(mine), timeout=15)
        since = steady()
        time.sleep(0.1)
        script.over.set()
        for thread in script.threads:
            thread.join(20)
            assert not thread.is_alive(), "the script hangs"
        for ident in mine:
            for _ in range(4):
                script.tries(ident, self.r)
        for at, until, ident, what, came in script.asked:
            told = isinstance(came, ControlEnded) and "ripple_test.py was stopped from the MetriDeck window at" in str(came)
            if ident in script.closed or told or until < marked + 0.05:         # (the time of day is not that exact)
                continue
            # what was on its way may have been done just before, or have failed by itself
            was_done = at < marked + 0.05 and (came is None or ident in self.wrong)
            assert was_done or what == "off" and ident in POWER, \
                f"{ident}: {what}, from {at - marked:.3f} to {until - marked:.3f} s after the stop: {came!r}"
        assert not self.away(mine), "the script has changed something"
        back = [(at, x) for at, x in self.bench.log if at > since and x.split()[0] in mine and not x.endswith((" off", " fan 100"))]
        assert not back, f"changed after the stop: {back}"

    def is_allowed_again(self, mine: list[str]) -> None:
        allow_again(SCRIPT)
        # (where the OFF of CH3 waits for a person, nothing can be switched on; nor on a board that has just come back)
        mine = [ident for ident in mine if ident not in self.script.closed and self.wrong.get(ident) not in ("silent", "cable")
                and not any(o.needs_off for o in self.view(ident).outputs if ident == "psu1")]
        for ident in mine:
            self.goes_on_again_with(ident)
        assert {ident for ident, _name in self.away(mine)} == set(mine), "allowed again, and yet it cannot switch on"


    def goes_on_again_with(self, ident: str) -> None:
        """A setting that was lost on its way may still arrive for some seconds: until then ON is refused, and once
        the settings may have changed, too, until they have been looked at."""
        c, until = self.script.clients[ident], steady() + 5
        while True:
            c.status() if ident in POWER else c.refresh()
            try:
                return self.script.switch_on(ident, self.r)
            except (UncertainExecution, StaleDecision) as exc:
                if self.wrong.get(ident) != "lost" or steady() > until:
                    raise
                self.say(f"allowed again: {exc}")
                time.sleep(0.2)


@pytest.mark.parametrize("number", range(MANY))        # (each with a folder of its own: what stays on is noted there)
def test_a_program_can_be_stopped_at_any_time(make_bench, as_process, monkeypatch, number):
    monkeypatch.setattr(bench_module, "WITHIN_S", 4.0)
    case = Case(number, make_bench, as_process)
    try:
        case.run()
    except (AssertionError, DsoError) as exc:
        raise AssertionError(f"case {number}: {type(exc).__name__}: {exc}\n{case.story}\n{case.bench.log}\n"
                             f"{case.script.asked[-12:]}") from exc
    finally:
        case.all_is_well_again()
        case.script.over.set()
        for thread in case.script.threads:
            if thread.ident is not None:
                thread.join(20)
