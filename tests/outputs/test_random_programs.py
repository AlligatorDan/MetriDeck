"""Random programs on a supply or a load, with any number of faults of the fault model at once (but at most one wrong
reply, one lost answer, and two deaths of the service), judged by its rules (`test_fault_model.py`). Up to two programs
at a time switch, set, open and finish blocks, override each other, ask for a Safe State, and end, cleanly or not. After
a restart others go on.

A run is its seed, so a failure can be repeated: `run_seed(1234)`. For more of them than the suite takes time for:

    METRIDECK_RANDOM_PROGRAMS=100000 python -m pytest -n auto tests/outputs/test_random_programs.py

(`METRIDECK_RANDOM_FIRST`: the first seed.)"""
from __future__ import annotations

import os
import random

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError

from .test_fault_model import BASES, _quiet  # noqa: F401 - the fixture
from .world import DIES, LOAD, SUPPLY, WRONG, World

FIRST = int(os.environ.get("METRIDECK_RANDOM_FIRST", "0"))
PROGRAMS = int(os.environ.get("METRIDECK_RANDOM_PROGRAMS", "1000"))
CHUNK = 125


class _Faults:
    """What goes wrong at an exchange (as the dict of faults of a `World`): drawn when it comes to it."""

    def __init__(self, rng: random.Random) -> None:
        self.rng, self.world = rng, None
        self.rate = rng.choice([0, 0.02, 0.05, 0.15, 0.4])
        self.wrong, self.deaths = rng.random() < 0.7, rng.choice([0, 0, 0, 1, 2])
        self.happened: dict[int, str] = {}

    def get(self, i: int) -> str | None:
        if self.rng.random() >= self.rate:
            return None
        can = self.world.options[i]
        lies = [f for f in can if f.startswith(WRONG)]
        pool = [f for f in can if f not in DIES and f not in lies]
        if self.wrong:
            pool += lies * 3
        if self.deaths and self.rng.random() < 0.1:
            pool = list(DIES)
        fault = self.happened[i] = self.rng.choice(pool)
        self.wrong = self.wrong and not fault.startswith(WRONG)
        self.deaths -= fault in DIES
        return fault


class _Programs:
    WHAT = {"on": 6, "on with settings": 3, "on as seen before": 1, "set": 6, "set again": 1, "off": 4,
            "off with settings": 2, "begin": 3, "finish": 4, "override": 1, "safe state": 0.5, "end": 2, "look": 2,
            "a person looks": 1, "wait": 1}

    def __init__(self, rng: random.Random, world: World) -> None:
        self.rng, self.w = rng, world
        self.uses_ch3 = rng.random() < 0.25     # (once that is on, a person has to say that it is off: that ends much)
        self.open: list[str] = []
        self.blocks: dict[str, str] = {}
        self.count = 0
        self.did: list[tuple] = []

    def settings(self) -> dict:
        pick = self.rng.choice
        if self.w.load:
            return {"mode": pick(["CC", "CR", "CV"]), "level": pick([0.5, 2, 7])}
        return pick([{"volts": pick([3, 9, 30])}, {"volts": pick([4, 28]), "amps": pick([0.5, 2])}])

    def seen_before(self) -> dict:
        """What an ON is decided on, which may be long over."""
        pick = self.rng.choice
        if self.w.load:
            return {"expected_mode": pick(["CC", "CR", "CV"]), "expect_level": pick([0.5, 2, 7])}
        return {"expect_volts": pick([3, 4, 5, 9, 28, 30]), "expect_amps": pick([0.5, 1, 2])}

    def step(self) -> None:
        rng, w = self.rng, self.w
        if w.life.dead:
            self.did.append((len(w.sent), "restart"))
            w.restart()
        self.open = [s for s in self.open if s not in w.gone]
        if not self.open or len(self.open) < 2 and rng.random() < 0.15:
            self.count += 1
            keeps = rng.random() < 0.3
            self.open.append(w.open(f"P{self.count}", keep_outputs_on=keeps))
            self.did.append(("open", self.open[-1], keeps))
            return
        s, ch = rng.choice(self.open), LOAD_INPUT if w.load else rng.choice(["CH1", "CH2"])
        what = rng.choices(list(self.WHAT), list(self.WHAT.values()))[0]
        if self.uses_ch3 and not w.load and what in ("on", "off", "a person looks") and rng.random() < 0.5:
            ch = "CH3"
        kw = (self.settings() if what.endswith("settings") or what.startswith("set") else
              self.seen_before() if what == "on as seen before" else {})
        self.did.append((len(w.sent), s, what, ch, kw))
        if what.startswith("on"):
            w.on(s, ch, **kw)
        elif what.startswith("off"):
            w.off(s, ch, **kw)
        elif what.startswith("set"):
            w.set(s, ch, renew=what == "set again", **kw)
        elif what == "begin":
            handle = w.begin(s)
            if handle:
                self.blocks[s] = handle
        elif what == "finish" and s in self.blocks:
            w.finish(s, self.blocks.pop(s), normal=rng.random() < 0.7)
        elif what == "override":
            w.override(s)
        elif what == "safe state":
            w.safe_state(s, rearms=rng.random() < 0.8)
        elif what == "end":
            clean = rng.random() < 0.6
            self.did.append(("clean" if clean else "not clean",))
            w.end(s, clean=clean)
        elif what == "a person looks":
            w.person(s, ch)
        elif what == "look":
            w.look(s)
        elif what == "wait":
            w.clock.sleep(rng.choice([0.1, 1, 5, 40]))


def run_seed(seed: int) -> tuple[World, list]:
    rng = random.Random(seed)
    faults = _Faults(rng)
    kw = {"lost_answer": rng.choice([None, None, rng.randrange(12)]),
          "dies_at": (rng.randrange(40), rng.choice(DIES)) if rng.random() < 0.1 else None}
    world = faults.world = World(rng.choice([SUPPLY, SUPPLY, LOAD]), rng.choice([BASES[0], *BASES]), faults, **kw)
    programs = _Programs(rng, world)
    try:
        for _ in range(rng.randint(3, 25)):
            programs.step()
        for s in programs.open:
            world.end(s, clean=rng.random() < 0.5)
    except DsoError as exc:
        world.problems.append(f"a program got {exc!r} where nothing is raised")
    world.settle()
    return world, [f"{world.base}, {kw}, faults {faults.happened}", *programs.did]


@pytest.mark.parametrize("first", range(FIRST, FIRST + PROGRAMS, CHUNK))
def test_random_programs_with_faults(first):
    for seed in range(first, min(first + CHUNK, FIRST + PROGRAMS)):
        world, did = run_seed(seed)
        assert not world.problems, "\n".join(map(str, (f"seed {seed}", *did, *world.problems)))
