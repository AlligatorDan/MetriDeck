"""Several programs at once on threads, against the output engine and the simulators. Each program draws what it does
from its seed; the order in which their calls meet is up to the system, so the same seed can pass once and fail the next
time. `test_random_programs.py` has the runs that can be repeated exactly.

    METRIDECK_RANDOM_PROGRAMS=2000 python -m pytest -n auto tests/outputs/test_concurrent_programs.py"""
from __future__ import annotations

import os
import random
import threading
import time
import traceback

import pytest

from metrideck.drivers.scpi_profile import LOAD_INPUT
from metrideck.errors import DsoError

from .rig import LOAD, SUPPLY, Bench

CHANNELS = {SUPPLY: ["CH1", "CH2"], LOAD: [LOAD_INPUT]}
FIRST = int(os.environ.get("METRIDECK_RANDOM_FIRST", "0"))
PROGRAMS = int(os.environ.get("METRIDECK_RANDOM_PROGRAMS", "60"))
CHUNK = 10


def _slow_disk(b: Bench, rng: random.Random):
    """The records are written slowly, sometimes (real seconds, on the writer thread)."""
    real = b.record

    def write(records, latch):
        if rng.random() < 0.3:
            time.sleep(rng.choice([0.002, 0.01, 0.03]))
        real(records, latch)
    b.engine._on_state = write


def _program(b: Bench, model: str, seed: int, n: int, out: dict) -> None:
    rng = random.Random(seed)
    chans = CHANNELS[model]
    name = f"P{seed}"
    s = b.session(name, keep_outputs_on=rng.random() < 0.3)
    revs: list[int] = []
    out["sessions"].append(s)
    try:
        for _ in range(n):
            ch = rng.choice(chans)
            op = rng.choices(["on", "off", "set", "safe", "rearm", "override", "end", "poll"],
                             [6, 4, 3, 0.4, 3, 1, 1, 3])[0]
            try:
                if op == "on":
                    if model == SUPPLY:
                        b.on(s, ch, volts=rng.choice([3, 9]), amps=rng.choice([0.5, 1]))
                    else:
                        b.engine.apply_load(s, b.auth(s), on=True, mode="CC", level=rng.choice([0.5, 2]))
                elif op == "off":
                    if model == SUPPLY:
                        b.engine.apply(s, None, ch, on=False)
                    else:
                        b.engine.apply_load(s, None, on=False)
                elif op == "set":
                    if model == SUPPLY:
                        b.apply(s, ch, volts=rng.choice([4, 28]))
                    else:
                        b.engine.apply_load(s, b.auth(s), mode="CR", level=rng.choice([2, 7]))
                elif op == "safe":
                    revs.append(b.engine.safe_state(s).revision)
                    out["stops"].append((revs[-1], len(b.sim.trace)))           # (it was done by then)
                elif op == "rearm":
                    revision, begun = max(revs) if revs else 0, len(b.sim.trace)
                    b.engine.rearm(s, revision)
                    out["rearms"].append((revision, begun))                     # (it cannot have counted before that)
                elif op == "override":
                    st = b.engine.status(s, measure=False)
                    if st.controller:
                        b.engine.override(s, expected_controller=st.controller, expected_epoch=st.epoch)
                elif op == "end":
                    b.engine.end_session(s, clean=rng.random() < 0.5)
                    s = b.session(f"{name}.{rng.random():.6f}")
                    out["sessions"].append(s)
                elif op == "poll":
                    b.engine.status(s, measure=False)
            except DsoError as exc:
                out["refused"].append(f"{op}: {type(exc).__name__}")
    except Exception as exc:  # noqa: BLE001 - reported by the test
        out["unexpected"].append(f"{name} {op} on {ch}: {exc!r}\n{traceback.format_exc()}")


