"""Round 10, step 3: an ON against everything that can happen while it is under way, on the real engine.

Program A switches CH1 on. At one of four points of that job (the ON reserved and on record, not yet sent; the
read after it went out; the job's result made; the record written after it) one event happens: A ends (cleanly, abnormally, abnormally
with `keep_outputs_on`), A's caller stops waiting (with or without a clean end after), A ends and B takes
control and raises CH1 to 30 V, B asks for a Safe State, or B switches CH1 off. The instrument obeys OFF, or
ignores it. Once everything has settled (A ends cleanly at the end, if it had not ended), the rules:

* told or off: an output A's program was told is ON stays on at a clean end (or one with `keep_outputs_on`);
  one it was not told of, every end switches off; an abnormal end, a Safe State or B's OFF switches it off.
  Where the instrument ignored the OFF, it is still owed, and on record (U3, U4, T8, T9).
* an end returns once what it switched off has gone out, and says what was not confirmed (U9).
* nothing but an OFF reaches an output still owed OFF (U5).
* a program that has ended and answers for nothing any more is forgotten (U6).

The points are where the instrument or the record is reached, and the job's result is made: they stay where they
are whatever the engine does inside.
"""
from __future__ import annotations

import threading

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.outputs.engine import ApplyResult, OutputEngine, PreserveReport
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

from .test_engine import Bench, Clock

POINTS = ("reserved", "on-read", "result-made", "recorded")
EVENTS = ("clean-end", "abnormal-end", "keep-end", "timeout", "timeout+clean-end", "b-takes-over", "safe-state",
          "b-off")
_WAIT = 1.0         # how long a point waits for its event (one that waits for the record goes on after it)

# every case passes since round 10's steps 4 and 5 (U5 at step 4; U3 and U4 at step 5): a case that fails is a
# regression, not a known gap
KNOWN: dict[tuple[str, str, bool], str] = {}


