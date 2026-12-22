"""An OFF that could not reach the instrument (a cable, a network, its mains) goes out by itself once it can (decided by
the user on 2026-12-22, after the thirteenth review; until then it stayed owed until somebody asked again, K24).

* Whoever asked for it: the end of a program, a program itself, a Safe State, a service that was started again.
* As soon as anything reaches the instrument again; and if nobody asks for anything, the engine tries by itself.
* Only on the instrument it is owed on, and only what never arrived: an OFF that arrived and did not work is not sent
  without end (`test_off_evidence.py`): it stays owed, for a person to look at.
* A program that wants the output on again after its own OFF has taken that back."""
from __future__ import annotations

import threading
import time

import pytest

from metrideck.errors import DsoError, InstrumentMismatch
from metrideck.outputs import engine as engine_module
from metrideck.outputs.engine import OutputEngine

from .test_acknowledged import Raw
from .test_control_and_ends import _catch

ON1, OFF1, OFF3, STATE = "OUTPut CH1,ON", "OUTPut CH1,OFF", "OUTPut CH3,OFF", "SYSTem:STATus?"


class Cable(Raw):
    """An instrument whose cable can be pulled: what is sent then never arrives, and nothing can be opened."""

    def __init__(self) -> None:
        super().__init__()
        self.plugged, self.tries = True, 0
        real = self.engine.link._open_transport

        def connect():
            self.tries += 1
            if not self.plugged:
                raise DsoError("no route to it")
            return real()
        self.connect = self.engine.link._open_transport = connect
        self.sim.hook = self._hook

    def _hook(self, _cmd: str, conn) -> None:
        if not self.plugged:
            conn.lost = True
            raise DsoError("the cable")

    def on(self, s: str, ch: str = "CH1") -> None:
        self.told(s, self.apply(s, ch, on=True))

    def pull(self) -> None:
        self.plugged = False

    def plug(self) -> None:
        self.plugged = True

    def wait(self, what, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if what():
                return True
            time.sleep(0.005)
        return False

    def writes(self, text: str) -> int:
        return sum(1 for e in self.sim.trace if e.kind == "recv" and e.detail == text)

    def owes(self, ch: str = "CH1") -> bool:
        return self.engine.view().output(ch).needs_off

    def idle(self) -> None:
        """Everything it had to do by now is done."""
        self.engine._submit(engine_module._Job(engine_module.NORMAL, "idle", lambda _job: None)).result(10)


@pytest.fixture
def b(monkeypatch):
    """It does not try by itself (in a test's time), unless the test wants that (`tries`)."""
    monkeypatch.setattr(engine_module, "_RETRY_S", (3600.0,))
    b = Cable()
    yield b
    b.engine.close()


@pytest.fixture
def tries(monkeypatch):
    monkeypatch.setattr(engine_module, "_RETRY_S", (0.02,))
    b = Cable()
    yield b
    b.engine.close()


def _script_is_gone(b, *, clean: bool = False) -> None:
    a = b.session()
    b.on(a)
    b.pull()
    results = b.engine.end_session(a, clean=clean)
    assert clean or [r.outcome for r in results] == ["failed"]


# ---- it goes out ------------------------------------------------------------------------------------------------------
def test_it_goes_out_by_itself_with_nobody_there(tries):
    _script_is_gone(tries)
    time.sleep(0.1)
    assert tries.sim.is_on("CH1") and tries.owes() and tries.records[-1][0]["needs_off"]
    tries.plug()
    assert tries.wait(lambda: not tries.owes())
    tries.idle()
    assert tries.sim.on_history("CH1") == [True, False] and tries.records[-1] == []


def test_and_as_soon_as_somebody_elses_look_reaches_it(b):
    _script_is_gone(b)
    other = b.session("B")
    b.engine.status(other, measure=False)
    b.idle()
    assert b.sim.is_on("CH1") and b.owes()
    b.plug()
    b.engine.status(other, measure=False)
    b.idle()
    assert b.sim.on_history("CH1") == [True, False] and not b.owes()
    assert b.apply(other, volts=6).output.v_set == 6        # and with that the instrument is free again


def test_also_the_off_a_program_asked_for_itself(b):
    a = b.session()
    b.on(a)
    b.pull()
    assert isinstance(_catch(lambda: b.engine.apply(a, None, "CH1", on=False)), DsoError)
    b.plug()
    b.engine.status(a, measure=False)
    b.idle()
    assert b.sim.on_history("CH1") == [True, False] and not b.owes()


@pytest.mark.parametrize("kind", ["a Safe State", "an override"])
def test_also_what_another_program_switches_off(b, kind):
    a, other = b.session(), b.session("B")
    b.on(a)
    b.on(a, "CH2")
    b.pull()
    if kind == "a Safe State":
        assert [r.outcome for r in b.engine.safe_state(other).results] == ["failed"] * 3
    else:
        view = b.engine.view()
        assert not b.engine.override(other, expected_controller=a, expected_epoch=view.epoch).granted
    b.plug()
    b.engine.status(other, measure=False)
    b.idle()
    assert not b.sim.is_on("CH1") and not b.sim.is_on("CH2") and not b.owes() and not b.owes("CH2")
    if kind == "a Safe State":                      # (CH3 cannot say so; and nothing lifts the latch)
        assert b.writes(OFF3) == 1 and b.owes("CH3") and b.engine.view().latched


def test_a_restarted_service_does_it_once_the_instrument_can_be_reached(tries):
    a = tries.session()
    tries.on(a)
    left = tries.records[-1]
    tries.pull()
    back = OutputEngine(tries.engine.profile, tries.connect, instrument_id="again", inherited=left)
    try:
        assert tries.wait(lambda: tries.tries > 5) and tries.sim.is_on("CH1")
        tries.plug()
        assert tries.wait(lambda: not back.view().output("CH1").needs_off) and not tries.sim.is_on("CH1")
        assert back.view().blocked is None or tries.wait(lambda: back.view().blocked is None)
    finally:
        back.close()


@pytest.mark.parametrize("written", [False, True])
def test_an_output_that_cannot_report_itself_too(b, written):
    """`written`: this computer took the OFF, and nothing came back after it, so it may never have arrived."""
    a = b.session()
    b.on(a, "CH3")

    def hook(cmd, conn):
        if cmd == OFF3 and b.plugged:
            b.pull()
            if written:
                b.sim.ignore(OFF3)
                return
        b._hook(cmd, conn)
    b.sim.hook = hook
    out = _catch(lambda: b.engine.apply(a, None, "CH3", on=False))
    assert isinstance(out, DsoError) and b.sim.is_on("CH3") and b.owes("CH3")
    b.plug()
    b.sim.hook = b._hook
    b.engine.status(a, measure=False)
    b.idle()
    assert not b.sim.is_on("CH3") and b.owes("CH3")     # (it cannot say so: a person has to look)
    b.engine.acknowledge_off(a, "CH3")
    assert not b.owes("CH3")


def test_that_of_an_end_also_if_an_off_before_it_arrived_and_did_not_work(tries):
    """What arrived was the program's own OFF. The one for its end has not (random program 43096041)."""
    a = tries.session()
    tries.on(a)
    tries.sim.ignore(OFF1, 50)
    assert isinstance(_catch(lambda: tries.engine.apply(a, None, "CH1", on=False)), DsoError)
    tries.sim._faults.clear()
    assert tries.owes() and not tries.engine.has_undelivered()
    tries.pull()
    tries.engine.status(a, measure=False)               # the link is gone before the end is asked for
    assert [r.outcome for r in tries.engine.end_session(a, clean=False)] == ["failed"]
    assert tries.sim.is_on("CH1") and tries.engine.has_undelivered()
    tries.plug()
    assert tries.wait(lambda: not tries.owes()) and not tries.sim.is_on("CH1")


def test_it_tries_again_if_the_cable_goes_again_meanwhile(tries):
    _script_is_gone(tries)

    def hook(cmd, conn):
        if cmd == OFF1 and tries.plugged:
            tries.pull()
        tries._hook(cmd, conn)
    tries.sim.hook = hook
    tries.plug()
    assert tries.wait(lambda: not tries.plugged)
    time.sleep(0.05)
    assert tries.sim.is_on("CH1") and tries.owes()
    tries.sim.hook = tries._hook
    tries.plug()
    assert tries.wait(lambda: not tries.owes()) and not tries.sim.is_on("CH1")


# ---- and it does not --------------------------------------------------------------------------------------------------
def test_one_that_arrived_and_did_not_work_stays_owed(tries):
    a = tries.session()
    tries.on(a)
    tries.sim.ignore(OFF1, 50)
    assert [r.outcome for r in tries.engine.end_session(a, clean=False)] == ["failed"]
    sent = tries.writes(OFF1)
    other = tries.session("B")
    for _ in range(3):
        tries.engine.status(other, measure=False)
        time.sleep(0.05)
    assert tries.writes(OFF1) == sent and tries.owes()


def test_not_to_another_unit(tries):
    """The right one is not looked for without end either: somebody else's instrument is not disturbed."""
    _script_is_gone(tries)
    off, asked = tries.writes(OFF1), tries.writes("*IDN?")
    tries.sim.replace_unit(serial="SIM-009")
    tries.plug()
    assert tries.wait(lambda: tries.writes("*IDN?") == asked + 2)
    time.sleep(0.2)
    assert (tries.writes(OFF1), tries.writes("*IDN?")) == (off, asked + 2) and tries.owes()
    assert not tries.engine.has_undelivered()       # (nothing it still does about it)
    assert isinstance(_catch(lambda: tries.engine.status(tries.session("B"), raise_errors=True)), InstrumentMismatch)
    tries.sim.serial = "SIM-001"
    tries.sim._physical("CH1", True)
    tries.engine.status(tries.session("C"), measure=False)
    tries.idle()
    assert not tries.sim.is_on("CH1") and not tries.owes()


def test_not_once_its_program_wants_it_on_again(b):
    a = b.session()
    b.on(a)
    b.pull()
    _catch(lambda: b.engine.apply(a, None, "CH1", on=False))
    b.plug()
    b.told(a, b.apply(a, on=True))
    b.engine.status(a, measure=False)
    b.idle()
    assert b.sim.is_on("CH1") and not b.owes()
    assert b.engine.end_session(a, clean=True) == [] and b.sim.is_on("CH1")


def test_nor_what_stays_on_on_purpose(tries):
    _script_is_gone(tries, clean=True)
    tries.plug()
    time.sleep(0.1)
    tries.engine.status(tries.session("B"), measure=False)
    tries.idle()
    assert tries.sim.on_history("CH1") == [True]


def test_its_own_off_that_is_sent_again_still_binds_only_the_others(b):
    """Sent by the engine, it is still the one the program asked for: if it does not work, that program may go on."""
    a = b.session()
    b.on(a)
    b.pull()
    _catch(lambda: b.engine.apply(a, None, "CH1", on=False))
    b.plug()
    b.sim.ignore(OFF1, 50)
    b.engine.status(a, measure=False)
    b.idle()
    assert b.writes(OFF1) > 0 and b.owes() and b.engine._outputs["CH1"].off.exempt == a


# ---- how it tries -----------------------------------------------------------------------------------------------------
def test_it_does_not_try_all_the_time(monkeypatch):
    monkeypatch.setattr(engine_module, "_RETRY_S", (0.05, 0.1, 0.4))
    b = Cable()
    try:
        _script_is_gone(b)
        before = b.tries
        time.sleep(0.6)
        assert 2 <= b.tries - before <= 4
    finally:
        b.engine.close()


def test_a_try_that_fails_leaves_known_what_the_instrument_says(b):
    """A path on which questions get through and an OFF does not: what was seen just before is still so."""
    a = b.session()
    b.on(a)
    b.sim.fail(OFF1, when="before", exc=DsoError("no answer"), count=50)
    b.engine.end_session(a, clean=False)
    view = b.engine.status(b.session("B"), measure=False)
    assert view.output("CH1").state == "on"
    b.idle()
    view = b.engine.view()
    assert (view.output("CH1").state, view.output("CH2").state) == ("on", "off") and "CH1 may still be ON" in view.error


def test_a_try_that_failed_on_an_instrument_that_answers_is_not_repeated_at_every_look(b):
    """Then somebody's look says nothing new: the next one is due by the clock. Not so after it was out of reach."""
    a = b.session()
    b.on(a)
    b.sim.fail(OFF1, when="before", exc=DsoError("no answer"), count=50)
    b.engine.end_session(a, clean=False)
    other = b.session("B")
    b.engine.status(other, measure=False)
    b.idle()
    fails = b.sim._faults[-1]
    left = fails.count
    for _ in range(3):
        assert b.engine.status(other, measure=False).output("CH1").state == "on"
        b.idle()
    assert fails.count == left and b.engine._retry_at is not None
    b.engine.safe_state(other)                      # (somebody asks again: that is tried, and once more by itself)
    b.idle()
    assert fails.count == left - 5
    b.sim._faults.clear()
    b.pull()
    b.engine.status(other, measure=False)
    b.plug()
    b.engine.status(other, measure=False)
    b.idle()
    assert not b.sim.is_on("CH1") and not b.owes()


def test_it_stops_with_the_engine(tries):
    _script_is_gone(tries)
    done = threading.Event()
    threading.Thread(target=lambda: (tries.engine.close(), done.set())).start()
    assert done.wait(5) and not tries.engine._thread.is_alive()
    before = tries.tries
    time.sleep(0.1)
    assert tries.tries == before


def test_it_says_whether_it_still_has_to(b):
    a = b.session()
    b.on(a)
    assert not b.engine.has_undelivered()
    b.pull()
    b.engine.end_session(a, clean=False)
    assert b.engine.has_undelivered()
    b.plug()
    b.engine.status(b.session("B"), measure=False)
    b.idle()
    assert not b.engine.has_undelivered()
