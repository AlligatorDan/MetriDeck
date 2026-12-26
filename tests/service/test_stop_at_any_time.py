"""The service is stopped at any time, whatever is on, by whom, and whatever goes wrong with a supply just then. In real time.

A number stands for one bench and what happens to it. The rules, held against what the outputs really did:

* **Nobody is surprised.** If a supply or load is on when a relay opens, or stays on although a board was connected, whoever
  stopped the service has been told, unless nobody could know: a button pressed at an instrument that does not answer.
* **No false alarm.** What answers and is off, or goes off in time, is not named.
* **Refused means that nothing has changed**, and two who stop it at the same time do not get in each other's way.
* **It does not take long**: a supply that hangs holds the relays up for 2 s at most, and only if it has something to do."""
from __future__ import annotations

import contextlib
import os
import random
import threading
import time

import pytest

from metrideck.auxio.contact import steady
from metrideck.errors import DsoError
from metrideck.outputs.client import OutputClient
from metrideck.service import bench as bench_module
from metrideck.service.client import RemoteTransport

from . import test_bench_safe
from .conftest import wait_until
from .test_bench_safe import ONE_OUTPUT, WITH_A_BLIND_ONE, Bench

make_bench = test_bench_safe.make_bench             # a fixture
MANY = int(os.environ.get("METRIDECK_RANDOM_STOPS", "80"))
SPARE_S = 1.5                                       # a busy PC


def channels_of(sim) -> list[str]:
    return [*sim.outputs] or ["input"]