class _Case:
    def __init__(self, point: str, event: str, ignore_off: bool) -> None:
        self.point, self.event, self.ignore_off = point, event, ignore_off
        self.profile = REGISTRY.get("siglent-spd3303x").profile
        self.sim = SimInstrument(self.profile)
        self.clock = Clock()
        self.records: list[list[dict]] = []
        self.engine = OutputEngine(compiled(self.profile), self.sim.connect, instrument_id="bench",
                                   clock=self.clock, sleep=self.clock.sleep, on_state=self._recorded)
        e = self.engine
        self.a = e.open_session("A", pid=1, keep_outputs_on=event == "keep-end")
        self.b = e.open_session("B", pid=2)
        self.observer = e.open_session("observer", pid=3)
        self.fired = False
        self.reached = threading.Event()
        self.gave_up = threading.Event()
        self.end = None                 # the injected end's future
        self.end_offs: int | None = None    # OFFs of CH1 sent when the end's future completed
        self.others: list = []          # B's futures
        self.volts_while_on = False
        self.on_sent = False
        if ignore_off:
            self.sim.ignore("OUTPut CH1,OFF", 10)
        self.sim.hook = self._heard
        real = e._result

        def result(job, ch):
            out = real(job, ch)
            if self.point == "result-made" and job.session == self.a:
                self._fire()
            return out
        e._result = result

    # ---- the points --------------------------------------------------------------------------------
    def _heard(self, cmd: str, _conn) -> None:
        if cmd.startswith("CH1:VOLTage 30") and self.sim.outputs["CH1"].on and \
                self.engine.view().output("CH1").needs_off:
            self.volts_while_on = True
        if cmd == "OUTPut CH1,ON":
            self.on_sent = True
        elif self.point == "on-read" and self.on_sent and cmd == "SYSTem:STATus?":
            self._fire()

    def _recorded(self, records: list[dict], _latch) -> None:
        self.records.append(records)
        mine = [r for r in records if r["channel"] == "CH1"]
        if self.point == "reserved" and not self.on_sent and any(r["uncertain"] for r in mine):
            self._fire()
        elif self.point == "recorded" and self.on_sent and not any(r["uncertain"] for r in mine):
            self._fire()

    def offs(self) -> int:
        return sum(1 for ev in self.sim.trace if ev.kind == "recv" and ev.detail == "OUTPut CH1,OFF")

    # ---- the event ---------------------------------------------------------------------------------
    def _fire(self) -> None:
        if self.fired:
            return
        self.fired = True
        self.reached.set()
        e, event = self.engine, self.event
        if "timeout" in event:
            self.gave_up.wait(_WAIT)        # the caller stops waiting here (`run`)
        steps = []
        if event in ("clean-end", "timeout+clean-end", "b-takes-over"):
            steps.append(lambda: self._end(clean=True))
        elif event in ("abnormal-end", "keep-end"):
            steps.append(lambda: self._end(clean=False))
        if event == "b-takes-over":
            steps.append(lambda: self.others.append(e.submit_apply(self.b, e.auth(self.b), "CH1", volts=30)))
        elif event == "safe-state":
            steps.append(lambda: self.others.append(e.request_safe_state(self.b)))
        elif event == "b-off":
            steps.append(lambda: self.others.append(e.submit_apply(self.b, None, "CH1", on=False)))
        if steps:
            def run() -> None:
                for step in steps:
                    try:
                        step()
                    except Exception as exc:  # noqa: BLE001 - refused: that is an outcome too
                        self.others.append(exc)
            t = threading.Thread(target=run, daemon=True)
            t.start()
            t.join(_WAIT)                   # (one that waits for the write in progress goes on after it)

    def _end(self, *, clean: bool) -> None:
        f = self.engine._submit_end(self.a, clean=clean)
        if f is not None:
            self.end = f
            f.add_done_callback(lambda _f: setattr(self, "end_offs", self.offs()))

    # ---- the run -----------------------------------------------------------------------------------
    def run(self) -> list[str]:
        e = self.engine
        try:
            future = e.submit_apply(self.a, e.auth(self.a), "CH1", on=True)
            if "timeout" in self.event:
                assert self.reached.wait(5), "the point was never reached"
                got = _catch(lambda: e._wait(future, 0.01))
                self.gave_up.set()
            else:
                got = _catch(lambda: e._wait(future, 10))
            assert self.reached.wait(5), "the point was never reached"
            _catch(lambda: future.result(10))
            ended = None
            if self.end is not None:
                ended = _catch(lambda: self.end.result(10))
            for f in list(self.others):
                if hasattr(f, "result"):
                    _catch(lambda f=f: f.result(10))
            e.status(self.observer)
            final_end = None
            if self.end is None:
                final_end = _catch(lambda: e.end_session(self.a, clean=True, timeout=10))
            e.status(self.observer)
            return self._problems(got, ended, final_end)
        finally:
            self.gave_up.set()
            e.close()

    def _problems(self, got, ended, final_end) -> list[str]:
        out = []
        e, sim = self.engine, self.sim
        told = isinstance(got, ApplyResult) and got.output.state == "on"
        view = e.view().output("CH1")
        on = sim.is_on("CH1")
        owed_on_record = bool(self.records) and any(r["channel"] == "CH1" and r["needs_off"]
                                                    for r in self.records[-1])
        off_event = self.event in ("safe-state", "b-off")
        abnormal = self.event == "abnormal-end"
        if off_event or abnormal or not told:
            why = ("B switched it off" if self.event == "b-off" else "a Safe State" if self.event == "safe-state"
                   else "an abnormal end" if abnormal else "its program was not told it is on")
            if on and not (self.ignore_off and view.needs_off and owed_on_record):
                out.append(f"told or off: CH1 is on after {why} (got {got!r}), and not owed "
                           f"(needs_off {view.needs_off}, on record {owed_on_record})")
        elif not on:
            out.append(f"told or off: its program was told CH1 is on and ended cleanly, yet it is off "
                       f"(history {sim.on_history('CH1')})")
        # the end returns once what it switched off has gone out, and says what was not confirmed
        end_switches = self.end is not None and self.on_sent and not off_event and (abnormal or not told)
        if end_switches and self.end_offs is not None and self.end_offs == 0:
            out.append(f"end complete: A's end returned {ended!r} before CH1's OFF went out")
        if end_switches and self.ignore_off and isinstance(ended, list) and not any(
                r.channel == "CH1" and r.outcome != "confirmed" for r in ended):
            out.append(f"end complete: A's end returned {ended!r}, not that CH1 is not confirmed off")
        if self.volts_while_on:
            out.append("owed off: 30 V reached CH1 while it was on and owed OFF")
        if not view.needs_off and not on and self.a in e._sessions:
            out.append("forgotten: A has ended and answers for nothing, yet it is kept")
        return out


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


def _cases():
    for point in POINTS:
        for event in EVENTS:
            for ignore_off in (False, True):
                key = (point, event, ignore_off)
                marks = [pytest.mark.xfail(strict=True, reason=KNOWN[key])] if key in KNOWN else []
                yield pytest.param(point, event, ignore_off, marks=marks,
                                   id=f"{point}-{event}-{'ignored' if ignore_off else 'obeyed'}")


@pytest.mark.parametrize("point, event, ignore_off", list(_cases()))
def test_an_on_against_what_can_happen_while_it_is_under_way(point, event, ignore_off):
    problems = _Case(point, event, ignore_off).run()
    assert not problems, "\n".join(problems)


# ---- the same rules, for what a session answers for besides one ON ---------------------------------------------
def test_a_stale_blocks_cleanup_does_not_switch_off_a_later_on_of_the_same_program():
    """U10: A switches CH1 on in a block; B's OFF of CH2 makes it stale. Before its cleanup goes out, A switches
    CH1 off (confirmed) and on again: that later ON is not the block's, and stays on."""
    b = Bench()
    e = b.engine
    a, other = b.session("A"), b.session("B")
    try:
        h = e.begin_preserve(a, b.auth(a))
        b.on(a)
        e.apply(other, None, "CH2", on=False)
        real = e._submit_preserve_cleanup

        def meanwhile(*args, **kw):
            e.apply(a, None, "CH1", on=False)
            b.on(a, renew=True)
            return real(*args, **kw)
        e._submit_preserve_cleanup = meanwhile
        report = e.finish_preserve(a, h, normal=True)
        assert report.errors                # stale: nothing restored
        e.status(other)
        assert b.sim.on_history("CH1") == [True, False, True], b.sim.on_history("CH1")
        assert b.sim.is_on("CH1")
    finally:
        e.close()


