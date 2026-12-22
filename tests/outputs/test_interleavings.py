"""An ON against everything that can happen while it is under way, on the real engine (round 10, step 3; rebuilt in
round 11, where every ON is acknowledged and every injection has to prove that it happened; round 12 added the
overlapping OFFs, and the writer that goes on after one).

Program A brings CH1 on: with an ON, with an ON that finds it on already (left on by a program that closed), or with
the restoration of a `preserved()` block. At one of six points one event happens:

* reserved: the ON is on record as about to go out, and has not gone out;
* on-read: it went out, and is being read back;
* recorded: that it landed is being written down;
* decided: what A is told has been decided, and A has not got it yet;
* answered: A has the answer, and has not acknowledged it yet;
* acknowledged: A has acknowledged it.

The events: A ends (cleanly, abnormally, abnormally with `keep_outputs_on`), A's caller stops waiting (with or without
a clean end after), the answer never reaches A (which then ends in each of the three ways), A ends and B takes control
and raises CH1 to 30 V, B asks for a Safe State, B switches CH1 off (also after a setting of A's that is still in the
queue), or B overrides A (also after an OFF of A's own that is still in the queue). The instrument obeys OFF, or
ignores it. A, if it has not ended, then goes on: it looks again and raises CH1 to 30 V. Once everything has settled (A
ends cleanly at the end, if it has not ended), the rules:

* told: A is told CH1 is on exactly when it had the answer and acknowledged it before it ended.
* told or off: what A was told is on stays on at a clean end, or one with `keep_outputs_on`; everything else goes off at
  any end; an abnormal end, a Safe State and B's OFF switch it off in any case. Where the instrument ignores the OFF, it
  stays owed, and on record.
* stopped before it goes out: at `reserved`, no event lets the ON go out.
* the event says what became of CH1; a Safe State is latched, control is handed over only if CH1 is off, and A's 30 V are
  taken only if CH1 is off and A is still in control.
* an end is done once what it switched off has gone out, and says what was not confirmed (U9, V2).
* nothing but an OFF reaches an output that has to go off (U5, V8): judged from what was asked of the engine and what
  the simulated instrument does, not from what the engine thinks.
* a program that has ended and answers for nothing is forgotten, and nothing is on record (U6).

An event that did not happen, a thread that did not finish, a future without an outcome and an exception that is not
the engine's own are failures of the case.
"""
from __future__ import annotations

import threading
from concurrent.futures import Future

import pytest

from metrideck.drivers.loader import REGISTRY
from metrideck.errors import DsoError
from metrideck.outputs.engine import NORMAL, ApplyResult, OutputEngine
from metrideck.outputs.profile import compiled
from metrideck.outputs.sim import SimInstrument

from .test_engine import Bench, Clock

HOWS = ("on", "found-on", "restoration")
POINTS = ("reserved", "on-read", "recorded", "decided", "answered", "acknowledged")
ENDS = {"clean-end": True, "abnormal-end": False, "keep-end": False, "timeout+clean-end": True, "b-takes-over": True,
        "lost+clean-end": True, "lost+abnormal-end": False, "lost+keep-end": False}     # event -> clean
OFFS = ("safe-state", "b-off", "a-sets+b-off", "override", "a-off+override")     # what switches off, and does not end A
EVENTS = (*ENDS, "timeout", *OFFS)
_LONG = 20.0        # for what must happen at all


class _Lost(Exception):
    """The answer did not reach the program."""