class Case:
    def __init__(self, number: int, make_bench) -> None:
        self.r = r = random.Random(number)
        self.bench: Bench = make_bench(supply=r.choice([ONE_OUTPUT, WITH_A_BLIND_ONE]))
        self.story: list[str] = []
        self.programs: dict[tuple[str, str], OutputClient] = {}
        self.keeps: set[tuple[str, str]] = set()        # those of them that want it to stay on, however they end
        self.unseen: set[tuple[str, str]] = set()       # switched at the instrument itself, and nobody has looked since
        self.blind = {("psu1", "CH3")}                  # it cannot say how it is
        self.answers = {"psu1": True, "load1": True}
        self.answers_late: set[str] = set()
        self.stay: list = []
        self.said: list[tuple[str, str]] = []           # (accepted or refused, what was said)
        self.meanwhile = False
        self.may_wait = False                           # there is something to switch off first, or to decide about it

    def say(self, what: str) -> None:
        self.story.append(what)

    # ---- how the bench is ----------------------------------------------------------------------------------------
    def sim(self, ident: str):
        return self.bench.rig.power[ident]

    def program(self, ident: str, **kw) -> OutputClient:
        c = OutputClient.connect(self.bench.rig.endpoint, ident, name=f"the {ident} script", **kw)
        self.bench._programs.append(c)
        return c

    def switch_on(self, c: OutputClient, ident: str, channel: str) -> None:
        if ident == "load1":
            c.apply_load(mode="CC", level=0.5, on=True)
        else:
            c.apply(channel, on=True)

    def one_output(self, ident: str, channel: str) -> None:
        key, holder = (ident, channel), next(((key, c) for key, c in self.programs.items() if key[0] == ident), None)
        how = self.r.choice(["left on", "left on", "a program", "a program", "keeps it on", "button", "button, seen", "button off",
                             "is off", "never used"] if holder is None else ["the same program", "button", "never used"])
        self.say(f"{ident} {channel}: {how}")
        if how == "never used":
            return
        if holder is not None:                          # (one program controls all of it)
            if how == "button":
                self.press(key, True)
                return
            self.switch_on(holder[1], ident, channel)
            self.programs[key] = holder[1]
            self.keeps |= {key} if holder[0] in self.keeps else set()
            return
        c = self.program(ident, keep_outputs_on=how == "keeps it on")
        c.status()
        if how in ("left on", "a program", "keeps it on", "button off"):
            self.switch_on(c, ident, channel)
        if how in ("a program", "keeps it on"):
            self.programs[key] = c
            self.keeps |= {key} if how == "keeps it on" else set()
            return
        if how in ("button", "button, seen"):
            self.press(key, True)
        if how == "button, seen":
            c.status()
            self.unseen -= {key} - self.blind
        c.close()
        if how == "button off":
            self.press(key, False)

    def press(self, key: tuple[str, str], on: bool) -> None:
        ident, channel = key
        if self.sim(ident).is_on(channel) != on:
            self.sim(ident).press(channel, on)
            self.unseen.add(key)

    def one_board(self, ident: str) -> None:
        how = self.r.choice(["on", "on", "a program", "looked at", "never used"])
        self.say(f"{ident}: {how}")
        if how in ("on", "a program"):
            self.bench.relay_on(ident)
        elif how == "looked at":
            self.bench.rig.client("looks", instrument=ident).refresh()
        if how != "a program":
            while self.bench.rig.clients:
                self.bench.rig.clients.pop().close()
        else:
            self.stay += self.bench.rig.clients         # (connected until the bench is cleared away)
            self.bench.rig.clients.clear()

    def goes_wrong(self) -> None:
        for ident in ("psu1", "load1"):
            what = self.r.choice(["fine", "fine", "fine", "slow", "hangs", "lost"])
            self.say(f"{ident} is {what}")
            if what == "fine":
                continue
            self.answers[ident] = what == "slow"
            if what == "slow":
                self.answers_late.add(ident)

            def hook(_cmd, conn, what=what) -> None:
                if what == "lost":
                    conn.lost = True
                else:
                    self.let_go.wait(0.15 if what == "slow" else 4.0)
            self.sim(ident).hook = hook

    # ---- somebody stops it ---------------------------------------------------------------------------------------
    @property
    def let_go(self) -> threading.Event:
        if not self.bench._held:
            self.bench._held.append(threading.Event())
        return self.bench._held[0]

    def stop(self, force: bool) -> None:
        try:
            t = RemoteTransport.connect(self.bench.rig.endpoint, name="stops it", kind="gui")
        except DsoError as exc:
            self.said.append(("too late", str(exc)))
            return
        try:
            self.said.append(("accepted", t.shutdown(force)))
        except DsoError as exc:
            self.said.append(("refused", str(exc)))
        finally:
            with contextlib.suppress(DsoError):
                t.close()

    def something_else(self) -> None:
        """While the service is looking."""
        what = self.r.choice(["nothing", "nothing", "keeps it on", "relay on", "closes"])
        time.sleep(self.r.choice([0.02, 0.1, 0.3]))
        self.say(f"meanwhile: {what}")
        with contextlib.suppress(DsoError):
            if what == "keeps it on" and self.programs:
                self.programs[self.r.choice([*self.programs])].set_keep_outputs_on(True)
            elif what == "relay on":
                self.bench.relay_on("fixture")
            elif what == "closes" and self.programs:
                closed = self.programs[self.r.choice([*self.programs])]
                closed.close()
                self.programs = {key: c for key, c in self.programs.items() if c is not closed}
            else:
                return
            self.meanwhile = True

    def on(self) -> set[tuple[str, str]]:
        return {(ident, ch) for ident, sim in self.bench.rig.power.items() for ch in channels_of(sim) if sim.is_on(ch)}

    def on_at(self, at: float) -> set[tuple[str, str]]:
        """What was on then."""
        on = self.on()
        for ident, sim in self.bench.rig.power.items():
            for when, channel, what in reversed(sim.changes):
                if when > at:
                    (on.add if what == "off" else on.discard)((ident, channel))
        return on

    def run(self) -> None:
        r, bench = self.r, self.bench
        for ident, channel in (("psu1", "CH1"), ("psu1", "CH3"), ("load1", "input")):
            if channel in channels_of(self.sim(ident)):
                self.one_output(ident, channel)
        for ident in ("fixture", "module"):
            self.one_board(ident)
        self.goes_wrong()
        connected = [ident for ident in ("fixture", "module") if bench.rig.service._slots[ident].board.view().contact != "closed"]
        busy = {ident for (ident, _ch), c in self.programs.items() if not self.answers[ident]}
        force, both = r.random() < 0.5, r.random() < 0.25
        self.say(f"stopped{' by force' if force else ''}{' twice' if both else ''}")
        self.may_wait = bool(self.programs)             # (also if one of them ends meanwhile: that takes its instrument's time)
        begun, changes, on = steady(), len(bench.log), self.on()
        threads = [threading.Thread(target=self.stop, args=(force,)) for _ in range(1 + both)]
        threads.append(threading.Thread(target=self.something_else))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert self.said, "no answer"
        answers = {answer for answer, _said in self.said}
        said = " ".join(words for _answer, words in self.said)
        assert "stops it" not in said, f"they refuse each other: {self.said}"
        if answers == {"refused"}:
            time.sleep(0.1)
            assert not bench.rig.service.is_stopped() and (self.meanwhile or len(bench.log) == changes), "refused, and yet it acts"
            assert said
        else:
            assert force or "clients connected" not in said
            wait_until(bench.rig.service.is_stopped, timeout=40)
            self.look_at_what_happened(said, begun, bool(connected), busy)
        self.no_false_alarm(said, on)

    def named(self, key: tuple[str, str], said: str) -> bool:
        return f"{key[0]} {key[1]} is on" in said or f"{key[0]} {key[1]} may be on" in said

    def look_at_what_happened(self, said: str, begun: float, connected: bool, busy: set[str]) -> None:
        opened = [(at, what) for at, what in self.bench.log if at > begun and what.endswith("dut_power off")]
        under_load = set().union(*(self.on_at(at) for at, _what in opened)) if opened else set()
        for key in under_load | (self.on() if connected else set()):
            nobody_can_know = key in self.unseen and (not self.answers[key[0]] or key in self.blind)
            assert self.named(key, said) or nobody_can_know or self.meanwhile, f"{key} is on, and nobody has said so"
        for at, what in opened:
            limit = bench_module._LOOK_S + (2.0 if self.may_wait else 0.0) + (1.0 if self.answers_late else 0.0) + SPARE_S
            assert at - begun < limit, f"{what} after {at - begun:.1f} s"
        assert busy or not opened or min(at for at, _ in opened) - begun < bench_module._LOOK_S + 1.0 + SPARE_S

    def no_false_alarm(self, said: str, on: set[tuple[str, str]]) -> None:
        for ident, sim in self.bench.rig.power.items():
            for channel in channels_of(sim):
                key = ident, channel
                if self.named(key, said) and self.answers[ident] and key not in self.blind and not self.meanwhile:
                    assert key in on, f"{key} is off, and yet: {said}"
                    ends = key in self.programs and key not in self.keeps
                    assert not ends, f"{key} goes off when its program ends, and yet: {said}"


@pytest.mark.parametrize("number", range(MANY))        # (each with a folder of its own: what stays on is noted there)
def test_whoever_stops_the_service_knows_what_stays_on(make_bench, number):
    case = Case(number, make_bench)
    try:
        case.run()
    except (AssertionError, DsoError) as exc:
        raise AssertionError(f"case {number}: {type(exc).__name__}: {exc}\n{case.story}\n{case.said}\n{case.bench.log}") from exc
    finally:
        case.let_go.set()
        for c in case.stay:
            c.abort()