def _watch(b: Bench, out: dict, done: threading.Event) -> None:
    """Snapshots of the engine's view while the programs run; each one is taken under the engine's lock."""
    while not done.is_set():
        st = b.engine.view()
        if st.pending_stops == 0 and st.latched and st.stop_revision > 0:
            for o in st.outputs:
                if o.state == "on" and not o.uncertain and not o.needs_off:
                    out["watch"].append(f"latched with {o.channel} reported ON (epoch {st.epoch}, seq {st.seq}, "
                                        f"rev {st.stop_revision}, pend {st.pending_stops}, ctl {st.controller}, "
                                        f"resp {o.responsible}, phys {b.sim.is_on(o.channel)}, unc {o.uncertain}, "
                                        f"fresh_state {o.state})")
        if st.controller is not None and not b.engine._sessions[st.controller].alive:
            out["watch"].append(f"controller {st.controller} is ended but still holds control (seq {st.seq})")
        time.sleep(0.001)


def run_seed(model: str, seed: int) -> tuple[Bench, dict, list[str]]:
    rng = random.Random(seed * 7919 + 1)
    b = Bench(model)
    _slow_disk(b, rng)
    # one wrong-or-lost command per run at most, so that the engine is not asked to hold against everything at once
    if rng.random() < 0.3:
        cmd = b.engine.profile.switch_command(CHANNELS[model][0] if model == SUPPLY else LOAD_INPUT, False)
        b.sim.ignore(cmd, 1)
    out = {"sessions": [], "refused": [], "unexpected": [], "stops": [], "rearms": [], "watch": []}
    done = threading.Event()
    watcher = threading.Thread(target=_watch, args=(b, out, done), daemon=True)
    watcher.start()
    threads = [threading.Thread(target=_program, args=(b, model, seed * 100 + i, 25, out), daemon=True)
               for i in range(rng.randint(2, 5))]
    for t in threads:
        t.start()
    hung = []
    for t in threads:
        t.join(8)
        if t.is_alive():
            hung.append(t.name)
    done.set()
    watcher.join(5)
    problems = [f"hang: {hung}"] if hung else []
    problems += out["unexpected"]
    problems += sorted(set(out["watch"]))[:10]
    # Safe State must hold: no ON reaches the instrument after a Safe State until a rearm of that one, or of a later one.
    # A program can be held up between a call and its note of it. So a Safe State is noted after its call and a rearm
    # before, and they are told apart by their revisions, not by the order of the notes.
    for e in b.sim.trace:
        if e.kind == "physical" and e.on:
            stopped = max((rev for rev, done_at in out["stops"] if done_at < e.seq), default=0)
            if stopped > max((rev for rev, begun in out["rearms"] if begun <= e.seq), default=0):
                problems.append(f"ON reached {e.channel} (trace seq {e.seq}) after Safe State {stopped} and before a rearm "
                                f"of it: stops {out['stops']}, rearms {out['rearms']}")
    if not hung:
        # the programs end, one by one (not clean), then look at what is left on
        for s in out["sessions"]:
            try:
                b.engine.end_session(s, clean=False, timeout=20)
            except DsoError:
                pass
            except Exception as exc:  # noqa: BLE001
                problems.append(f"end {s}: {exc!r}")
        st = b.engine.view()
        for o in st.outputs:
            phys_on = b.sim.is_on(o.channel)
            if phys_on and o.state == "off":
                problems.append(f"{o.channel}: physically ON but reported {o.state} (needs_off={o.needs_off}, "
                                f"responsible={o.responsible})")
            if st.latched and phys_on:
                problems.append(f"{o.channel}: Safe State latched but physically ON")
    return b, out, problems


@pytest.mark.parametrize("model", [SUPPLY, LOAD], ids=["supply", "load"])
@pytest.mark.parametrize("first", range(FIRST, FIRST + PROGRAMS, CHUNK))
def test_programs_at_the_same_time(model, first):
    for seed in range(first, min(first + CHUNK, FIRST + PROGRAMS)):
        b, _out, problems = run_seed(model, seed)
        if not any("hang" in p for p in problems):
            b.engine.close()
        assert not problems, "\n".join([f"seed {seed} {model}", *problems])