def test_a_stale_blocks_cleanup_still_switches_off_its_own_on_sent_again():
    """The other side of U10: an ON sent again to an output the block switched on, which already reads ON, is
    still the block's ON: its cleanup switches it off."""
    b = Bench()
    e = b.engine
    a, other = b.session("A"), b.session("B")
    try:
        h = e.begin_preserve(a, b.auth(a))
        b.on(a)
        b.on(a)                             # already on: nothing is sent
        assert b.writes("OUTPut CH1,ON") == 1
        e.apply(other, None, "CH2", on=False)
        assert e.finish_preserve(a, h, normal=True).errors
        assert b.sim.on_history("CH1") == [True, False]
    finally:
        e.close()


def test_a_stale_blocks_cleanup_sends_again_an_off_its_program_sent_in_it_that_did_not_take():
    """CH1 was on before the block; A switches it off in the block and the OFF does not take. The block's cleanup
    is about that ON (the one A answered for when it switched it off), so it sends the OFF again."""
    b = Bench()
    e = b.engine
    a, other = b.session("A"), b.session("B")
    try:
        b.on(a)
        h = e.begin_preserve(a, b.auth(a))
        b.sim.ignore("OUTPut CH1,OFF", 2)
        with pytest.raises(Exception, match="OFF was sent"):
            e.apply(a, None, "CH1", on=False)
        assert b.sim.is_on("CH1")
        e.apply(other, None, "CH2", on=False)
        assert e.finish_preserve(a, h, normal=True).errors
        assert not b.sim.is_on("CH1")
    finally:
        e.close()


def test_programs_that_ended_are_forgotten_once_a_person_confirmed_their_output_off():
    """U6: five programs each switch CH3 (which cannot report itself) on and end abnormally; B confirms it off
    each time. None of them is kept."""
    b = Bench()
    e = b.engine
    other = b.session("B")
    try:
        ended = []
        for _ in range(5):
            a = b.session("A")
            b.on(a, "CH3")
            e.end_session(a, clean=False)
            e.acknowledge_off(other, "CH3")
            ended.append(a)
        assert not [a for a in ended if a in e._sessions]
    finally:
        e.close()


@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_restoration_and_a_clean_end_agree_on_what_stays_on(nth):
    """U4 for `preserved()`: CH1 on, a setting changed in the block; the restoration switches it back on, and A
    ends cleanly at the nth record after that ON. Its caller is told the restoration succeeded exactly when CH1
    stays on."""
    b = Bench()
    e = b.engine
    a = b.session("A")
    records = []
    ends = []
    try:
        b.on(a)
        h = e.begin_preserve(a, b.auth(a))
        e.apply(a, b.auth(a), "CH1", volts=6)
        state = {"ons": 0}

        def heard(cmd, _conn):
            if cmd == "OUTPut CH1,ON":
                state["ons"] += 1
        b.sim.hook = heard

        def recorded(rs, _latch):
            records.append(rs)
            if state["ons"] >= 2 and not ends and not any(r["channel"] == "CH1" and r["uncertain"] for r in rs):
                state["after"] = state.get("after", 0) + 1
                if state["after"] == nth:
                    ends.append(e._submit_end(a, clean=True))
        e._on_state = recorded
        got = _catch(lambda: e.finish_preserve(a, h, normal=True))
        for f in ends:
            if f is not None:
                _catch(lambda f=f: f.result(10))
        if not ends:
            e.end_session(a, clean=True)
        e.status(b.session("observer"))
        told = isinstance(got, PreserveReport) and not got.errors
        assert told == b.sim.is_on("CH1"), (nth, got, b.sim.on_history("CH1"))
    finally:
        e.close()


def test_a_caller_that_stops_waiting_just_after_its_on_was_decided_is_told_it_is_on():
    """U3, the other side: the ON was settled as told a moment before its caller stopped waiting. The caller is
    told what was decided, as if it had waited, and a clean end leaves it on."""
    b = Bench()
    e = b.engine
    a = b.session("A")
    decided, go = threading.Event(), threading.Event()
    real = e._commit

    def commit(job, ch):
        out = real(job, ch)
        decided.set()
        go.wait(5)
        return out
    e._commit = commit
    try:
        future = e.submit_apply(a, b.auth(a), "CH1", on=True)
        assert decided.wait(5)
        got = _catch(lambda: e._wait(future, 0.01))
        go.set()
        assert isinstance(got, ApplyResult) and got.output.state == "on", got
        e.end_session(a, clean=True)
        e.status(b.session("observer"))
        assert b.sim.is_on("CH1"), b.sim.on_history("CH1")
    finally:
        go.set()
        e.close()