class _Case:
    def __init__(self, how: str, point: str, event: str, ignore_off: bool) -> None:
        self.how, self.point, self.event, self.ignore_off = how, point, event, ignore_off
        profile = REGISTRY.get("siglent-spd3303x").profile
        self.sim = SimInstrument(profile)
        self.clock = Clock()
        self.records: list[list[dict]] = [[]]
        e = self.engine = OutputEngine(compiled(profile), self.sim.connect, instrument_id="bench", clock=self.clock,
                                       sleep=self.clock.sleep, on_state=self._recorded)
        self.armed = self.begun = self.on_sent = self.fired = False
        self.reached = threading.Event()        # the point
        self.injected = threading.Event()       # everything the event does has been asked for
        self.gave_up = threading.Event()        # the caller has stopped waiting, and has what it gets
        self.steps_done = 0
        self.problems: list[str] = []
        self.end = None                         # the injected end's future
        self.others: list = []                  # B's futures
        self.queued: list = []                  # A's, asked for just before the event
        self.has_to_go_off = False              # what was asked for means CH1 off, and it has not been off since
        self.was_on = False                     # when it was asked for
        self.asked = threading.Event()          # what switches off is admitted, or refused
        self.renewed = None                     # what A got when it went on after the event
        self.offs_when_ended: dict = {}         # an end -> how many OFFs of CH1 had gone out when it was done
        self.told = False
        self.a = e.open_session("A", pid=1, keep_outputs_on=event.endswith("keep-end"))
        self.b = e.open_session("B", pid=2)
        self.observer = e.open_session("observer", pid=3)
        self._set_up()
        self._hook()

    def _set_up(self) -> None:
        """CH1 as it is before what the case is about."""
        e = self.engine
        self.handle = None
        if self.how == "found-on":
            x = e.open_session("X", pid=4)
            e.acknowledge_on(x, e.apply(x, e.auth(x), "CH1", on=True).on)
            e.end_session(x, clean=True)
        elif self.how == "restoration":
            e.acknowledge_on(self.a, e.apply(self.a, e.auth(self.a), "CH1", on=True).on)
            self.handle = e.begin_preserve(self.a, e.auth(self.a))
            e.apply(self.a, e.auth(self.a), "CH1", volts=6)

    def _hook(self) -> None:
        """The points, where the instrument, the record and the caller are reached; and a caller that stops waiting
        does so at the point, not after a time."""
        e = self.engine
        self.sim.hook = self._heard
        name = "_run_finish_preserve" if self.how == "restoration" else "_commit"
        decide, submit = getattr(e, name), e._submit

        def decided(job, *a):
            out = decide(job, *a)
            if self.point == "decided" and job.session == self.a:
                self._fire()
            return out
        setattr(e, name, decided)

        def submitted(job):
            if job.priority != NORMAL and job.session == self.b:
                self._has_to_go_off_now()       # (as it is admitted: a setting of A's may still go out before)
            future = submit(job)
            if job.priority != NORMAL:
                self.asked.set()
            if "timeout" in self.event and job.session == self.a and job.kind in ("apply", "finish_preserve"):
                result = future.result
                future.result = lambda _timeout=None: (self.reached.wait(_LONG), result(0.01))[1]
            return future
        e._submit = submitted

    # ---- the points --------------------------------------------------------------------------------
    def _heard(self, cmd: str, _conn) -> None:
        on = self.sim.is_on("CH1")
        if not on:
            self.has_to_go_off = False
        if self.has_to_go_off and (cmd.startswith(("CH1:VOLTage ", "CH1:CURRent ")) or cmd == "OUTPut CH1,ON"):
            self.problems.append(f"{cmd!r} reached CH1 while it was on and had to go off")
        if not self.armed:
            return
        if cmd == "OUTPut CH1,ON":
            self.on_sent = True
            if self.fired and self.point == "reserved":
                self.problems.append("the ON went out after what stops it")
        elif cmd == "OUTPut CH1,OFF" and self.ignore_off and self.fired:
            self.sim.ignore("OUTPut CH1,OFF", 1)
        elif self.point == "on-read" and self.on_sent and cmd == "SYSTem:STATus?":
            self._fire()

    def _recorded(self, records: list[dict], _latch) -> None:
        self.records.append(records)
        if not getattr(self, "armed", False):
            return
        uncertain = [r["uncertain"] for r in records if r["channel"] == "CH1"]
        if any(uncertain) and not self.begun:
            self.begun = True
            if self.point == "reserved":
                self._fire()
        elif self.point == "recorded" and self.begun and uncertain == [False]:
            self._fire()

    def offs(self) -> int:
        """How many OFFs of CH1 went out after its last ON."""
        sent = [ev.detail for ev in list(self.sim.trace) if ev.kind == "recv" and ev.detail.startswith("OUTPut CH1,")]
        return sent[::-1].index("OUTPut CH1,ON") if "OUTPut CH1,ON" in sent else len(sent)

    # ---- the event ---------------------------------------------------------------------------------
    def _steps(self) -> list:
        e = self.engine
        steps = []
        if self.event in ENDS:
            steps.append(self._end)
        if self.event == "b-takes-over":
            steps.append(lambda: self.others.append(e.submit_apply(self.b, e.auth(self.b), "CH1", volts=30)))
        elif self.event == "safe-state":
            steps.append(lambda: self.others.append(self._asks(lambda: e.safe_state(self.b, timeout=_LONG))))
        if self.event == "a-sets+b-off":
            steps.append(lambda: self.queued.append(e.submit_apply(self.a, e.auth(self.a), "CH1", volts=30)))
        elif self.event == "a-off+override":
            steps.append(lambda: self.queued.append(self._asks(
                lambda: e.apply(self.a, None, "CH1", on=False, timeout=_LONG))))
        if self.event.endswith("b-off"):
            steps.append(lambda: self.others.append(self._asks(
                lambda: e.apply(self.b, None, "CH1", on=False, timeout=_LONG))))
        elif self.event.endswith("override"):
            steps.append(self._override)
        return steps

    def _asks(self, ask) -> Future:
        """Something that switches off, asked for and waited for on a thread of its own: the event is over once it is
        admitted, or refused. (After that it waits for the record too, which is being written where the point is.)"""
        future: Future = Future()
        self.asked.clear()

        def run() -> None:
            try:
                future.set_result(ask())
            except BaseException as exc:  # noqa: BLE001 - its outcome (`_outcome`)
                future.set_exception(exc)
            self.asked.set()
        threading.Thread(target=run, daemon=True).start()
        if not self.asked.wait(_LONG):
            self.problems.append("what switches off was not admitted")
        return future

    def _override(self) -> None:
        """B takes over from A."""
        e, epoch = self.engine, self.engine.view().epoch
        self.others.append(self._asks(
            lambda: e.override(self.b, expected_controller=self.a, expected_epoch=epoch, timeout=_LONG)))

    def _has_to_go_off_now(self) -> None:
        self.has_to_go_off = self.was_on = self._live()

    def _live(self) -> bool:
        return self.sim.outputs["CH1"].on       # (`is_on` waits for the exchange the point is in)

    def _fire(self) -> None:
        if self.fired:
            return
        self.fired = True
        self.reached.set()
        if "timeout" in self.event and not self.gave_up.wait(_LONG):
            self.problems.append("the caller never stopped waiting")

        def run() -> None:
            for step in self._steps():
                try:
                    step()
                except DsoError as exc:             # refused: that is an outcome too
                    self.others.append(exc)
                except BaseException as exc:  # noqa: BLE001
                    self.problems.append(f"the event raised {exc!r}")
                self.steps_done += 1
            self.injected.set()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(_LONG)
        if t.is_alive():
            self.problems.append("the event was held up beyond its point")

    def _end(self) -> None:
        clean = ENDS[self.event]
        left_on = self.told and (clean or self.event == "keep-end")
        if not left_on:
            self.has_to_go_off = self._live()
        self.end = self._watched(self.engine._submit_end(self.a, clean=clean))

    def _watched(self, future):
        done = threading.Event()

        def ended(f) -> None:
            self.offs_when_ended[f] = self.offs()
            done.set()
        future.add_done_callback(ended)
        future.sampled = done
        return future

    # ---- the program --------------------------------------------------------------------------------
    def _program(self):
        """A's own side, as `LocalBackend` and `OutputClient` are."""
        e = self.engine
        self.armed = True
        if self.how == "restoration":
            got = e.finish_preserve(self.a, self.handle, normal=True, timeout=_LONG)
        else:
            got = e.apply(self.a, e.auth(self.a), "CH1", on=True, timeout=_LONG)
        if self.point == "answered":
            self._fire()
        if self.event.startswith("lost"):
            raise _Lost
        if got.on:
            e.acknowledge_on(self.a, got.on)
        self.told = [ch for ch, _gen in got.on] == ["CH1"]
        if self.point == "acknowledged":
            self._fire()
        return got

    # ---- the run -----------------------------------------------------------------------------------
    def run(self) -> list[str]:
        e = self.engine
        try:
            try:
                got = self._program()
            except (DsoError, _Lost) as exc:
                got = exc
            self.gave_up.set()
            if not self.reached.wait(_LONG) or not self.injected.wait(_LONG):
                return [f"the event never happened (got {got!r})", *self.problems]
            said = [f if isinstance(f, Exception) else self._outcome(f) for f in [*self.queued, *self.others]]
            if self.event in OFFS:
                self._goes_on()
                self._judge_off(said[-1] if said else None)
            end = self.end
            if end is None:
                e.status(self.observer)
                end = self._watched(e._submit_end(self.a, clean=True))
            ended = self._outcome(end)
            if not end.sampled.wait(_LONG):
                self.problems.append("the end was never done")
            e.status(self.observer)
            self._judge(got, end, ended)
            return self.problems
        finally:
            self.gave_up.set()
            e.close()

    def _outcome(self, future):
        try:
            return future.result(_LONG)
        except DsoError as exc:
            return exc
        except BaseException as exc:  # noqa: BLE001 - a timeout too: nothing may be left without an outcome
            self.problems.append(f"no outcome: {exc!r}")
            return exc

    def _goes_on(self) -> None:
        """A looks again, and raises CH1."""
        try:
            self.renewed = self.engine.apply(self.a, self.engine.auth(self.a), "CH1", volts=30, renew=True, timeout=_LONG)
        except DsoError as exc:
            self.renewed = exc

    def _judge_off(self, said) -> None:
        """What the event says of CH1, what it leaves behind, and what A can do after it."""
        bad, view = self.problems, self.engine.view()
        failed = self.ignore_off and self.was_on
        if self.event == "safe-state":
            outcomes = [r.outcome for r in getattr(said, "results", ()) if r.channel == "CH1"]
            if outcomes != ["failed" if failed else "confirmed"] or not view.latched \
                    or view.stop_revision != said.revision:
                bad.append(f"the Safe State says {said!r}, and the view {view!r}")
        elif self.event.endswith("b-off"):
            if isinstance(said, DsoError) is not failed or not failed and said.output.state != "off":
                bad.append(f"B's OFF says {said!r}")
        elif isinstance(said, Exception) or said.granted is failed or (view.controller == self.b) is failed \
                or [r.outcome for r in said.results if r.channel == "CH1"] not in (
                    [["failed"]] if failed else [["confirmed"], []] if not self.was_on else [["confirmed"]]):
            bad.append(f"the override says {said!r}, and {view.controller!r} is in control")
        allowed = self.event.endswith("b-off") and not failed
        if isinstance(self.renewed, ApplyResult) is not allowed:
            bad.append(f"A went on, and got {self.renewed!r}")

    def _judge(self, got, end, ended) -> None:
        bad, sim, e = self.problems, self.sim, self.engine
        if self.steps_done != len(self._steps()):
            bad.append(f"only {self.steps_done} of the event's steps were made")
        # told: exactly when A had the answer, and acknowledged it while it was still open
        ends_first = self.event in ENDS and not self.event.startswith("timeout")
        expected = {"answered": not ends_first, "acknowledged": True, "decided": not ends_first}.get(self.point, False)
        if self.told is not expected:
            bad.append(f"told {self.told}, not {expected} (got {got!r})")
        if self.point == "reserved" and self.on_sent:
            bad.append("reserved: the ON went out")
        # told or off
        on, view = sim.is_on("CH1"), e.view().output("CH1")
        recorded = [r for r in self.records[-1] if r["channel"] == "CH1"]
        switched_off = self.event in OFFS or self.event.endswith("abnormal-end")
        untouched = (self.how == "found-on" and self.point == "reserved"        # as X left it: A never had it
                     and self.event not in OFFS)
        stays = self.told and not switched_off
        if stays or untouched:
            if not on:
                bad.append(f"it is off (history {sim.on_history('CH1')}) after got {got!r}")
            if recorded or view.needs_off or view.responsible is not None:
                bad.append(f"left on, and still answered for: {view}, on record {recorded}")
        elif self.ignore_off and on:
            if not (view.needs_off and recorded and recorded[0]["needs_off"]):
                bad.append(f"it is on, and its OFF is not owed on record: {view}, {recorded}")
        elif on or view.state != "off" or view.needs_off or recorded:
            bad.append(f"it is not off with nothing left of it: {view}, {recorded}, history {sim.on_history('CH1')}")
        # the end: done, with its OFFs sent and what was not confirmed said
        if not isinstance(ended, list):
            bad.append(f"the end raised {ended!r}")
        elif self.event in ENDS and not stays and not untouched and self.point != "reserved":
            if not self.offs_when_ended.get(end):
                bad.append("the end was done before CH1's OFF went out")
            said = [r.outcome for r in ended if r.channel == "CH1"]
            # (a restoration cut short switches off itself what it had switched on: nothing is left for the end)
            by_itself = self.how == "restoration" and self.point in ("on-read", "recorded") and not self.ignore_off
            if said != ([] if by_itself else ["failed"] if self.ignore_off else ["confirmed"]):
                bad.append(f"the end says {ended!r}")
        # forgotten, whether it went off or was left on
        if not view.needs_off and self.a in e._sessions:
            bad.append("A has ended and answers for nothing, yet it is kept")


def _cases():
    for how in HOWS:
        for point in POINTS:
            for event in EVENTS:
                if how == "found-on" and point == "on-read":
                    continue                    # nothing is sent
                if "timeout" in event and point in ("answered", "acknowledged"):
                    continue                    # it has stopped waiting: it has the answer
                if event.startswith("lost") and point != "answered":
                    continue
                for ignore_off in (False, True):
                    yield pytest.param(how, point, event, ignore_off,
                                       id=f"{how}-{point}-{event}-{'ignored' if ignore_off else 'obeyed'}")


@pytest.mark.parametrize("how, point, event, ignore_off", list(_cases()))
def test_an_on_against_what_can_happen_while_it_is_under_way(how, point, event, ignore_off):
    problems = _Case(how, point, event, ignore_off).run()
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


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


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
        e.acknowledge_on(a, got.on)
        e.end_session(a, clean=True)
        e.status(b.session("observer"))
        assert b.sim.is_on("CH1"), b.sim.on_history("CH1")
    finally:
        go.set()
        e.close()
