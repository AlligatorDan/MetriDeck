"""Random programs on a supply or a load, with any number of faults of the fault model at once (at most one false OFF,
and the service dies at most once), judged by its rules (`test_fault_model.py`). Up to two programs at a time switch,
set, open and finish blocks, override each other, ask for a Safe State, and end, cleanly or not.

A run is its seed, so a failure can be repeated: `run_seed(1234)`. For more of them than the suite takes time for:

    METRIDECK_RANDOM_PROGRAMS=100000 python -m pytest -n auto tests/outputs/test_random_programs.py

(`METRIDECK_RANDOM_FIRST`: the first seed.)"""
from __future__ import annotations

import logging
import os
import random

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError

from .test_fault_model import ANY, BASES, LOAD, QUERIES, SUPPLY, WRITES, World

FIRST = int(os.environ.get("METRIDECK_RANDOM_FIRST", "0"))
PROGRAMS = int(os.environ.get("METRIDECK_RANDOM_PROGRAMS", "1000"))
CHUNK = 125


class _Faults:
    """What goes wrong at an exchange (as the dict of faults of a `World`): drawn when it comes to it."""

    def __init__(self, rng: random.Random) -> None:
        self.rng, self.world = rng, None
        self.rate = rng.choice([0, 0.02, 0.05, 0.15, 0.4])
        self.false_off, self.death = rng.random() < 0.7, rng.random() < 0.2
        self.happened: dict[int, str] = {}

    def get(self, i: int) -> str | None:
        kind = self.world.kinds[i]
        if self.rng.random() >= self.rate:
            return None
        pool = [f for f in (WRITES if kind == "write" else QUERIES) if f not in ANY]
        if kind == "state" and self.false_off:
            pool += ["false-off"] * 3
        if self.death and self.rng.random() < 0.1:
            pool = list(ANY)
        fault = self.happened[i] = self.rng.choice(pool)
        self.false_off = self.false_off and fault != "false-off"
        self.death = self.death and fault not in ANY
        return fault


class _Programs:
    WHAT = {"on": 6, "on with settings": 3, "set": 6, "set again": 1, "off": 4, "off with settings": 2, "begin": 3,
            "finish": 4, "override": 1, "safe state": 0.5, "end": 2, "status": 1, "wait": 1}

    def __init__(self, rng: random.Random, world: World) -> None:
        self.rng, self.w = rng, world
        self.open: dict[str, bool] = {}         # a session -> does it keep its outputs on
        self.blocks: dict[str, str] = {}
        self.count = 0
        self.did: list[tuple] = []

    def settings(self) -> dict:
        pick = self.rng.choice
        if self.w.load:
            return {"mode": pick(["CC", "CR", "CV"]), "level": pick([0.5, 2, 7])}
        return pick([{"volts": pick([3, 9, 30])}, {"volts": pick([4, 28]), "amps": pick([0.5, 2])}])

    def step(self) -> None:
        rng, w = self.rng, self.w
        if not self.open or len(self.open) < 2 and rng.random() < 0.15:
            self.count += 1
            keeps = rng.random() < 0.3
            self.open[w.open(f"P{self.count}", keep_outputs_on=keeps)] = keeps
            self.did.append(("open", keeps))
            return
        s, ch = rng.choice(list(self.open)), LOAD_INPUT if w.load else rng.choice(["CH1", "CH2"])
        what = rng.choices(list(self.WHAT), list(self.WHAT.values()))[0]
        kw = self.settings() if what.endswith("settings") or what.startswith("set") else {}
        self.did.append((len(w.heard), s, what, ch, kw))
        if what.startswith("on"):
            w.on(s, ch, **kw)
        elif what.startswith("off"):
            w.off(s, ch, **kw)
        elif what.startswith("set"):
            w.set(s, ch, renew=what == "set again", **kw)
        elif what == "begin" and s not in self.blocks:
            handle = w.begin(s)
            if handle:
                self.blocks[s] = handle
        elif what == "finish" and s in self.blocks:
            w.finish(s, self.blocks.pop(s), normal=rng.random() < 0.7)
        elif what == "override":
            self.override(s)
        elif what == "safe state":
            self.safe_state(s)
        elif what == "end":
            self.end(s, clean=rng.random() < 0.6)
        elif what == "status":
            w._try(lambda: w.engine.status(s))
        elif what == "wait":
            w.clock.sleep(rng.choice([0.1, 1, 5, 40]))

    def override(self, s: str) -> None:
        w, view = self.w, self.w.engine.view()
        if view.controller in (None, s):
            return
        w.asked_off(*[c for c in w.channels if w.engine._outputs[c].responsible == view.controller])
        got = w._try(lambda: w.engine.override(s, expected_controller=view.controller, expected_epoch=view.epoch))
        if not isinstance(got, Exception):
            w.results(got.results)

    def safe_state(self, s: str) -> None:
        w = self.w
        w.asked_off(*w.channels)
        got = w._try(lambda: w.engine.safe_state(s))
        if isinstance(got, Exception):
            return
        w.results(got.results)
        if "CH3" in w.engine._outputs:
            w._try(lambda: w.engine.acknowledge_off(s, "CH3"))
        if self.rng.random() < 0.8:
            w._try(lambda: w.engine.rearm(s, got.revision))

    def end(self, s: str, *, clean: bool) -> None:
        self.blocks.pop(s, None)
        self.did.append(("end", s, clean))
        self.w.end(s, clean=clean, keeps=self.open.pop(s))


def run_seed(seed: int) -> tuple[World, list]:
    rng = random.Random(seed)
    model, faults = rng.choice([SUPPLY, SUPPLY, LOAD]), _Faults(rng)
    world = faults.world = World(model, rng.choice([BASES[0], *BASES]), faults, stops=False)
    programs = _Programs(rng, world)
    try:
        for _ in range(rng.randint(3, 25)):
            programs.step()
        for s in list(programs.open):
            programs.end(s, clean=rng.random() < 0.5)
    except DsoError as exc:
        world.problems.append(f"a program got {exc!r} where nothing is raised")
    world.settle()
    return world, [f"{world.base}, faults {faults.happened}", *programs.did]


@pytest.fixture(autouse=True)
def _quiet():
    """Every fault is logged: here that is only a lot of text."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@pytest.mark.parametrize("first", range(FIRST, FIRST + PROGRAMS, CHUNK))
def test_random_programs_with_faults(first):
    for seed in range(first, min(first + CHUNK, FIRST + PROGRAMS)):
        world, did = run_seed(seed)
        assert not world.problems, "\n".join(map(str, (f"seed {seed}", *did, *world.problems)))
