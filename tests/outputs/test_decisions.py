"""Second review (Astra, 2026-12-20), group 2: a decision counts only for what was known when it was taken.

- An OFF that somebody else demanded (a Safe State, an Override, recovery after a restart, the clean-up of a
  program that ended) and that is not confirmed blocks every change, also by the program that had control (H5).
- A person's word that an output is off is about the OFF they looked at: one that a newer OFF overtook while it
  waited is refused (H14).
- An Override hands control over only if nothing else changed after it was admitted (M8).
- Safe State revisions are never used twice for one instrument, also across restarts (M8)."""
from __future__ import annotations

import pytest

from metrideck.errors import ControlDenied, StaleDecision
from metrideck.outputs.engine import OutputEngine
from metrideck.outputs.profile import compiled

from .test_control_and_ends import Hold, _catch, _in_thread
from .test_engine import Bench


@pytest.fixture
def bench():
    b = Bench()
    yield b
    b.engine.close()


def _gen(bench, ch: str) -> int:
    return bench.engine.view().output(ch).off_generation


# ---- H5: an OFF somebody else demanded blocks everybody ----------------------------------------------------
def test_after_a_safe_state_the_program_in_control_waits_for_ch3_too(bench):
    a = bench.session("A")
    bench.on(a, "CH3")
    stop = bench.engine.safe_state(a)
    bench.engine.rearm(a, stop.revision)
    with pytest.raises(ControlDenied, match="CH3"):
        bench.on(a, "CH1")
    assert not bench.sim.is_on("CH1")
    bench.engine.acknowledge_off(a, "CH3", generation=_gen(bench, "CH3"))
    bench.on(a, "CH1")
    assert bench.sim.is_on("CH1")


def test_after_an_override_that_could_not_confirm_ch3_the_old_controller_cannot_take_it_back(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH3")
    bench.sim.ignore("OUTPut CH3,OFF", count=10)
    result = bench.engine.override(b, expected_controller=a, expected_epoch=bench.engine.view().epoch)
    assert not result.granted and result.open == ("CH3",)
    with pytest.raises(ControlDenied, match="CH3"):
        bench.engine.apply(a, bench.auth(a), "CH1", on=True, renew=True)
    assert not bench.sim.is_on("CH1")


def test_a_program_that_switched_its_own_output_off_may_go_on_with_the_others(bench):
    a = bench.session("A")
    bench.on(a, "CH3")
    bench.engine.apply(a, bench.auth(a), "CH3", on=False)      # its own OFF: it answers for CH3 itself
    bench.on(a, "CH1")
    assert bench.sim.is_on("CH1")


# ---- H14: a person's word is about the OFF they saw ---------------------------------------------------------
def test_a_confirmation_overtaken_by_a_newer_safe_state_is_refused(bench):
    a, b = bench.session("A"), bench.session("B")
    bench.on(a, "CH3")
    bench.engine.apply(a, bench.auth(a), "CH3", on=False)
    seen = _gen(bench, "CH3")
    with Hold(bench):
        t, out = _in_thread(lambda: bench.engine.acknowledge_off(a, "CH3", generation=seen))
        while bench.engine._queue.empty():
            pass
        stop = bench.engine.request_safe_state(b)
    t.join(10)
    revision = stop.result(10).revision
    assert isinstance(out[0], StaleDecision)
    bench.engine.rearm(a, revision)
    with pytest.raises(ControlDenied, match="CH3"):
        bench.on(a, "CH1")
    bench.engine.acknowledge_off(a, "CH3", generation=_gen(bench, "CH3"))
    bench.on(a, "CH1")


# ---- M8: an Override is granted only on what it was admitted on ---------------------------------------------
def test_an_override_is_not_granted_if_somebody_switched_off_after_it_was_admitted(bench):
    a, x, d = bench.session("A"), bench.session("X"), bench.session("D")
    bench.on(a)
    epoch = bench.engine.view().epoch
    with Hold(bench):
        t, out = _in_thread(lambda: bench.engine.override(x, expected_controller=a, expected_epoch=epoch))
        while bench.engine.view().epoch == epoch:
            pass
        off = bench.engine.submit_apply(d, None, "CH2", on=False)
    t.join(10)
    off.result(10)
    assert not out[0].granted and out[0].why
    assert bench.engine.view().controller is None
    assert not bench.sim.is_on("CH1"), "what it had to switch off is off all the same"


# ---- M8: Safe State revisions are not used twice --------------------------------------------------------------
def test_a_safe_state_after_a_restart_does_not_reuse_an_old_revision(bench):
    saved: list = []
    bench.engine._on_latch = saved.append
    a = bench.session("A")
    first = bench.engine.safe_state(a)
    bench.engine.acknowledge_off(a, "CH3", generation=_gen(bench, "CH3"))
    bench.engine.rearm(a, first.revision)
    bench.engine.close()
    restarted = OutputEngine(compiled(bench.profile), bench.sim.connect, instrument_id="bench",
                             clock=bench.clock, sleep=bench.clock.sleep, latch=saved[-1])
    try:
        assert not restarted.view().latched
        b = restarted.open_session("B", pid=2)
        second = restarted.safe_state(b)
        assert second.revision > first.revision
        assert isinstance(_catch(lambda: restarted.rearm(b, first.revision)), StaleDecision)
    finally:
        restarted.close()
