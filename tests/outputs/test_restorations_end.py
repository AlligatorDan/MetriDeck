"""Sixth review, batch 2 (engine): a restoration is retired on every path it ends by, so the end of its session
switches off only what a restoration still undecided may switch back on; an ON that was never sent is not counted
as switched on in its block; and an Override has a deadline of its own."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.errors import ScopeTimeout, UncertainExecution

from .test_control_and_ends import _catch, _in_thread
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


# ---- R9: an Override has a deadline of its own ----------------------------------------------------------------
def test_an_override_whose_deadline_passed_before_it_was_admitted_changes_nothing(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    v = bench.engine.view()
    out = _catch(lambda: bench.engine.override(b, expected_controller=v.controller, expected_epoch=v.epoch,
                                               deadline=time.perf_counter() - 0.01))
    assert isinstance(out, ScopeTimeout), out
    assert bench.sim.is_on("CH1") and bench.engine.view().controller == a


def test_an_override_whose_deadline_passes_while_it_switches_off_hands_nothing_over(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a)
    v = bench.engine.view()
    inside, gate = threading.Event(), threading.Event()

    def hold(cmd, _conn):
        if cmd == "OUTPut CH1,OFF" and not inside.is_set():
            inside.set()
            gate.wait(5)
    bench.sim.hook = hold
    t, out = _in_thread(lambda: bench.engine.override(b, expected_controller=v.controller, expected_epoch=v.epoch,
                                                      deadline=time.perf_counter() + 0.1))
    assert inside.wait(5)
    t.join(5)
    assert isinstance(out[0], UncertainExecution), out[0]
    gate.set()
    bench.engine.status(b)
    assert not bench.sim.is_on("CH1")              # the OFF it admitted in time still went out
    assert bench.engine.view().controller is None   # but control was not handed over after its time
